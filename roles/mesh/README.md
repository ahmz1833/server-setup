# Mesh

Use `ahmz1833.server_setup.mesh` to install, configure and supervise EasyTier
on equal peers. Installation alone leaves services, peer identities, traffic
and routes unchanged. Existing releases remain in place.

## Installation

See [the example play](examples/install.yml). The target needs Linux x86_64,
root privileges, Python 3 with zipfile and HTTPS access to GitHub releases.
Use `mesh` for the role or `mesh-install` for installation. Check the play with
`--check --diff` and an explicit limit before applying. Verify the version and
repeat the check for zero changes.

| Variable | Default | Meaning |
| --- | --- | --- |
| `mesh_install` | `false` | Opt in to installation and verification. Disabling preserves existing files. |
| `mesh_version` | `2.7.2` | Release pinned by archive and executable SHA-256 digests in the collection. |
| `mesh_release_root` | `/usr/local/lib/easytier` | Trusted absolute path outside PATH. Use a dedicated root-owned location without symlinks. |

The role checks directory ownership, then uses the collection's `asset` role to
download `release.zip` as a file. It verifies the archive before reading the
single core member, verifies the executable bytes and installs with a
non-overwriting hard link. The version directory and executable are mode
0700. The archive and asset version marker are non-executable inside the
private directory. An existing binary must pass verification before the
role runs `--version`. An unexpected digest stops the play. Investigate the
file and its origin before removing or replacing it.

For an offline regression on Linux, run
`scripts/test-mesh.sh /path/to/easytier-linux-x86_64-v2.7.2.zip` with
Ansible, the collection dependencies and user and network namespaces
available. The fixture builds a collection and runs against a temporary local
inventory. It checks installation, idempotence and rejection of modified files.

## Peer configuration

The [three-peer example](examples/peers.yml) prepares a protected configuration.
Set the variables in group and host inventory so the same play works for each
member. Keep actual addresses, ports, profiles, identity material and keys in
vault. Configuration needs Python cryptography on the controller. Each
`mesh_private_key` is the local peer's base64 X25519 private key. Supply the
exact `mesh_public_keys` mapping by inventory name and a random
`mesh_network_secret` (32–256 printable non-space ASCII characters) shared
by the trusted members. The local key must match its pin. Treat all members as
trusted administrators of the network. A dialer pins the listener. The shared
secret alone cannot enforce a per-member incoming identity allowlist. Remove
firewall access, withdraw old pins and rotate the network credential on all
remaining peers after removal. Fence stale machines until reconciled.

| Variable | Default | Behavior |
| --- | --- | --- |
| `mesh_configure` | `false` | With `mesh_install`, render mode 0600 `mesh.toml` in the version directory and check it before replacement. |
| `mesh_network` | `{}` | One common definition with name, device, overlay, reserved_cidrs, groups, members and rules. |
| `mesh_private_key`, `mesh_network_secret` | empty | Required for configuration. Never pass these as command-line arguments. |
| `mesh_public_keys` | `{}` | Each member needs a distinct pin. |
| `mesh_mtu` | `1500` | Usable encrypted tunnel MTU per host, 1280–1500. The pinned core needs 28 additional bytes in its setting. |
| `mesh_preference` | `hops` | Native route selection by hop count or `latency`. |
| `mesh_service_state` | `unmanaged` | `started` supervises the peer and monitor. `stopped` disables the peer and stops both units. |
| `mesh_rpc_port` | `0` | Set a dedicated loopback port above 1024 to start. The guard limits management calls to root. |
| `mesh_services` | `[]` | Explicit overlay ingress rules, e.g. `[{peers: [west], proto: tcp, port: 8443}]` on east. No forwarding to other host addresses. |
| `mesh_restart_seconds` | `5` | Systemd restart interval, 1–300. |
| `mesh_health` | see below | Per-host round thresholds, probe size and retry policy. |

The network is symmetric. Any member can relay traffic within its network.
Group direction controls socket initiation. One established connection carries
both directions. A same-group rule uses one deterministic dialer per pair.
A member with `dial_only: true` opens outbound connections and accepts none.
Two dial-only members need a third peer. New members inherit group rules.
Compile the complete membership on each host and apply changes to both ends.
Set `mesh_network.require_redundancy: true` to reject plans that disconnect
after losing any one peer, including during planned suspensions. This checks
configured paths only. It defaults to false to support two-member networks.

- Set `dial_profile_set` or `listen_profile_set` on a member to change its
  outgoing or incoming connections. Pair overrides take precedence, followed
  by the listener setting, the dialer setting and finally the group rule.
  Overrides apply after determining which peer can receive connections.
  Keep these settings in the shared membership map so both ends agree.
  Use host variables for local MTU, route preference, probe policy and grants.

- Set `profiles` by name, each with a `transport` (wss, ws, tcp, quic or udp),
  a dedicated port above 1024 and optionally `via` for a named underlay.
  Both peers supply the corresponding local address under `endpoints`.
  Native WSS in 2.7.2 skips X.509 validation. Peer pins apply independently.
- A rule names `from` and `to` groups and one of `profile`, `profiles` or
  `profile_set`. Named `profile_sets` are lists of profile names. Concurrent
  profiles offer alternatives. List order gives no failover priority.
- An `overrides` entry selects a specific dialer, listener and replacement
  profiles for an existing pair. Reserve `suspended_pairs` for administrative
  exclusions. Leave intermittent edges enrolled for automatic retry.
- Include all host, provider, pod, Service and storage networks under
  `reserved_cidrs`. Check live addresses, routes, ports and TUN names for
  collisions before activation. Startup checks live IPv4 routes, addresses, listener ports and the device.
  The compiler rejects disconnected plans,
  duplicates and reserved range overlaps. It cannot detect provider filtering.

## Runtime and recovery

Set `mesh_service_state: started` with installation, configuration and a
dedicated `mesh_rpc_port`. Use Linux systemd, TUN, nft, iptables, iproute2 and
iputils ping. Run the core firewall role with the same inventory setting so
its enforcement loop preserves the mesh jump. Use `mesh-configure` to prepare
files, `mesh-service` for the full transition and `mesh-install` for the binary
only. Avoid applying a broader inherited tag to a partial rollout. Update one
peer at a time, checking an alternate path before each restart.

The service installs a private CLI and starts one core per host, independent
of cluster services. One peer monitor observes the native route before and
after each do-not-fragment probe. Native routing handles disconnected peers.
When both route columns identify a direct edge and it repeatedly fails, the
monitor can isolate its transport sockets. Another repeatedly healthy neighbor
must be configured adjacent to the target. That check cannot prove the far
leg is healthy. All profiles for the peer share this quarantine. Kernel expiry
allows automatic retries. A recovered peer can carry transit again without
an inventory change. Readmission may temporarily interrupt traffic. Process
restart clears in-memory counters. The kernel timeout is independent.

Set the whole `mesh_health` mapping when overriding defaults.

```yaml
mesh_health:
  interval: 3
  failures: 3
  successes: 5
  cooldown: 30
  max_cooldown: 600
  packet_size: 1280
```

Intervals and cooldowns are seconds. Packet size includes the IPv4 header.
Successes qualify an alternate and reset backoff. Repeated withdrawals double
the cooldown up to the cap. Check both systemd units, packet counters and
application delivery after activation. A local readiness check cannot
establish end-to-end delivery or a maximum failover interval.

The managed chains are `SS-MESH-IN` and `inet mesh_guard`. Reserve these names.
When stopped, the service removes the INPUT jump and preserves the nft guard
against fallback. Keep the guard until dependent routes have been retired.
Stopping does not erase keys or binaries. Restore the last working inventory
and reapply to roll back. Do not change the overlay while applications depend
on it.

Offline checks use synthetic addresses and disposable keys. Run
`scripts/test-mesh-config.sh` with the same archive as the installer test,
`python3 -B scripts/test-mesh-policy.py`, `python3 -B scripts/test-mesh-health.py`, `scripts/test-mesh-firewall.sh`
and `scripts/test-mesh-ring.sh`. The ring needs the pinned core and CLI, wg,
iproute2 and ping on PATH. Each peer must carry full-sized inner WireGuard
traffic when its alternate is absent.

Run `MESH_STALL=1 scripts/test-mesh-ring.sh` to connect every pair, suppress
one direct echo stream while keeping its WSS connection open and check that
the monitor withdraws the edge. The test requires bidirectional inner
WireGuard delivery through a relay and again after automatic readmission.
It simulates probe loss. It cannot establish that all application failures
will be observable by ICMP.
