"""Compare block-pinned Starknet ERC-20 views for an application-supplied key inventory."""
import argparse
import hashlib
import json
import os
import re
import sys
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

FIELD = 2**251 + 17 * 2**192 + 1
ADDRESS_LIMIT = 2**251
LIMB = 2**128
TRANSFER = "0x99cd8bde557814842a3121e8ddfd433a539b8c9f14bf31ebf108d12e6196e9"
APPROVAL = "0x134692b230b9e1ffa39098904722134159652b09c5bc41d88d6698779d228ff"
SELECTORS = {
    "total_supply": "0x1557182e4359a1f0c6301278e8f5b35a776ab58d39892581e357578fb287836",
    "totalSupply": "0x80aa9fdbfaf9615e4afc7f5f722e265daca5ccc655360fa5ccacf9c267936d",
    "balance_of": "0x35a73cd311a05d46deda634c5ee045db92f811b4e74bca4437fcb5302b7af33",
    "balanceOf": "0x2e4263afad30923c891518314c3c95dbe830a16874e8abc5777a9a20b54c76e",
    "allowance": "0x1e888a1026b19c8c0b57c72d63ed1737106aa10034105b980ba117bd0c29fe1",
}


def unique_object(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"duplicate JSON field: {key}")
        out[key] = value
    return out


def parse_json(raw):
    return json.loads(raw, object_pairs_hook=unique_object)


def felt(value, limit, label):
    if not isinstance(value, str) or not re.fullmatch(r"0[xX][0-9a-fA-F]{1,64}", value):
        raise ValueError(f"{label} must be a 0x-prefixed hex string of up to 64 digits")
    number = int(value, 16)
    if number >= limit:
        raise ValueError(f"{label} outside its range")
    return hex(number)


def fields(obj, names, label):
    if not isinstance(obj, dict) or set(obj) != set(names):
        raise ValueError(f"{label} requires exactly {', '.join(names)}")


def normalized_keys(items, width):
    if not isinstance(items, list):
        raise ValueError("holders and allowances must be arrays")
    out = set()
    for item in items:
        parts = [item] if width == 1 else item
        if not isinstance(parts, list) or len(parts) != width:
            raise ValueError("each allowance key must be [owner, spender]")
        key = tuple(felt(part, ADDRESS_LIMIT, "inventory address") for part in parts)
        if key in out:
            raise ValueError(f"duplicate normalized inventory key: {key}")
        out.add(key)
    return sorted(out, key=lambda key: tuple(int(part, 16) for part in key))


def manifest(obj):
    fields(obj, ("version", "chain_id", "before", "after", "holders", "allowances"), "manifest")
    if type(obj["version"]) is not int or obj["version"] != 1:
        raise ValueError("unsupported manifest version")
    normalized = {"version": 1, "chain_id": felt(obj["chain_id"], FIELD, "chain_id")}
    for side in ("before", "after"):
        anchor = obj[side]
        fields(anchor, ("block_hash", "contract", "abi"), side)
        if anchor["abi"] not in ("snake", "camel"):
            raise ValueError(f"{side}.abi must be snake or camel")
        normalized[side] = {
            "block_hash": felt(anchor["block_hash"], FIELD, "block hash"),
            "contract": felt(anchor["contract"], ADDRESS_LIMIT, "contract"),
            "abi": anchor["abi"],
        }
    normalized["holders"] = [key[0] for key in normalized_keys(obj["holders"], 1)]
    normalized["allowances"] = [list(key) for key in normalized_keys(obj["allowances"], 2)]
    return normalized


def digest(obj):
    raw = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(raw.encode("ascii")).hexdigest()


def extend_inventory(spec, events):
    """Union a curated registry with keys observed in a single token's OZ-style log export."""
    holders = set(spec["holders"])
    pairs = {tuple(pair) for pair in spec["allowances"]}
    for row, event in enumerate(events, 1):
        if not isinstance(event, dict):
            raise ValueError(f"event {row} must be an object")
        address = felt(event.get("from_address"), ADDRESS_LIMIT, "event emitter")
        if address != spec["before"]["contract"]:
            raise ValueError(f"event {row} is from a different source contract")
        keys = event.get("keys")
        if not isinstance(keys, list):
            raise ValueError(f"event {row} requires a keys array")
        if not keys:
            continue
        selector = felt(keys[0], FIELD, "event selector")
        if selector not in (TRANSFER, APPROVAL):
            continue
        data = event.get("data")
        if len(keys) != 3 or not isinstance(data, list) or len(data) != 2:
            raise ValueError(f"event {row} differs from the supported ERC-20 event layout")
        for word in data:
            felt(word, LIMB, "event u128 limb")
        a, b = (felt(k, ADDRESS_LIMIT, "event address") for k in keys[1:])
        if selector == TRANSFER:
            holders.update(x for x in (a, b) if x != "0x0")
        else:
            holders.add(a)
            pairs.add((a, b))
    return manifest({**spec, "holders": list(holders), "allowances": [list(p) for p in pairs]})


def read_plan(spec, side):
    anchor = spec[side]
    slots = [("chain_id",), ("total_supply",)]
    slots.extend(("balance_of", account) for account in spec["holders"])
    slots.extend(("allowance", owner, spender) for owner, spender in spec["allowances"])
    plan = {}
    camel = {"balance_of": "balanceOf", "total_supply": "totalSupply"}
    for slot in slots:
        kind, *args = slot
        method = "starknet_chainId" if kind == "chain_id" else "starknet_call"
        params = []
        if kind != "chain_id":
            name = camel.get(kind, kind) if anchor["abi"] == "camel" else kind
            params = {
                "request": {"contract_address": anchor["contract"],
                            "entry_point_selector": SELECTORS[name], "calldata": args},
                "block_id": {"block_hash": anchor["block_hash"]},
            }
        request_id = digest(["token-map-check/v1", side, spec["chain_id"], anchor, method, params])
        request = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
        plan[request_id] = (slot, request)
    return plan


def read_capture(path, plan, chain_id):
    values = {}
    for n, line in enumerate(path.splitlines(), 1):
        if not line.strip():
            continue
        batch = parse_json(line)
        if not isinstance(batch, list) or not batch:
            raise ValueError(f"line {n} must be a nonempty JSON-RPC batch array")
        for reply in batch:
            if not isinstance(reply, dict) or reply.get("jsonrpc") != "2.0":
                raise ValueError(f"line {n}: malformed JSON-RPC response")
            rid = reply.get("id")
            if not isinstance(rid, str) or rid not in plan:
                raise ValueError(f"line {n}: unrecognized response ID")
            slot = plan[rid][0]
            if slot in values or "error" in reply or "result" not in reply:
                raise ValueError(f"line {n}: duplicate, errored or missing result for {slot}")
            data = reply["result"]
            if slot == ("chain_id",):
                if felt(data, FIELD, "chain ID result") != chain_id:
                    raise ValueError("unexpected provider chain ID")
                values[slot] = chain_id
            else:
                if not isinstance(data, list) or len(data) != 2:
                    raise ValueError(f"expected [low, high] u256 for {slot}")
                low, high = (int(felt(word, LIMB, "u128 limb"), 16) for word in data)
                values[slot] = low + high * LIMB
    if len(values) != len(plan):
        raise ValueError(f"incomplete capture: got {len(values)} of {len(plan)} responses")
    return values


def compare(spec, before, after):
    changes = []
    for slot, old in before.items():
        new = after[slot]
        if old != new:
            changes.append({"view": slot[0], "key": list(slot[1:]), "before": str(old),
                            "after": str(new), "delta": str(new - old)})
    changes.sort(key=lambda row: (row["view"], [int(x, 16) for x in row["key"]]))
    summary = {}
    totals_match = True
    for side, capture in (("before", before), ("after", after)):
        total = capture[("total_supply",)]
        listed = sum(capture[("balance_of", account)] for account in spec["holders"])
        summary[side] = {"anchor": spec[side], "total_supply": str(total),
                         "listed_balance_sum": str(listed), "supply_minus_listed": str(total - listed)}
        totals_match = totals_match and total == listed
    return {
        "status": "match_for_listed_keys" if not changes and totals_match else "review",
        "manifest_sha256": digest(spec), "chain_id": spec["chain_id"],
        "holder_keys": len(spec["holders"]), "allowance_keys": len(spec["allowances"]),
        "allowance_coverage": "supplied_pairs_only", "balances_reconcile_to_supply": totals_match,
        **summary, "differences": changes,
    }


def evaluate(spec, before, after):
    values = [read_capture(raw, read_plan(spec, side), spec["chain_id"])
              for side, raw in (("before", before), ("after", after))]
    return compare(spec, *values)


def batches(plan, size):
    if size < 1:
        raise ValueError("batch size must be positive")
    requests = [r for _, r in plan.values()]
    for i in range(0, len(requests), size):
        yield requests[i:i + size]


def collect(spec, side, endpoint, size, timeout):
    if not endpoint or urlsplit(endpoint).scheme not in ("http", "https"):
        raise ValueError("set STARKNET_RPC_URL to the Starknet JSON-RPC endpoint")
    if timeout <= 0:
        raise ValueError("timeout must be positive")
    plan = read_plan(spec, side)
    lines = []
    for batch in batches(plan, size):
        request = Request(endpoint, data=json.dumps(batch).encode("utf-8"),
                          headers={"Content-Type": "application/json", "Accept": "application/json"})
        try:
            with urlopen(request, timeout=timeout) as response:
                body = parse_json(response.read().decode("utf-8"))
        except HTTPError as exc:
            raise ValueError(f"RPC endpoint returned HTTP {exc.code}") from exc
        except URLError as exc:
            raise ValueError("RPC endpoint connection failed") from exc
        lines.append(json.dumps(body, separators=(",", ":")))
    output = "\n".join(lines) + "\n"
    read_capture(output, plan, spec["chain_id"])
    return output


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    sub = cli.add_subparsers(dest="command", required=True)
    inv = sub.add_parser("inventory", help="merge event keys with an existing manifest")
    inv.add_argument("manifest", type=Path)
    inv.add_argument("events", type=Path, help="one raw source event per line")
    plan = sub.add_parser("plan", help="emit one JSON-RPC request batch per line")
    plan.add_argument("manifest", type=Path)
    plan.add_argument("side", choices=["before", "after"])
    plan.add_argument("--batch-size", type=int, default=64)
    capture = sub.add_parser("capture", help="read the listed keys from STARKNET_RPC_URL")
    capture.add_argument("manifest", type=Path)
    capture.add_argument("side", choices=["before", "after"])
    capture.add_argument("--batch-size", type=int, default=64)
    capture.add_argument("--timeout", type=int, default=30, help="seconds per HTTP request")
    check = sub.add_parser("compare", help="read one JSON-RPC response batch per line")
    check.add_argument("manifest", type=Path)
    check.add_argument("before", type=Path)
    check.add_argument("after", type=Path)
    args = cli.parse_args(argv)
    try:
        spec = manifest(parse_json(args.manifest.read_text(encoding="utf-8")))
        if args.command == "inventory":
            with args.events.open(encoding="utf-8") as handle:
                updated = extend_inventory(spec, (parse_json(line) for line in handle if line.strip()))
            print(json.dumps(updated, indent=2))
            return 0
        if args.command == "plan":
            for batch in batches(read_plan(spec, args.side), args.batch_size):
                print(json.dumps(batch, separators=(",", ":")))
            return 0
        if args.command == "capture":
            sys.stdout.write(collect(spec, args.side, os.environ.get("STARKNET_RPC_URL"),
                                     args.batch_size, args.timeout))
            return 0
        result = evaluate(spec, args.before.read_text(encoding="utf-8"),
                          args.after.read_text(encoding="utf-8"))
        print(json.dumps(result, indent=2))
        return 0 if result["status"] == "match_for_listed_keys" else 1
    except (ValueError, OSError) as exc:
        print(f"tokencheck: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
