#!/usr/bin/env python3
"""Check inventory policy before touching any hosts."""
from pathlib import Path
import runpy
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins/filter"))
from mesh import mesh_plan


class Policy(unittest.TestCase):
    def setUp(self):
        self.members = {name: dict(group="peers", address=f"192.0.2.{i}", ipv4=f"198.51.100.{i}")
                        for i, name in enumerate("abcd", 1)}
        self.net = dict(name="example", device="etlab", overlay="198.51.100.0/24", require_redundancy=True,
                        reserved_cidrs=["192.0.2.0/24"], groups=["peers"], members=self.members,
                        rules=[{"from": "peers", "to": "peers", "profile": "stream"}],
                        profiles={"stream": dict(transport="wss", port=18443),
                                  "plain": dict(transport="tcp", port=18444),
                                  "fast": dict(transport="quic", port=18445)},
                        profile_sets=dict(pair=["fast", "stream"], outgoing=["plain"], incoming=["fast"]))

    def test_precedence_and_matching_firewall(self):
        self.members["d"]["dial_profile_set"] = "outgoing"
        self.members["a"]["listen_profile_set"] = "incoming"
        self.net["overrides"] = [dict(dialer="d", listener="a", profile_set="pair")]
        plan = mesh_plan(self.net)
        self.assertEqual([p["uri"] for p in plan["d"]["peers"]],
                         ["quic://192.0.2.1:18445", "wss://192.0.2.1:18443",
                          "tcp://192.0.2.2:18444", "tcp://192.0.2.3:18444"])
        self.assertEqual([g["src"] for g in plan["a"]["firewall"] if g["proto"] == "tcp"], ["192.0.2.4"])
        del self.net["overrides"]
        self.assertEqual(mesh_plan(self.net)["d"]["peers"][0]["uri"], "quic://192.0.2.1:18445")

    def test_outbound_only_and_dynamic_member(self):
        self.members["a"]["dial_only"] = self.members["b"]["dial_only"] = True
        self.members["e"] = dict(group="peers", address="192.0.2.5", ipv4="198.51.100.5")
        plan = mesh_plan(self.net)
        for name in "ab":
            self.assertEqual(plan[name]["listeners"], [])
            self.assertEqual({p["name"] for p in plan[name]["peers"]}, set("cde"))
        self.net["overrides"] = [dict(dialer="d", listener="a", profile="fast")]
        with self.assertRaises(ValueError):
            mesh_plan(self.net)

    def test_redundancy(self):
        self.net["suspended_pairs"] = [["a", "b"], ["a", "c"]]
        with self.assertRaisesRegex(ValueError, "single peer"):
            mesh_plan(self.net)
        self.net["require_redundancy"] = False
        mesh_plan(self.net)
        self.net["suspended_pairs"].append(["a", "d"])
        with self.assertRaisesRegex(ValueError, "Disconnected"):
            mesh_plan(self.net)

    def test_invalid_member_policy(self):
        for invalid in (dict(dial_only=True, listen_profile_set="incoming"), dict(dial_profile_set="missing"),
                        dict(unknown=True), dict(dial_only="no")):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                mesh_plan(dict(self.net, members=dict(self.members, a=dict(self.members["a"], **invalid))))


class Preflight(unittest.TestCase):
    def test_conflicts(self):
        check = runpy.run_path(str(Path(__file__).resolve().parents[1] / "roles/mesh/files/mesh-preflight.py"))["check"]
        policy = dict(device="etlab", overlay="198.51.100.0/24", local="198.51.100.1",
                      health=dict(rpc_port=15888), wires=[dict(incoming=True, dst="192.0.2.1", proto="tcp", port=18443)])
        outer = dict(ifname="eth0", addr_info=[dict(family="inet", local="192.0.2.1")])
        inner = dict(ifname="etlab", addr_info=[dict(family="inet", local="198.51.100.1")])
        routes = [dict(dst="default"), dict(dst="192.0.2.0/24", dev="eth0")]
        socket = 'tcp LISTEN 0 50 127.0.0.1:15888 0.0.0.0:* users:(("peer",pid=88,fd=3))'
        check(policy, 0, [outer], routes, "")
        check(policy, 88, [outer, inner], routes + [dict(dst="198.51.100.0/24", dev="etlab")], socket)
        for addresses, table, sockets in (([], routes, ""), ([outer, inner], routes, ""),
                                           ([outer], routes + [dict(dst="198.51.100.3", dev="lo")], ""),
                                           ([outer], routes, socket), ([outer], routes, socket.replace("15888", "18443"))):
            with self.assertRaises(ValueError):
                check(policy, 0, addresses, table, sockets)


if __name__ == "__main__":
    unittest.main()
