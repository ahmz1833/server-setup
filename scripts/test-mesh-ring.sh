#!/usr/bin/env bash
# Four equal WSS peers, two independent routes between each opposite pair.
set -euo pipefail
root=$(dirname "$(dirname "$(realpath "$0")")")
for tool in unshare nsenter ip ping python3 wg easytier-core easytier-cli timeout; do
    command -v "$tool" >/dev/null || { echo "Missing $tool" >&2; exit 1; }
done

exec unshare -Urn -- bash -eu -o pipefail -s -- "$root" <<'LAB'
[[ $(id -u) == 0 && -z $(ip -o link show up) ]]
umask 077
ulimit -c 0
work=$(mktemp -d)
cleanup() {
    trap - EXIT
    jobs -p | xargs -r kill -KILL -- 2>/dev/null || true
    wait 2>/dev/null || true
    rm -rf -- "$work"
}
trap cleanup EXIT
trap 'exit 1' INT TERM HUP
cd "$work"
export XTABLES_LOCKFILE="$work/xtables.lock"
export HOME="$work" XDG_CONFIG_HOME="$work" XDG_DATA_HOME="$work" LC_ALL=C
easytier-core --version | grep ' 2\.7\.2-'

python3 -B - "$1/plugins/filter" <<'PY'
from pathlib import Path
import secrets
import subprocess
import sys

sys.path.insert(0, sys.argv[1])
from mesh import mesh_peer, mesh_plan, mesh_runtime
from jinja2 import Environment, FileSystemLoader, StrictUndefined
import json
import os
import shutil

members = {f"lab{i}": dict(group="peers", address=f"192.0.2.{i}", ipv4=f"198.51.100.{i}")
           for i in range(1, 5)}
network = dict(
    name="isolated-ring", require_redundancy=True, device="etlab", overlay="198.51.100.0/24",
    reserved_cidrs=["192.0.2.0/24", "203.0.113.0/24"], groups=["peers"], members=members,
    profiles={"secure": {"transport": "wss", "port": 18443}},
    rules=[{"from": "peers", "to": "peers", "profile": "secure"}],
    overrides=[dict(dialer="lab1", listener="lab4", profile="secure")],
    suspended_pairs=[["lab1", "lab3"], ["lab2", "lab4"]],
)
if os.environ.get("MESH_STALL"):
    network["suspended_pairs"] = []
private = {n: subprocess.check_output(["wg", "genkey"], text=True) for n in members}
pins = {n: subprocess.check_output(["wg", "pubkey"], input=k, text=True).strip() for n, k in private.items()}
secret = secrets.token_hex(32)
role = Path(sys.argv[1]).parents[1] / "roles/mesh"
env = Environment(loader=FileSystemLoader(role / "templates"), undefined=StrictUndefined, trim_blocks=True)
health = dict(interval=1, failures=3, successes=3, cooldown=30, max_cooldown=60, packet_size=1420)
for name, node in mesh_plan(network).items():
    root = Path.cwd() / name
    root.mkdir()
    opposite = "lab" + str((int(name[-1])+1) % 4 + 1)
    services = [dict(peers=[opposite], proto="udp", port=51820)]
    policy = mesh_runtime(network, name, 15888, services, health, str(root), 1500)
    (root / "health.json").write_text(json.dumps(policy["health"]))
    (root / "easytier-cli").symlink_to(shutil.which("easytier-cli"))
    for template in ("guard.nft", "firewall.sh"):
        (root / template).write_text(env.get_template(template + ".j2").render(
            mesh_release_dir=str(root), mesh_rpc_port=15888, mesh_policy=policy) + "\n")
    if network["suspended_pairs"] and not all(len(node[field]) == 1 for field in ("listeners", "peers", "firewall")):
        sys.exit("Each peer must have one listener, one dialer and one ingress grant")
    Path(name + ".toml").write_text(mesh_peer(network, name, pins, private[name].strip(), secret))
PY

declare -a ns core
run() { local node=$1; shift; nsenter -t "${ns[$node]}" -n -- "$@"; }
ip link add sw type bridge
ip link set sw up
for i in 1 2 3 4; do
    unshare -n sleep 300 & ns[$i]=$!
    net=/proc/${ns[$i]}/ns/net
    for j in {1..60}; do
        [[ $net -ef /proc/self/ns/net ]] || break
        sleep .05
    done
    [[ -e $net && ! $net -ef /proc/self/ns/net ]]
    ip link add "port$i" type veth peer name uplink
    ip link set uplink netns "${ns[$i]}"
    ip link set "port$i" master sw up
    run "$i" ip link set lo up
    run "$i" ip addr add "192.0.2.$i/24" dev uplink
    run "$i" ip link set uplink up
    wg genkey > "wg$i"
    wg pubkey < "wg$i" > "wg$i.pub"
done

if [[ -z ${MESH_STALL:-} ]]; then ip link set port2 down; fi
for i in 1 2 3 4; do
    run "$i" bash "lab$i/firewall.sh" up
    run "$i" /usr/bin/python3 -B "$1/roles/mesh/files/mesh-health.py" --check "lab$i/health.json"
    args=(easytier-core --disable-env-parsing -r 127.0.0.1:15888 -c "lab$i.toml" --state-dir "$work/state$i")
    run "$i" timeout 10 "${args[@]}" --check-config >/dev/null 2>&1
    nsenter -t "${ns[$i]}" -n -- "${args[@]}" >/dev/null 2>&1 & core[$i]=$!
    nsenter -t "${ns[$i]}" -n -- /usr/bin/python3 -B "$1/roles/mesh/files/mesh-health.py" "lab$i/health.json" >"lab$i/health.log" 2>&1 &
    j=$(( (i+1)%4+1 ))
    run "$i" ip link add labwg type wireguard
    run "$i" ip addr add "203.0.113.$i/24" dev labwg
    run "$i" ip link set labwg mtu 1420 up
    run "$i" wg set labwg private-key "wg$i" listen-port 51820 peer "$(cat "wg$j.pub")" \
        allowed-ips "203.0.113.$j/32" endpoint "198.51.100.$j:51820"
done

next_hop() {
    run "$1" timeout 3 easytier-cli route 2>/dev/null | awk -F' *[|] *' -v dest="lab$2" '$3 == dest { print $6 }'
}
probe() {
    run "$1" ping -I labwg -nq -c6 -i .15 -M do -s 1392 -W1 "203.0.113.$2" | grep -q ' 0% packet loss'
}

if [[ -n ${MESH_STALL:-} ]]; then
    # Drop only one synthetic echo stream. Preserve WSS keepalives and payload service.
    ready=false
    for attempt in {1..40}; do
        if [[ $(next_hop 1 3) == DIRECT && $(next_hop 3 1) == DIRECT ]] && probe 1 3 && probe 3 1; then ready=true; break; fi
        sleep .5
    done
    "$ready" || { echo "No initial bidirectional delivery"; exit 1; }
    sleep 4
    run 1 nft add table inet synthetic
    run 1 nft 'add chain inet synthetic cut { type filter hook output priority -50; policy accept; }'
    run 1 nft 'add rule inet synthetic cut ip daddr 198.51.100.3 icmp type echo-request counter drop'
    for attempt in {1..30}; do
        if run 1 nft list set inet mesh_guard quarantine | grep -q '192.0.2.3'; then break; fi
        sleep .5
    done
    run 1 nft delete table inet synthetic
    if ! run 1 nft list set inet mesh_guard quarantine | grep -q '192.0.2.3'; then
        echo "No automatic quarantine"
        run 1 easytier-cli --no-trunc route
        head -4 lab1/health.log
        exit 1
    fi
    echo "Direct edge withdrawn by monitor"
    ready=false
    for attempt in {1..35}; do
        if [[ $(next_hop 1 3) =~ ^lab[24]$ ]] && probe 1 3 && probe 3 1; then ready=true; break; fi
        sleep .25
    done
    "$ready" || { echo "No relayed bidirectional delivery"; exit 1; }
    echo "WireGuard relayed through $(next_hop 1 3)"
    for attempt in {1..70}; do
        if [[ $(next_hop 1 3) == DIRECT && $(next_hop 3 1) == DIRECT ]] && probe 1 3 && probe 3 1; then
            echo "Direct WireGuard delivery recovered without reconfiguration"
            exit 0
        fi
        sleep .5
    done
    echo "Direct edge did not return"
    exit 1
fi

# Isolate one alternative without restarting any peer. Confirm transit and payload both ways.
for down in 2 4 1 3; do
    relay=$(( (down+1)%4+1 ))
    a=$(( down%4+1 ))
    b=$(( (down+2)%4+1 ))
    ip link set "port$down" down
    begin=$SECONDS
    until [[ $(next_hop "$a" "$b") == "lab$relay" && $(next_hop "$b" "$a") == "lab$relay" ]] &&
          probe "$a" "$b" && probe "$b" "$a"; do
        kill -0 "${core[@]}" || { echo "A peer exited" >&2; exit 1; }
        if (( SECONDS - begin >= 48 )); then
            echo "No bidirectional delivery via peer $relay with peer $down offline" >&2
            exit 1
        fi
        sleep .5
    done
    echo "Peer $relay relayed $a and $b at MTU 1420 in $((SECONDS-begin))s with peer $down offline"
    ip link set "port$down" up
done
LAB
