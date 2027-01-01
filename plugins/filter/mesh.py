"""Compile one inventory snapshot into EasyTier connections and core firewall grants."""

import base64
import json
import re
from collections.abc import Mapping
from ipaddress import IPv4Address, IPv4Network, ip_network


def _integer(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _name(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", value):
        raise ValueError("Expected an inventory name or group")
    return value


def _address(value):
    if not isinstance(value, str):
        raise ValueError("Expected an IPv4 address")
    try:
        address = IPv4Address(value)
    except ValueError:
        raise ValueError("Expected an IPv4 address") from None
    if (
        address.is_unspecified
        or address.is_loopback
        or address.is_multicast
        or address.is_reserved
        or address.is_link_local
    ):
        raise ValueError("Expected a unicast node address")
    return str(address)


# Only add protocols whose listener and IP firewall semantics have been verified.
SOCKET_PROTOCOL = {"udp": "udp", "tcp": "tcp", "wss": "tcp", "ws": "tcp", "quic": "udp"}


def _profile(spec):
    if not isinstance(spec, Mapping) or not {"transport", "port"} <= set(spec) <= {
        "transport",
        "port",
        "via",
    }:
        raise ValueError("Expected transport, port and optionally via")
    protocol, port = spec["transport"], spec["port"]
    if (
        not isinstance(protocol, str)
        or protocol not in SOCKET_PROTOCOL
        or (isinstance(port, bool) or not isinstance(port, int))
        or not 1 <= port <= 65535
    ):
        raise ValueError("Expected a supported transport and a valid port")
    return protocol, port, _name(spec.get("via", "direct"))


def _topology(
    members, rules, overlay, declared_groups, reserved_cidrs=None, profiles=None, overrides=None,
    profile_sets=None, suspended_pairs=None,
):
    """Use explicit dialer → listener rules. Never infer missing groups or addresses."""
    if not isinstance(members, Mapping) or not isinstance(rules, list):
        raise ValueError("Expected a member mapping and a list of transport rules")
    subnet = IPv4Network(overlay)
    if reserved_cidrs is not None:
        if not isinstance(reserved_cidrs, list) or not all(isinstance(c, str) for c in reserved_cidrs):
            raise ValueError("Expected a list of reserved networks")
        for cidr in reserved_cidrs:
            other = ip_network(cidr)
            if other.version == 4 and subnet.overlaps(other):
                raise ValueError("Overlay overlaps a reserved network")
    if not isinstance(declared_groups, list) or not declared_groups:
        raise ValueError("Declare transport groups, including any intentionally empty groups")
    groups = {_name(group): [] for group in declared_groups}
    if len(groups) != len(declared_groups):
        raise ValueError("Duplicate transport group")
    if profiles is None:
        profiles = {}
    if overrides is None:
        overrides = []
    if not isinstance(profiles, Mapping) or not isinstance(overrides, list):
        raise ValueError("Expected a profile mapping and a list of pair overrides")
    catalog = {_name(name): _profile(spec) for name, spec in profiles.items()}

    def lookup(label):
        if _name(label) not in catalog:
            raise ValueError("Unknown connection profile")
        return catalog[label]

    def expand(labels):
        if not isinstance(labels, list) or not labels:
            raise ValueError("Expected a nonempty list of connection profiles")
        candidates = [lookup(label) for label in labels]
        if len(set(candidates)) != len(candidates):
            raise ValueError("Duplicate connection for one peer pair")
        if len({(via, SOCKET_PROTOCOL[t], port) for t, port, via in candidates}) != len(candidates):
            raise ValueError("Two transports require the same listener socket")
        return sorted(candidates)

    if profile_sets is None:
        profile_sets = {}
    if not isinstance(profile_sets, Mapping):
        raise ValueError("Expected a mapping of named profile sets")
    sets = {_name(name): expand(labels) for name, labels in profile_sets.items()}

    def choices(spec):
        if set(spec) == {"profile_set"}:
            label = _name(spec["profile_set"])
            if label not in sets:
                raise ValueError("Unknown connection profile set")
            return sets[label]
        if set(spec) == {"profile"}:
            return [lookup(spec["profile"])]
        if set(spec) == {"profiles"}:
            return expand(spec["profiles"])
        return [_profile(spec)]

    endpoints = {}
    addresses = set()
    plan = {}
    for name in sorted(_name(key) for key in members):
        member = members[name]
        required = {"group", "address", "ipv4"}
        if not isinstance(member, Mapping) or not required <= set(member) <= required | {
                "endpoints", "dial_only", "dial_profile_set", "listen_profile_set"}:
            raise ValueError("Each member requires group, address and ipv4")
        if type(member.get("dial_only", False)) is not bool:
            raise ValueError("dial_only must be boolean")
        for attr in ("dial_profile_set", "listen_profile_set"):
            if attr in member and _name(member[attr]) not in sets:
                raise ValueError("Unknown member profile set")
        if member.get("dial_only") and "listen_profile_set" in member:
            raise ValueError("A dial-only member cannot set a listener policy")
        extra = member.get("endpoints", {})
        if not isinstance(extra, Mapping) or "direct" in extra:
            raise ValueError("Expected named endpoints distinct from direct")
        endpoints[name] = {"direct": _address(member["address"])}
        endpoints[name].update({_name(key): _address(value) for key, value in extra.items()})
        ip = IPv4Address(_address(member["ipv4"]))
        if ip not in subnet or ip in (subnet.network_address, subnet.broadcast_address):
            raise ValueError("Expected a usable overlay address")
        for address in endpoints[name].values():
            if IPv4Address(address) in subnet:
                raise ValueError("Transport and overlay addresses must be disjoint")
        for address in [*endpoints[name].values(), str(ip)]:
            if address in addresses:
                raise ValueError("Duplicate or overlapping node addresses")
            addresses.add(address)
        if _name(member["group"]) not in groups:
            raise ValueError("Undeclared member group")
        groups[member["group"]].append(name)
        plan[name] = {"ipv4": member["ipv4"], "listeners": [], "peers": [], "firewall": []}

    pairs = {}
    for rule in rules:
        if not isinstance(rule, Mapping) or not {"from", "to"} <= set(rule):
            raise ValueError("Expected from and to groups")
        source, target = _name(rule["from"]), _name(rule["to"])
        if source not in groups or target not in groups:
            raise ValueError("Unknown group in transport policy")
        spec = {k: v for k, v in rule.items() if k not in ("from", "to")}
        candidates = choices(spec)
        for client in groups[source]:
            for server in groups[target]:
                # A single connection carries both directions. Avoid churn when a member leaves.
                if source == target and client <= server:
                    continue
                pair = frozenset((client, server))
                if pair in pairs:
                    raise ValueError("Overlapping policies for one peer pair")
                if members[server].get("dial_only"):
                    if members[client].get("dial_only"):
                        continue
                    dialer, listener = server, client
                else:
                    dialer, listener = client, server
                # A listener must expose the same socket policy to all default dialers.
                label = members[listener].get("listen_profile_set", members[dialer].get("dial_profile_set"))
                pairs[pair] = dialer, listener, sets[label] if label else candidates

    seen = set()
    for override in overrides:
        if not isinstance(override, Mapping) or set(override) not in (
            {"dialer", "listener", "profile"}, {"dialer", "listener", "profiles"},
            {"dialer", "listener", "profile_set"},
        ):
            raise ValueError("Expected dialer, listener and named connection profile(s)")
        client, server = _name(override["dialer"]), _name(override["listener"])
        pair = frozenset((client, server))
        if members.get(server, {}).get("dial_only"):
            raise ValueError("A dial-only member cannot receive connections")
        if pair not in pairs or pair in seen:
            raise ValueError("Pair overrides must uniquely replace an existing connection")
        seen.add(pair)
        spec = {k: v for k, v in override.items() if k not in ("dialer", "listener")}
        pairs[pair] = client, server, choices(spec)

    # Keep the intended profiles intact while excluding a failed direct edge.
    if suspended_pairs is not None:
        if not isinstance(suspended_pairs, list):
            raise ValueError("Expected a list of suspended pairs")
        for link in suspended_pairs:
            if not isinstance(link, list) or len(link) != 2:
                raise ValueError("Each suspension requires two endpoints")
            pair = frozenset(_name(n) for n in link)
            if pair not in pairs:
                raise ValueError("Unknown or duplicate suspension")
            del pairs[pair]

    sockets = {}

    def connect(client, server, transport, port, via):
        if via not in endpoints[client] or via not in endpoints[server]:
            raise ValueError("Missing endpoint for the selected network")
        src, dst = endpoints[client][via], endpoints[server][via]
        proto = SOCKET_PROTOCOL[transport]
        if sockets.setdefault((dst, proto, port), transport) != transport:
            raise ValueError("Two transports require the same listener socket")
        uri = f"{transport}://{dst}:{port}"
        plan[client]["peers"].append({"name": server, "uri": uri})
        if uri not in plan[server]["listeners"]:
            plan[server]["listeners"].append(uri)
        plan[server]["firewall"].append({"src": src, "dst": dst, "proto": proto, "port": port})

    for client, server, candidates in pairs.values():
        for candidate in candidates:
            connect(client, server, *candidate)

    for node in plan.values():
        node["listeners"].sort()
        node["peers"].sort(key=lambda peer: peer["name"])
        node["firewall"].sort(key=lambda grant: (grant["proto"], grant["port"], grant["src"]))
    return plan


def mesh_plan(network):
    """All enrolled peers can transit. Direction only determines who opens the socket."""
    required = {"name", "device", "overlay", "members", "groups", "rules", "reserved_cidrs"}
    optional = {"profiles", "profile_sets", "overrides", "suspended_pairs"}
    redundant = network.get("require_redundancy", False) if isinstance(network, Mapping) else False
    if type(redundant) is not bool:
        raise ValueError("require_redundancy must be boolean")
    if not isinstance(network, Mapping) or not required <= set(network) <= required | optional | {"require_redundancy"}:
        raise ValueError("Invalid network definition")
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,14}", network["device"]):
        raise ValueError("Invalid TUN name")
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,62}", network["name"]):
        raise ValueError("Invalid network name")
    if not network["reserved_cidrs"] or len(network["members"]) < 2:
        raise ValueError("Provide real reserved ranges and at least two peers")
    plan = _topology(network["members"], network["rules"], network["overlay"], network["groups"],
                     reserved_cidrs=network["reserved_cidrs"], **{k: network[k] for k in optional if k in network})
    links = {n: set() for n in plan}
    for n, entry in plan.items():
        for peer in entry["peers"]:
            links[n].add(peer["name"])
            links[peer["name"]].add(n)
    if redundant and len(plan) < 3:
        raise ValueError("Redundancy requires at least three peers")
    for lost in [None, *plan] if redundant else [None]:
        remaining = set(plan) - {lost}
        seen, todo = set(), [next(iter(remaining))]
        while todo:
            name = todo.pop()
            if name in seen:
                continue
            seen.add(name)
            todo.extend((links[name] & remaining) - seen)
        if seen != remaining:
            raise ValueError("Disconnected mesh" if lost is None else "Mesh depends on a single peer")
    return plan


def _key(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9+/]{43}=", value):
        raise ValueError("Invalid mesh key")
    raw = base64.b64decode(value, validate=True)
    if not any(raw) or base64.b64encode(raw).decode() != value:
        raise ValueError("Invalid mesh key")
    return raw


def mesh_peer(network, host, public_keys, private_key, network_secret, mtu=1500, preference="hops"):
    """Private output. Never return a sibling private key, route or proxy grant."""
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    plan = mesh_plan(network)
    if host not in plan or set(public_keys) != set(plan):
        raise ValueError("Public pin set must equal membership")
    if len({_key(key) for key in public_keys.values()}) != len(plan):
        raise ValueError("Each member needs a unique key")
    if not isinstance(network_secret, str) or not re.fullmatch(r"[!-~]{32,256}", network_secret):
        raise ValueError("Expected a high-entropy enrollment secret")
    key = X25519PrivateKey.from_private_bytes(_key(private_key))
    if key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw) != _key(public_keys[host]):
        raise ValueError("Local key does not match the inventory pin")
    if not _integer(mtu) or not 1280 <= mtu <= 1500 or preference not in ("hops", "latency"):
        raise ValueError("Invalid tunnel MTU or path preference")
    node = plan[host]
    prefix = IPv4Network(network["overlay"]).prefixlen
    lines = [f'hostname = "{host}"', f'instance_name = "{network["name"]}"', f'ipv4 = "{node["ipv4"]}/{prefix}"',
             "listeners = " + json.dumps(node["listeners"]), "routes = []", "stun_servers = []",
             "stun_servers_v6 = []", "tcp_stun_servers = []", "[network_identity]",
             f'network_name = "{network["name"]}"', "network_secret = " + json.dumps(network_secret),
             "[secure_mode]", "enabled = true", f'local_private_key = "{private_key}"',
             f'local_public_key = "{public_keys[host]}"', "[flags]", f'dev_name = "{network["device"]}"',
             f"mtu = {mtu + 28}", "latency_first = " + json.dumps(preference == "latency"), "enable_ipv6 = false", "disable_upnp = true", "disable_p2p = true",
             "disable_udp_hole_punching = true", "disable_tcp_hole_punching = true", "private_mode = true",
             "multi_thread = false", 'relay_network_whitelist = ""', "relay_all_peer_rpc = false",
             "proxy_forward_by_system = true"]
    for peer in node["peers"]:
        lines.extend(["[[peer]]", "uri = " + json.dumps(peer["uri"]),
                      f'peer_public_key = "{public_keys[peer["name"]]}"'])
    return "\n".join(lines) + "\n"


def mesh_runtime(network, host, rpc_port, services, health, release_dir, mtu):
    plan = mesh_plan(network)
    node = plan[host]
    if not _integer(rpc_port) or not 1025 <= rpc_port <= 65535:
        raise ValueError("Invalid loopback management port")
    if not isinstance(services, list) or not isinstance(health, Mapping):
        raise ValueError("Invalid mesh policy")
    allowed = []
    for rule in services:
        if not isinstance(rule, Mapping) or set(rule) != {"peers", "proto", "port"}:
            raise ValueError("Mesh services require explicit peers, protocol and port")
        if (rule["proto"] not in ("udp", "tcp") or not _integer(rule["port"]) or
                not 1 <= rule["port"] <= 65535 or rule["port"] == rpc_port or
                not isinstance(rule["peers"], list) or not rule["peers"]):
            raise ValueError("Invalid service grant")
        for peer in rule["peers"]:
            if peer == host or peer not in plan:
                raise ValueError("Invalid service source")
            allowed.append(dict(src=plan[peer]["ipv4"], proto=rule["proto"], port=rule["port"]))
    adjacent = {n: set() for n in plan}
    for n, item in plan.items():
        for peer in item["peers"]:
            adjacent[n].add(peer["name"])
            adjacent[peer["name"]].add(n)
    # Match exact outer addresses, including alternate transport networks.
    endpoints = {}
    for name, member in network["members"].items():
        for addr in [member["address"], *member.get("endpoints", {}).values()]:
            endpoints[addr] = name
    wires, peers = [], {}
    for name, item in plan.items():
        for grant in item["firewall"]:
            src = endpoints[grant["src"]]
            if host not in (name, src):
                continue
            incoming = name == host
            remote = src if incoming else name
            address = grant["src"] if incoming else grant["dst"]
            if grant["port"] == rpc_port or grant["port"] < 1025:
                raise ValueError("Dedicated unprivileged listener ports are required")
            wires.append(dict(grant, incoming=incoming))
            profile = peers.setdefault(remote, dict(ipv4=plan[remote]["ipv4"], addresses=[],
                                       alternates=sorted(adjacent[remote] & adjacent[host])))
            if address not in profile["addresses"]:
                profile["addresses"].append(address)
    limits = dict(interval=(1, 300), successes=(2, 100), failures=(2, 100), cooldown=(1, 86400),
                  max_cooldown=(1, 86400), packet_size=(84, mtu))
    if set(health) != set(limits) or any(not _integer(health[k]) or not lo <= health[k] <= hi
                                         for k, (lo, hi) in limits.items()) or health["cooldown"] > health["max_cooldown"]:
        raise ValueError("Invalid recovery thresholds")
    watch = dict(health, device=network["device"], rpc_port=rpc_port, cli=release_dir + "/easytier-cli", peers=peers)
    return dict(health=watch, device=network["device"], local=node["ipv4"], overlay=network["overlay"],
                addresses=sorted(item["ipv4"] for name, item in plan.items() if name != host),
                wires=wires, grants=allowed)


class FilterModule:
    def filters(self):
        return {"mesh_plan": mesh_plan, "mesh_peer": mesh_peer, "mesh_runtime": mesh_runtime}
