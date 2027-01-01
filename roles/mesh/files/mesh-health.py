#!/usr/bin/python3
"""Temporarily withdraw a stalled direct edge, with expiry owned by nftables."""
from concurrent.futures import ThreadPoolExecutor
from ipaddress import IPv4Address
import json
from pathlib import Path
import re
import subprocess
import sys
import time


def validate(config):
    ranges = {"rpc_port": (1025, 65535), "interval": (1, 300), "failures": (2, 100),
              "successes": (2, 100), "cooldown": (1, 86400), "max_cooldown": (1, 86400),
              "packet_size": (84, 65535)}
    if not isinstance(config, dict) or set(config) != set(ranges) | {"device", "cli", "peers"}:
        raise ValueError("Invalid health settings")
    for field, (low, high) in ranges.items():
        if type(config[field]) is not int or not low <= config[field] <= high:
            raise ValueError("Invalid " + field)
    cli = Path(config["cli"])
    if (not cli.is_absolute() or cli.name != "easytier-cli" or ".." in cli.parts
            or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,14}", config["device"])
            or config["cooldown"] > config["max_cooldown"]):
        raise ValueError("Invalid health configuration")
    peers = config["peers"]
    if not isinstance(peers, dict) or not peers:
        raise ValueError("Missing peers")
    seen = set()
    for name, peer in peers.items():
        if (not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", name) or not isinstance(peer, dict)
                or not {"ipv4", "addresses"} <= set(peer) <= {"ipv4", "addresses", "alternates"}
                or not isinstance(peer["addresses"], list) or not peer["addresses"]):
            raise ValueError("Invalid peer")
        alternates = peer.get("alternates", [])
        if (not isinstance(alternates, list) or name in alternates or set(alternates) - peers.keys()
                or len(set(alternates)) != len(alternates)):
            raise ValueError("Invalid transit candidates")
        for addr in [peer["ipv4"], *peer["addresses"]]:
            ip = IPv4Address(addr)
            if (str(ip) != addr or ip.is_loopback or ip.is_multicast or ip.is_link_local
                    or ip.is_reserved or ip.is_unspecified or ip in seen):
                raise ValueError("Expected distinct unicast addresses")
            seen.add(ip)
    return config


def direct(config):
    result = subprocess.run([config["cli"], "-p", "127.0.0.1:" + str(config["rpc_port"]),
                             "--no-trunc", "route"], check=True, text=True, timeout=2,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    found = {}
    header = False
    for row in result.stdout.splitlines():
        fields = [v.strip() for v in row.split("|")]
        if len(fields) < 14:
            continue
        if fields[1:3] == ["ipv4", "hostname"]:
            header = fields[5] == "next_hop_hostname" and fields[10] == "next_hop_hostname_lat_first"
            if not header:
                raise ValueError("Unknown route table")
            continue
        if not header or fields[2] not in config["peers"]:
            continue
        name = fields[2]
        if name in found or fields[1].split("/")[0] != config["peers"][name]["ipv4"]:
            raise ValueError("Ambiguous route")
        found[name] = fields[5] == fields[10] == "DIRECT"
    return {name for name, connected in found.items() if connected}


def probe(config, name):
    result = subprocess.run(["/usr/bin/ping", "-4", "-n", "-q", "-c1", "-W1", "-M", "do",
                             "-I", config["device"], "-s", str(config["packet_size"] - 28),
                             config["peers"][name]["ipv4"]], timeout=2,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    # Only a completed probe with no reply counts as a delivery failure.
    return {0: True, 1: False}.get(result.returncode)


def quarantine(addresses, timeout):
    entries = ", ".join(f"{ip} timeout {timeout}s" for ip in addresses)
    subprocess.run(["/usr/sbin/nft", "-f", "-"], text=True,
                   input="add element inet mesh_guard quarantine { " + entries + " }\n",
                   check=True, timeout=2, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


class Monitor:
    def __init__(self, config):
        self.config = validate(config)
        self.streaks = {}
        self.backoff = {}
        self.retry_at = {}
        self.last = None

    def observe(self, now, samples):
        cfg = self.config
        if self.last is None or now - self.last > 2 * cfg["interval"] + 4:
            self.streaks.clear()
        self.last = now
        healthy = set()
        for name in cfg["peers"]:
            streak = self.streaks.get(name, 0)
            if now < self.retry_at.get(name, 0) or samples.get(name) is None:
                streak = 0
            elif samples[name]:
                streak = max(0, streak) + 1
                if streak >= cfg["successes"]:
                    healthy.add(name)
                    self.backoff.pop(name, None)
            else:
                streak = min(0, streak) - 1
            self.streaks[name] = streak

        # Give native routing a round to converge before touching another edge.
        for name, peer in cfg["peers"].items():
            if self.streaks[name] > -cfg["failures"] or not healthy.intersection(peer.get("alternates", [])):
                continue
            delay = self.backoff.get(name, cfg["cooldown"])
            quarantine(peer["addresses"], delay)
            self.retry_at[name] = now + delay
            self.backoff[name] = min(2 * delay, cfg["max_cooldown"])
            self.streaks.clear()
            print(f"Withdrew one direct edge for {delay}s", flush=True)
            break

    def measure(self, workers):
        start = time.monotonic()
        before = sorted(direct(self.config))
        samples = dict(zip(before, workers.map(lambda n: probe(self.config, n), before)))
        after = direct(self.config)
        now = time.monotonic()
        if now - start > 4:
            self.streaks.clear()
            return
        self.observe(now, {name: samples[name] for name in after.intersection(samples)})

    def run(self):
        with ThreadPoolExecutor(max_workers=16) as workers:
            while True:
                start = time.monotonic()
                try:
                    self.measure(workers)
                except (OSError, ValueError, subprocess.SubprocessError):
                    self.streaks.clear()
                    print("Mesh health observation unavailable", file=sys.stderr, flush=True)
                time.sleep(max(0, start + self.config["interval"] - time.monotonic()))


if __name__ == "__main__":
    check = len(sys.argv) == 3 and sys.argv[1] == "--check"
    if len(sys.argv) != 2 and not check:
        sys.exit("Usage: mesh-health.py [--check] health.json")
    try:
        monitor = Monitor(json.loads(Path(sys.argv[-1]).read_text()))
    except (ValueError, TypeError, OSError):
        sys.exit("Invalid health settings")
    if not check:
        monitor.run()
