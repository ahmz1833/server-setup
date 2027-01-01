#!/usr/bin/env python3
"""Offline controller checks. No CLI, packet or nft command runs."""
from concurrent.futures import ThreadPoolExecutor
import importlib.util
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

source = Path(__file__).resolve().parents[1] / "roles/mesh/files/mesh-health.py"
spec = importlib.util.spec_from_file_location("mesh_health", source)
health = importlib.util.module_from_spec(spec)
spec.loader.exec_module(health)

HEADER = ("| ipv4 | hostname | proxy_cidrs | next_hop_ipv4 | next_hop_hostname | next_hop_lat | path_len |"
          " path_latency | next_hop_ipv4_lat_first | next_hop_hostname_lat_first | path_len_lat_first |"
          " path_latency_lat_first | version |\n")


def row(n, first="DIRECT", second="DIRECT"):
    return (f"| 192.0.2.{n}/24 | peer{n} | | {first} | {first} | 0.44 | 1 | 500 | "
            f"{second} | {second} | 1 | 500 | 2.7.2 |\n")


def fixture():
    return dict(device="etmesh", rpc_port=15888, cli="/opt/mesh/easytier-cli", interval=1,
                failures=2, successes=2, cooldown=5, max_cooldown=12, packet_size=1420,
                peers={f"peer{i}": dict(ipv4=f"192.0.2.{i}", addresses=[f"198.51.100.{i}", f"203.0.113.{i}"],
                                         alternates=[f"peer{n}" for n in (1, 2, 3) if i != n])
                       for i in (1, 2, 3)})


class HealthTest(unittest.TestCase):
    def setUp(self):
        self.cfg = fixture()
        self.monitor = health.Monitor(self.cfg)
        command = patch.object(health.subprocess, "run")
        self.command = command.start()
        self.addCleanup(command.stop)

    def tick(self, now, a=False, b=True, c=None):
        self.monitor.observe(now, {"peer1": a, "peer2": b, "peer3": c})

    def test_probes_bound_to_overlay_and_do_not_fragment(self):
        for status, expected in [(0, True), (1, False), (2, None), (-9, None)]:
            self.command.return_value.returncode = status
            self.assertIs(health.probe(self.cfg, "peer1"), expected)
            cmd = self.command.call_args[0][0]
            self.assertEqual(cmd[-7:], ["-M", "do", "-I", "etmesh", "-s", "1392", "192.0.2.1"])

    def test_both_direct_route_views_and_exact_member_match(self):
        answer = self.command.return_value
        answer.stdout = HEADER + row(1) + row(2, "peer3") + row(3, "DIRECT", "peer2") + row(4)
        self.assertEqual(health.direct(self.cfg), {"peer1"})
        self.assertEqual(self.command.call_args[0][0][1:], ["-p", "127.0.0.1:15888", "--no-trunc", "route"])
        answer.stdout = row(1)
        self.assertFalse(health.direct(self.cfg))
        for output in [HEADER.replace("hostname_lat_first", "other") + row(1),
                       HEADER + row(1) * 2, HEADER + row(1).replace("192.0.2.1", "192.0.2.3")]:
            answer.stdout = output
            with self.assertRaises(ValueError):
                health.direct(self.cfg)

    def test_one_withdrawal_at_a_time_and_kernel_expiry(self):
        self.tick(1, c=False)
        self.command.assert_not_called()
        self.tick(2, c=False)
        self.command.assert_called_once()
        args, kwargs = self.command.call_args
        self.assertEqual(args[0], ["/usr/sbin/nft", "-f", "-"])
        self.assertEqual(kwargs["input"], "add element inet mesh_guard quarantine { "
                         "198.51.100.1 timeout 5s, 203.0.113.1 timeout 5s }\n")
        self.tick(3, c=False)
        self.assertEqual(self.command.call_count, 1)

    def test_failed_unrelated_missing_and_unstable_alternate(self):
        self.tick(1, b=False)
        self.tick(2, b=False)
        self.tick(3, b=None)
        self.tick(4)
        self.tick(5, b=None)
        self.cfg["peers"]["peer1"]["alternates"] = ["peer3"]
        self.tick(6)
        self.tick(7)
        self.command.assert_not_called()

    def test_each_member_can_be_the_alternate(self):
        for i in (1, 2, 3):
            monitor = health.Monitor(fixture())
            for t in (1, 2):
                monitor.observe(t, {f"peer{n}": n == i for n in (1, 2, 3)})
            self.assertEqual(self.command.call_count, i)
            self.assertNotIn(f"198.51.100.{i} ", self.command.call_args[1]["input"])

    def test_stale_gap_and_route_change_during_probe(self):
        self.tick(1)
        self.tick(50)
        with ThreadPoolExecutor(max_workers=2) as workers, patch.object(health, "probe", return_value=False), \
                patch.object(health, "direct", side_effect=[{"peer1", "peer2"}, {"peer2"}]), \
                patch.object(health.time, "monotonic", side_effect=[51, 51.5]):
            self.monitor.measure(workers)
        self.tick(52)
        self.command.assert_not_called()

    def test_missing_route_after_probe_and_slow_round_are_not_evidence(self):
        for target, duration in [({"peer2"}, 1), ({"peer1"}, 1), ({"peer1", "peer2"}, 5)]:
            self.monitor = health.Monitor(self.cfg)
            self.tick(1)
            with ThreadPoolExecutor(max_workers=2) as workers, \
                    patch.object(health, "probe", side_effect=lambda cfg, host: host == "peer2"), \
                    patch.object(health, "direct", side_effect=[{"peer1", "peer2"}, target]), \
                    patch.object(health.time, "monotonic", side_effect=[2, 2+duration]):
                self.monitor.measure(workers)
            self.command.assert_not_called()

    def test_repeated_failure_and_automatic_readmission(self):
        for t in (1, 2, 3, 4, 5, 6):
            self.tick(t)
        self.assertEqual(self.command.call_count, 1)
        for start, delay in [(7, 10), (18, 12)]:
            self.tick(start)
            self.tick(start+1)
            self.assertIn(f"timeout {delay}s", self.command.call_args[1]["input"])
        self.tick(31, a=True)
        self.tick(32, a=True)
        self.tick(33)
        self.tick(34)
        self.assertIn("timeout 5s", self.command.call_args[1]["input"])
        self.assertEqual(self.command.call_count, 4)

    def test_ambiguous_update_never_assumes_a_success(self):
        self.command.side_effect = subprocess.TimeoutExpired("nft", 2)
        self.tick(1)
        with self.assertRaises(subprocess.TimeoutExpired):
            self.tick(2)
        self.assertEqual(self.monitor.retry_at, {})

    def test_invalid_input(self):
        for field, value in [("cli", "/bin/bash"), ("device", "-X"), ("interval", True),
                             ("packet_size", 0), ("failures", 1), ("max_cooldown", 3),
                             ("rpc_port", 65536), ("unknown", "bad")]:
            with self.subTest(field=field), self.assertRaises(ValueError):
                health.validate(dict(self.cfg, **{field: value}))
        for field, value in [("addresses", ["192.0.2.1;"]), ("ipv4", "127.0.0.1"),
                             ("addresses", ["198.51.100.2"]), ("alternates", ["peer1"])]:
            cfg = fixture()
            cfg["peers"]["peer1"][field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                health.validate(cfg)
        self.command.assert_not_called()


if __name__ == "__main__":
    unittest.main()
