"""Replay the captured Cairo views or regenerate them with Scarb 2.18.0."""
import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

import tokencheck as tc

ROOT = Path(__file__).resolve().parent
EXAMPLES = ROOT / "examples"
CHAIN = hex(int.from_bytes(b"LOCAL_FIXTURE", "big"))


def trace_rows(text):
    rows = [line.strip() for line in text.splitlines() if line.startswith(("MAPROW|", "MAPEVENT|"))]
    if not rows:
        raise ValueError("the Cairo runner returned no tagged rows")
    return "\n".join(rows) + "\n"


def read_trace(raw):
    series = {}
    events = []
    for line in raw.splitlines():
        tag, *parts = line.split("|")
        if tag == "MAPEVENT":
            emitter, selector, a, b, low, high = (hex(int(x, 16)) for x in parts)
            events.append({"from_address": emitter, "keys": [selector, a, b], "data": [low, high]})
            continue
        if tag != "MAPROW":
            raise ValueError(f"unknown capture row: {tag}")
        index = int(parts[0])
        address, selector, a, b, low, high = (hex(int(x, 16)) for x in parts[1:])
        contract, reads = series.setdefault(index, (address, {}))
        if address != contract or (selector, a, b) in reads:
            raise ValueError("mixed contract or duplicate view in a Cairo capture")
        reads[selector, a, b] = [low, high]
    assert set(series) == {0, 1, 2, 3} and all(len(reads) == 7 for _, reads in series.values())
    assert len(events) == 6
    return series, events


def pack(spec, side, reads):
    # Simulate the RPC transport only. View results come directly from Cairo's call syscall.
    replies = []
    for _, request in tc.read_plan(spec, side).values():
        if request["method"] == "starknet_chainId":
            result = CHAIN
        else:
            call = request["params"]["request"]
            address, rows = reads
            assert address == call["contract_address"]
            calldata = call["calldata"] + ["0x0", "0x0"]
            result = rows[call["entry_point_selector"], calldata[0], calldata[1]]
        replies.append({"jsonrpc": "2.0", "id": request["id"], "result": result})
    replies.reverse()
    return "".join(json.dumps(replies[i:i + 3], separators=(",", ":")) + "\n"
                   for i in range(0, len(replies), 3))


def pretty(obj):
    return json.dumps(obj, indent=2) + "\n"


def artifacts(raw):
    series, events = read_trace(raw)
    outputs = {"cairo-trace.txt": raw,
               "events.jsonl": "".join(json.dumps(e, separators=(",", ":")) + "\n" for e in events)}
    summary = {}
    scenarios = [("faithful", 1), ("one_unit_reassigned", 2),
                 ("allowance_omitted", 3), ("funded_owners_only", 3)]
    for name, target in scenarios:
        base = tc.manifest({
            "version": 1, "chain_id": CHAIN,
            "before": {"block_hash": "0xb001", "contract": series[0][0], "abi": "snake"},
            "after": {"block_hash": "0xb002", "contract": series[target][0], "abi": "camel"},
            "holders": [], "allowances": [],
        })
        spec = tc.extend_inventory(base, events)
        if name == "funded_owners_only":
            old_values = tc.read_capture(pack(spec, "before", series[0]),
                                         tc.read_plan(spec, "before"), CHAIN)
            funded = [key for key in spec["holders"] if old_values["balance_of", key] > 0]
            spec = tc.manifest({**spec, "holders": funded,
                                "allowances": [p for p in spec["allowances"] if p[0] in funded]})
        before = pack(spec, "before", series[0])
        after = pack(spec, "after", series[target])
        report = tc.evaluate(spec, before, after)
        summary[name] = {k: report[k] for k in ("status", "holder_keys", "allowance_keys",
                                                "balances_reconcile_to_supply", "differences")}
        summary[name]["supply_before"] = report["before"]["total_supply"]
        summary[name]["supply_after"] = report["after"]["total_supply"]
        if name == "allowance_omitted":
            outputs.update({"template.json": pretty(base), "manifest.json": pretty(spec),
                            "before.jsonl": before, "after.jsonl": after})
    # Independent expectations keep the fixture from passing if a selector, seed or comparison drifts.
    assert summary["faithful"]["status"] == "match_for_listed_keys"
    assert [r["delta"] for r in summary["one_unit_reassigned"]["differences"]] == ["-1", "1"]
    omitted = summary["allowance_omitted"]["differences"]
    assert omitted == [{"view": "allowance", "key": ["0x33", "0x44"],
                        "before": str(2**128 + 17), "after": "0", "delta": str(-(2**128 + 17))}]
    assert summary["funded_owners_only"]["status"] == "match_for_listed_keys"
    assert summary["funded_owners_only"]["allowance_keys"] == 2
    assert all(r["supply_before"] == r["supply_after"] == "300000000"
               and r["balances_reconcile_to_supply"] for r in summary.values())
    outputs["results.json"] = pretty(summary)
    return outputs


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cairo", action="store_true", help="regenerate with the installed Scarb")
    parser.add_argument("--record", action="store_true", help="refresh example files after a Cairo run")
    args = parser.parse_args()
    if args.record and not args.cairo:
        parser.error("--record requires --cairo")
    if args.cairo:
        run = subprocess.run(["scarb", "cairo-test"], cwd=ROOT / "cairo", stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True, env={**os.environ, "NO_COLOR": "1"})
        if run.returncode:
            sys.stderr.write(run.stdout)
            return run.returncode
        raw = trace_rows(run.stdout)
    else:
        raw = (EXAMPLES / "cairo-trace.txt").read_text(encoding="utf-8")
    files = artifacts(raw)
    if args.record:
        EXAMPLES.mkdir(exist_ok=True)
        for name, content in files.items():
            (EXAMPLES / name).write_text(content, encoding="utf-8")
    else:
        for name, expected in files.items():
            if (EXAMPLES / name).read_text(encoding="utf-8") != expected:
                raise ValueError(f"committed example differs: {name}")
    for name, result in json.loads(files["results.json"]).items():
        print(f"{name}: {result['status']}, {len(result['differences'])} changed views")
    return 0


if __name__ == "__main__":
    sys.exit(main())
