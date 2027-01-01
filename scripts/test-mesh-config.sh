#!/usr/bin/env bash
# Run against a local Linux x86_64 EasyTier release archive. Requires Linux user and network namespaces.
set -euo pipefail
if [[ $# != 1 || ! -f $1 ]]; then
    echo "Usage: $0 /path/to/easytier-linux-x86_64-vVERSION.zip" >&2
    exit 2
fi
work=$(mktemp -d /tmp/mesh.XXXXXXXXXX)
trap 'rm -rf -- "$work"' EXIT
cp -- "$1" "$work/source.zip"
cd "$(dirname "$0")/.."

# Keep Ansible's cache, connection, inventory and configuration local to the fixture.
deps=${ANSIBLE_COLLECTIONS_PATH:-$HOME/.ansible/collections:/usr/share/ansible/collections}
env -i PATH="$PATH" HOME="$work" ANSIBLE_COLLECTIONS_PATH="$work/collections:$deps" \
    unshare -Urn -- bash -eu -o pipefail <<'LAB'
export ANSIBLE_LOCAL_TEMP="$HOME/tmp" ANSIBLE_REMOTE_TEMP="$HOME/remote" ANSIBLE_CONFIG="$HOME/ansible.cfg"
echo '[defaults]' > "$ANSIBLE_CONFIG"
ansible-galaxy collection build --output-path "$HOME/dist" >/dev/null
ansible-galaxy collection install --force --offline --no-deps -p "$HOME/collections" "$HOME"/dist/*.tar.gz >/dev/null
test -f "$HOME/collections/ansible_collections/ahmz1833/server_setup/roles/mesh/tasks/main.yml"
cd "$HOME"
umask 077
cat >configure.yml <<'YAML'
---
- name: Exercise symmetric membership
  hosts: peer1
  connection: local
  gather_facts: false
  roles:
    - role: ahmz1833.server_setup.mesh
YAML
python3 - <<'PY'
import base64
import copy
from pathlib import Path
import re
import secrets
import stat
import subprocess
import sys
import tomllib

from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
import yaml


def encoded(raw):
    return base64.b64encode(raw).decode("ascii")


# The middle peer has both a listener and a pinned outbound connection.
members = {f"peer{i}": dict(group="allpeers", address=f"192.0.2.{i+1}", ipv4=f"198.51.100.{i+1}")
           for i in range(3)}
keys = {name: X25519PrivateKey.generate() for name in members}
network = dict(name="example", device="etmesh", overlay="198.51.100.0/24",
               reserved_cidrs=["203.0.113.0/24"], groups=["allpeers"], members=members,
               rules=[{"from": "allpeers", "to": "allpeers", "profile": "stream"}],
               profiles={"stream": {"transport": "wss", "port": 18443}})
variables = dict(mesh_install=True, mesh_configure=True, mesh_release_root=str(Path.home() / "private"),
                 mesh_network=network, mesh_network_secret=secrets.token_hex(32),
                 mesh_private_key=encoded(keys["peer1"].private_bytes_raw()),
                 mesh_public_keys={n: encoded(k.public_key().public_bytes_raw()) for n, k in keys.items()},
                 asset_origin_scheme="file:///", asset_url=str(Path.home() / "source.zip"),
                 ansible_python_interpreter=sys.executable)
config = Path("private/2.7.2/mesh.toml")
params = Path("vars.yml")


def run(label, values, *, check=False, reject=False):
    print(f"Checking {label}", flush=True)
    params.write_text(yaml.safe_dump(values))
    if stat.S_IMODE(params.stat().st_mode) != 0o600:
        sys.exit("Unexpected fixture permissions")
    args = ["ansible-playbook", "-i", "peer1,", "configure.yml", "-e", "@vars.yml", "--diff"]
    if check:
        args.append("--check")
    result = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    for value in (variables["mesh_network_secret"], variables["mesh_private_key"], values["mesh_private_key"]):
        if value in result.stdout:
            sys.exit("Ansible output disclosed secret material")
    recap = re.search(r"^peer1\s+: .*changed=(\d+)\s+unreachable=0\s+failed=(\d+)", result.stdout, re.M)
    if not recap or int(recap[2]) != int(reject) or result.returncode != (2 if reject else 0):
        # Only report the last task name, never log the play output or configuration.
        tasks = re.findall(r"^TASK \[(.+?)\]", result.stdout, re.M)
        sys.exit("Unexpected result at " + (tasks[-1] if tasks else "play startup"))
    return int(recap[1])


run("fresh dry run", variables, check=True)
if config.exists():
    sys.exit("Dry run installed a configuration")
if Path("/run/systemd/system").is_dir() and Path("/dev/net/tun").exists():
    subprocess.run(["ip", "link", "set", "lo", "up"], check=True)
    subprocess.run(["ip", "address", "add", "192.0.2.2/24", "dev", "lo"], check=True)
    runtime = dict(variables, mesh_service_state="started", mesh_rpc_port=15888,
                   mesh_release_root="/" + Path.home().name)
    run("runtime dry run", runtime, check=True)
    if Path(runtime["mesh_release_root"]).exists():
        sys.exit("Dry run wrote a release")
run("installation", variables)
info = config.lstat()
if info.st_uid or not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600:
    sys.exit("Expected a root-only regular configuration")
original = config.read_bytes()
data = tomllib.loads(original.decode())
if (data["network_identity"]["network_secret"] != variables["mesh_network_secret"]
        or not data["secure_mode"]["enabled"]
        or data["secure_mode"]["local_private_key"] != variables["mesh_private_key"]
        or data["listeners"] != ["wss://192.0.2.2:18443"]
        or len(data["peer"]) != 1
        or data["peer"][0]["uri"] != "wss://192.0.2.1:18443"
        or data["peer"][0]["peer_public_key"] != variables["mesh_public_keys"]["peer0"]):
    sys.exit("Unexpected mesh identity, peer pin or socket topology")
if run("idempotence", variables) or config.read_bytes() != original:
    sys.exit("Unexpected change on repeat")

for case in ("mismatched key", "unknown profile", "overlapping network"):
    candidate = copy.deepcopy(variables)
    if case == "mismatched key":
        candidate["mesh_private_key"] = encoded(X25519PrivateKey.generate().private_bytes_raw())
    elif case == "unknown profile":
        candidate["mesh_network"]["rules"][0]["profile"] = "missing"
    else:
        candidate["mesh_network"]["reserved_cidrs"].append("198.51.100.64/26")
    run(case, candidate, reject=True)
    if config.read_bytes() != original:
        sys.exit("Invalid input replaced the known-good configuration")
print("Mesh configuration checks passed")
PY
LAB
