import copy
import json
import subprocess
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

import rehearse
import tokencheck as tc


class TokenMigrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        files = rehearse.EXAMPLES
        cls.spec = tc.manifest(json.loads((files / "manifest.json").read_text()))
        cls.events = [json.loads(row) for row in (files / "events.jsonl").read_text().splitlines()]
        cls.before = (files / "before.jsonl").read_text()
        cls.after = (files / "after.jsonl").read_text()
        cls.base = tc.manifest(json.loads((files / "template.json").read_text()))

    def test_locked_cairo_examples(self):
        files = rehearse.artifacts((rehearse.EXAMPLES / "cairo-trace.txt").read_text())
        for name, value in files.items():
            self.assertEqual(value, (rehearse.EXAMPLES / name).read_text())

    def test_transfer_logs_and_approval_logs_contribute_different_keys(self):
        transfers = [e for e in self.events if e["keys"][0] == tc.TRANSFER]
        holders_only = tc.extend_inventory(self.base, transfers)
        self.assertEqual(holders_only["holders"], ["0x11", "0x22"])
        self.assertEqual(holders_only["allowances"], [])
        full = tc.extend_inventory(self.base, reversed(self.events + self.events))
        self.assertEqual(full, self.spec)
        self.assertIn(["0x22", "0x44"], full["allowances"])  # remains listed after revocation

    def test_curated_keys_survive_event_union(self):
        base = {**self.base, "allowances": [["0x55", "0x44"]]}
        self.assertIn(["0x55", "0x44"], tc.extend_inventory(base, self.events)["allowances"])

    def test_wrong_event_emitter_or_layout_is_an_input_error(self):
        for changed in ({"from_address": "0x99"}, {"keys": [tc.APPROVAL]}, {"data": ["0x1"]}):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                tc.extend_inventory(self.base, [{**self.events[0], **changed}])

    def test_duplicates_after_normalization_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "duplicate"):
            tc.manifest({**self.spec, "holders": ["0x11", "0X0011"]})
        with self.assertRaisesRegex(ValueError, "duplicate"):
            tc.parse_json('{"id":"a","id":"b"}')

    def test_explicit_anchor_and_selector_on_every_view(self):
        for side in ("before", "after"):
            anchor = self.spec[side]
            for slot, r in tc.read_plan(self.spec, side).values():
                if slot[0] == "chain_id":
                    continue
                self.assertEqual(r["params"]["block_id"], {"block_hash": anchor["block_hash"]})
                view = r["params"]["request"]
                self.assertEqual(view["contract_address"], anchor["contract"])
                self.assertEqual(view["calldata"], list(slot[1:]))
        with self.assertRaises(ValueError):
            tc.manifest({**self.spec, "before": {**self.spec["before"], "block_hash": "latest"}})

    def test_unordered_capture_preserves_high_limb_and_exact_delta(self):
        unpacked = [r for line in self.after.splitlines() for r in json.loads(line)]
        result = tc.evaluate(self.spec, self.before, json.dumps(list(reversed(unpacked))))
        self.assertTrue(result["balances_reconcile_to_supply"])
        self.assertEqual(result["differences"][0]["before"], str(2**128 + 17))
        self.assertEqual(result["differences"][0]["delta"], str(-(2**128 + 17)))

    def test_missing_duplicate_unexpected_rpc_error_and_overwide_limbs(self):
        rows = [r for line in self.before.splitlines() for r in json.loads(line)]
        plan = tc.read_plan(self.spec, "before")
        view = next(i for i, row in enumerate(rows) if plan[row["id"]][0][0] == "total_supply")
        for mutation in ("drop", "duplicate", "foreign", "error", "wide", "length"):
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                bad = copy.deepcopy(rows)
                if mutation == "drop":
                    del bad[view]
                elif mutation == "duplicate":
                    bad.append(bad[view])
                elif mutation == "foreign":
                    bad[view]["id"] = "unrelated"
                elif mutation == "error":
                    bad[view]["error"] = {"code": 24}
                elif mutation == "wide":
                    bad[view]["result"] = [hex(2**128), "0x0"]
                else:
                    bad[view]["result"] = ["0x1"]
                tc.read_capture(json.dumps(bad), plan, self.spec["chain_id"])

    def test_wrong_chain_side_and_block_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "chain ID"):
            tc.read_capture(self.before, tc.read_plan(self.spec, "before"), "0x2")
        with self.assertRaisesRegex(ValueError, "unrecognized"):
            tc.evaluate(self.spec, self.after, self.before)
        spec = {**self.spec, "before": {**self.spec["before"], "block_hash": "0x1234"}}
        with self.assertRaisesRegex(ValueError, "unrecognized"):
            tc.evaluate(spec, self.before, self.after)

    def test_identical_snapshots_with_a_missing_funded_holder_trigger_review(self):
        traces, _ = rehearse.read_trace((rehearse.EXAMPLES / "cairo-trace.txt").read_text())
        spec = {**self.spec, "holders": ["0x11"], "allowances": [],
                "after": {**self.spec["after"], "contract": traces[1][0]}}
        result = tc.evaluate(spec, rehearse.pack(spec, "before", traces[0]),
                             rehearse.pack(spec, "after", traces[1]))
        self.assertEqual(result["differences"], [])
        self.assertFalse(result["balances_reconcile_to_supply"])
        self.assertEqual(result["status"], "review")
        self.assertEqual(result["before"]["supply_minus_listed"], "100000000")

    def test_cli_batch_sizes_and_exit_codes(self):
        def cli(*args):
            return subprocess.run([sys.executable, "tokencheck.py", *args], cwd=rehearse.ROOT,
                                  capture_output=True, text=True)
        args = ["examples/manifest.json", "before"]
        run = cli("plan", *args, "--batch-size", "3")
        self.assertEqual(run.returncode, 0)
        self.assertEqual([len(json.loads(row)) for row in run.stdout.splitlines()], [3, 3, 2])
        self.assertEqual(cli("plan", *args, "--batch-size", "0").returncode, 2)
        r = cli("compare", "examples/manifest.json", "examples/before.jsonl", "examples/after.jsonl")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(json.loads(r.stdout)["differences"][0]["key"], ["0x33", "0x44"])

    def test_http_capture_against_loopback_with_reordered_batches(self):
        stored = {r["id"]: r for line in self.before.splitlines() for r in json.loads(line)}
        expected = tc.read_plan(self.spec, "before")
        observed = []

        class FixtureEndpoint(BaseHTTPRequestHandler):
            def do_POST(self):
                requests = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                observed.extend(requests)
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                replies = [stored[r["id"]] for r in reversed(requests)]
                self.wfile.write(json.dumps(replies, indent=2).encode("utf-8"))

            def log_message(self, *args):
                pass

        with HTTPServer(("127.0.0.1", 0), FixtureEndpoint) as server:
            worker = threading.Thread(target=server.serve_forever)
            worker.start()
            try:
                url = f"http://127.0.0.1:{server.server_port}"
                raw = tc.collect(self.spec, "before", url, 3, 5)
            finally:
                server.shutdown()
                worker.join()
        self.assertEqual(observed, [r for _, r in expected.values()])
        self.assertEqual(tc.read_capture(raw, expected, self.spec["chain_id"]),
                         tc.read_capture(self.before, expected, self.spec["chain_id"]))


if __name__ == "__main__":
    unittest.main()
