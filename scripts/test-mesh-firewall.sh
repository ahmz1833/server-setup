#!/usr/bin/env bash
# A peer namespace supplies the outer addresses and simulates an untrusted TUN.
set -euo pipefail
root=$(dirname "$(dirname "$(realpath "$0")")")
exec unshare -Urn -- bash -eu -o pipefail -s -- "$root" <<'LAB'
[[ $(id -u) == 0 && -z $(ip -o link show up) ]]
umask 077
work=$(mktemp -d /tmp/mesh.XXXXXXXXXX)
cleanup() {
    trap - EXIT
    jobs -p | xargs -r kill -KILL -- 2>/dev/null || true
    wait 2>/dev/null || true
    rm -rf -- "$work"
}
trap cleanup EXIT
trap 'exit 1' INT TERM HUP
cd "$work"
export HOME="$work" XTABLES_LOCKFILE="$work/xtables.lock"

python3 -B - "$1" <<'PY'
from pathlib import Path
import sys
from jinja2 import Environment, FileSystemLoader, StrictUndefined

root = Path(sys.argv[1])
sys.path.insert(0, str(root / "plugins/filter"))
from mesh import mesh_runtime

members = {f"lab{i}": dict(group="peers", address=f"192.0.2.{i}", ipv4=f"198.51.100.{i}")
           for i in range(1, 4)}
network = dict(name="example", device="etlab", overlay="198.51.100.0/24",
               reserved_cidrs=["192.0.2.0/24", "203.0.113.0/24"], groups=["peers"], members=members,
               rules=[{"from": "peers", "to": "peers", "profiles": ["stream", "datagram"]}],
               profiles={"stream": dict(transport="wss", port=18443), "datagram": dict(transport="udp", port=18443)})
health = dict(interval=1, failures=2, successes=3, cooldown=3, max_cooldown=10, packet_size=1420)
services = [dict(peers=["lab1"], proto=p, port=18080) for p in ("tcp", "udp")]
params = dict(network=network, host="lab2", rpc_port=15888, services=services, health=health,
              release_dir=str(Path.cwd()), mtu=1500)
policy = mesh_runtime(**params)
for invalid in (dict(rpc_port=18443), dict(health=dict(health, packet_size=1501)),
                dict(services=[dict(services[0], peers=["lab4"])]),
                dict(services=[dict(services[0], port=15888)])):
    try:
        mesh_runtime(**{**params, **invalid})
    except ValueError:
        continue
    sys.exit("Unexpected acceptance of invalid runtime policy")
env = Environment(loader=FileSystemLoader(root / "roles/mesh/templates"), undefined=StrictUndefined, trim_blocks=True)
for name in ("guard.nft", "firewall.sh"):
    Path(name).write_text(env.get_template(name + ".j2").render(mesh_policy=policy, mesh_rpc_port=params["rpc_port"],
                                                               mesh_release_dir=params["release_dir"]) + "\n")
PY

cat >echo.py <<'PY'
from itertools import product
import selectors
import socket
import sys
from pathlib import Path

if sys.argv[1] == "serve":
    listeners = selectors.DefaultSelector()
    for addr, port in product(sys.argv[3:], (18443, 18080, 18081)):
        for kind in (socket.SOCK_STREAM, socket.SOCK_DGRAM):
            sock = socket.socket(type=kind)
            sock.bind((addr, port))
            if kind == socket.SOCK_STREAM:
                sock.listen()
            listeners.register(sock, selectors.EVENT_READ)
    Path(sys.argv[2]).touch()
    while True:
        for key, _ in listeners.select():
            listener = key.fileobj
            if listener.type == socket.SOCK_STREAM:
                conn, _ = listener.accept()
                with conn:
                    conn.sendall(b"ok")
            else:
                _, peer = listener.recvfrom(16)
                listener.sendto(b"ok", peer)

expected, src, dst, port = sys.argv[1:]
for kind in (socket.SOCK_STREAM, socket.SOCK_DGRAM):
    with socket.socket(type=kind) as sock:
        sock.settimeout(0.25)
        sock.bind((src, 0))
        try:
            sock.connect((dst, int(port)))
            if kind == socket.SOCK_DGRAM:
                sock.send(b"?")
            ok = sock.recv(16) == b"ok"
        except (TimeoutError, PermissionError):
            ok = False
        if ok != (expected == "allow"):
            sys.exit(f"Expected {expected} for {kind.name} {src} -> {dst}:{port}")
PY

ip link set lo up
unshare -n sleep 90 & peer=$!
net=/proc/$peer/ns/net
for _ in {1..60}; do
    [[ $net -ef /proc/self/ns/net ]] || break
    sleep .05
done
[[ -e $net && ! $net -ef /proc/self/ns/net ]]
remote() { nsenter -t "$peer" -n -- "$@"; }
remote ip link set lo up
link() {
    ip link add "$1" type veth peer name "$1p"
    ip link set "$1p" netns "$peer"
    ip addr add "$2.2/24" dev "$1"
    for i in 1 3 4; do remote ip addr add "$2.$i/24" dev "$1p"; done
    ip link set "$1" up
    remote ip link set "$1p" up
}
link outer 192.0.2
link etlab 198.51.100
ip addr add 203.0.113.1/32 dev lo
remote ip route add 203.0.113.1 via 198.51.100.2
python3 echo.py serve ready 192.0.2.2 198.51.100.2 203.0.113.1 &
nsenter -t "$peer" -n -- python3 echo.py serve remote-ready 192.0.2.1 &
for _ in {1..60}; do
    [[ -e ready && -e remote-ready ]] && break
    sleep .05
done
[[ -e ready && -e remote-ready ]]

inbound() { remote python3 echo.py "$1" 192.0.2.3 192.0.2.2 18443; }
outbound() { python3 echo.py "$1" 192.0.2.2 192.0.2.1 18443; }
overlay() { remote python3 echo.py "$1" "198.51.100.$2" 198.51.100.2 "$3"; }
outside() { remote python3 echo.py "$1" 198.51.100.1 203.0.113.1 18080; }
probe() { ping -nqc1 -W0.3 -I 198.51.100.2 198.51.100.1 >/dev/null 2>&1; }
deny() { if "$@" >/dev/null 2>&1; then echo "Unexpected delivery: $*" >&2; exit 1; fi; }

# Demonstrate that the denied targets would answer without policy.
overlay allow 3 18080
overlay allow 1 18081
outside allow
remote python3 echo.py allow 192.0.2.4 192.0.2.2 18443
bash -n firewall.sh
nft -c -f guard.nft
nft -f guard.nft
nft -f guard.nft
if [[ -x /usr/sbin/iptables ]]; then
    iptables -A INPUT -m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT
    iptables -A INPUT -j DROP
    bash firewall.sh up
    bash firewall.sh up
    [[ $(iptables -S INPUT | grep -c '^-A INPUT -j SS-MESH-IN$') == 1 ]]
else
    echo "Skipped iptables wrapper (requires /usr/sbin/iptables)" >&2
fi
probe
remote ping -nqc1 -W1 -I 198.51.100.1 198.51.100.2 >/dev/null
deny remote ping -nqc1 -W1 -I 198.51.100.4 198.51.100.2
overlay allow 1 18080
overlay deny 3 18080
overlay deny 1 18081
outside deny
remote python3 echo.py deny 192.0.2.4 192.0.2.2 18443
echo 'ICMP and exact TCP/UDP grants passed. Unsolicited and host access blocked.'

inbound allow
outbound allow
nft 'add element inet mesh_guard quarantine { 192.0.2.3 timeout 3s }'
nft -f guard.nft
inbound deny
outbound allow
nft 'add element inet mesh_guard quarantine { 192.0.2.1 timeout 3s }'
outbound deny
overlay allow 1 18080
for _ in {1..50}; do
    entries=$(nft list set inet mesh_guard quarantine)
    [[ $entries == *192.0.2.* ]] || break
    sleep .1
done
inbound allow
outbound allow
echo 'Scoped TCP and UDP quarantine survived reload and expired automatically.'

if [[ -x /usr/sbin/iptables ]]; then
    bash firewall.sh down
    bash firewall.sh down
    deny iptables -S SS-MESH-IN
    deny iptables -C INPUT -j SS-MESH-IN
    iptables -D INPUT -j DROP
fi
ip link set etlab down
ip link set etlab name outside
ip link set outside up
deny probe
overlay deny 1 18080
nft delete table inet mesh_guard
probe
overlay allow 1 18080
echo 'Fallback stayed blocked after shutdown, positive controls passed.'
LAB
