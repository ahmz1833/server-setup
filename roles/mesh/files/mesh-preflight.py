"""Read-only checks before handing an address, device or socket to a peer."""
import json
from ipaddress import IPv4Network
from pathlib import Path
import re
import subprocess
import sys


def run(*args):
    return subprocess.check_output(args, text=True, timeout=8)


def check(policy, pid, addresses, routes, sockets):
    device = policy["device"]
    overlay = IPv4Network(policy["overlay"])
    local = set()
    for link in addresses:
        ips = {entry["local"] for entry in link.get("addr_info", []) if entry["family"] == "inet"}
        if link["ifname"] == device:
            if not pid or ips != {policy["local"]}:
                raise ValueError("Mesh device already in use")
        else:
            local.update(ips)
    for route in routes:
        dst = route.get("dst", "default")
        if dst in ("default", "0.0.0.0/0"):
            continue
        if IPv4Network(dst).overlaps(overlay) and not (pid and route.get("dev") == device):
            raise ValueError("Mesh route collides with another network")
    ports = {("tcp", policy["health"]["rpc_port"])}
    for wire in policy["wires"]:
        if wire["incoming"]:
            if wire["dst"] not in local:
                raise ValueError("Listener address missing from host")
            ports.add((wire["proto"], wire["port"]))
    for line in sockets.splitlines():
        fields = line.split()
        if (fields[0], int(fields[4].rsplit(":", 1)[1])) in ports:
            owners = set(re.findall(r"pid=(\d+),", line))
            if not pid or owners != {str(pid)}:
                raise ValueError("Mesh port already in use")


if __name__ == "__main__":
    policy = json.load(sys.stdin)
    unit = "server-setup-mesh.service"
    pid = 0
    if (Path("/etc/systemd/system") / unit).is_file():
        pid = int(run("systemctl", "show", "-p", "MainPID", "--value", unit))
    if pid and Path(f"/proc/{pid}/exe").resolve().name != "easytier-core":
        sys.exit("Unexpected mesh service process")
    check(policy, pid, json.loads(run("ip", "-j", "address")),
          json.loads(run("ip", "-4", "-j", "route", "show", "table", "all")),
          run("ss", "-H", "-lntup"))
