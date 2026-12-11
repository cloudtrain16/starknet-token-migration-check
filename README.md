# Starknet token migration check

When a token changes its storage layout, the same total supply can hide a balance assigned to the wrong account. An owner can also have a nonzero allowance while holding zero tokens. This tool compares the ERC-20 views a wallet or integration would actually read across two block-pinned token snapshots. It works with Python 3.9+ and the standard library.

StarkWare is researching optional migration tooling for deployed contracts with Pedersen-based storage maps. This independent experiment covers one part a token team can test today, the preservation of ERC-20 balances and allowances. The experiment uses an eight-decimal token, a local OpenZeppelin Cairo ERC-20 source and a destination with a different storage layout. It does not evaluate a proposed replacement hash, a Bitcoin bridge or a live asset. [StarkWare roadmap](https://quantum.starkware.co/roadmap) · [Cairo storage maps](https://www.starknet.io/cairo-book/ch101-01-01-storage-mappings.html)

## What the experiment found

All four comparisons observed the **same 300,000,000 base units of supply**, and the sum of the listed balances equalled supply on both sides. The last two rows read the same two contract states.

| Destination and key inventory | Holder keys | Owner–spender pairs | Result |
| --- | ---: | ---: | --- |
| Faithful copy, full fixture inventory | 3 | 3 | All listed views match |
| One base unit reassigned between holders, full inventory | 3 | 3 | Two balances differ by −1 and +1 |
| Active allowance of a zero-balance owner omitted, full inventory | 3 | 3 | One allowance differs |
| Same omitted allowance, inventory filtered to funded owners | 2 | 2 | Every listed view matches despite the omitted allowance |

The dropped allowance was `2^128 + 17` base units. Its Cairo ABI representation is `[0x11, 0x1]`. The example exercises both u128 limbs and compares exact integers. The source also approved and then revoked another allowance. The inventory retains that pair and checks that its value is zero. [Machine-readable results](examples/results.json) · [Raw Cairo rows](examples/cairo-trace.txt)

## Reproduce the results

```sh
python3 rehearse.py
python3 -m unittest -v
```

With Scarb 2.18.0 on PATH, regenerate the evidence from the Cairo VM and check it against the committed files. Scarb fetches the locked OpenZeppelin Cairo packages on the first run.

```sh
python3 rehearse.py --cairo
```

The test deploys an OpenZeppelin Contracts for Cairo 4.0.1 ERC-20 locally, mints supply, and calls its public transfer and approval entry points. It captures six emitted events. It reads through the source ABI and initializes three test destinations. Each uses new map names and stores allowance keys in (spender, owner) order internally. The destination exposes the conventional (owner, spender) arguments on its public view. A faithful copy, a one-unit reassignment and an omitted allowance yield 28 raw contract view results across four deployments. [Cairo fixture](cairo/src/rehearsal.cairo) · [Upstream ERC-20 source](https://github.com/OpenZeppelin/cairo-contracts/blob/87e32f3d1269c80970201e086f3362d4b707368e/packages/token/src/erc20/erc20.cairo)

The contract view results and event words in this rehearsal come from the Cairo VM. The rehearsal's chain ID, block hashes and JSON-RPC envelopes are local fixtures. A separate [mainnet replay](#mainnet-replay) exercises the same collector with a public provider.

## Mainnet replay

At Starknet mainnet block **19,300,000** (`ACCEPTED_ON_L1`), the collector read the ETH token's total supply, the StarkGate ETH bridge's token balance, and the bridge's allowance to the token contract. Two separate requests to PublicNode used the same block hash and returned identical values. The one holder in the manifest accounts for only 10,716,052,457,700,000 of the 17,211,468,138,218,385,479,997 base units of supply. The report therefore returns `review` even though `differences` is empty. This checks same-block repeatability and the coverage warning. The migration scenarios above exercise the before/after differences. [Recorded report](examples/mainnet-19300000/report.json) · [Block](https://voyager.online/block/19300000) · [Token and bridge addresses](https://github.com/starknet-io/starknet-addresses/blob/51b31a7854442e020508f2fc625078f65eb279d8/bridged_tokens/mainnet.json)

Replay the two saved RPC responses offline from the repository root. Exit code `1` is the expected coverage warning.

```sh
sample=examples/mainnet-19300000
python3 tokencheck.py compare "$sample/manifest.json" "$sample/before.jsonl" "$sample/after.jsonl"
```

To repeat both reads against an endpoint serving that historical state, run:

```sh
export STARKNET_RPC_URL=https://starknet-rpc.publicnode.com
sample=examples/mainnet-19300000
python3 tokencheck.py capture "$sample/manifest.json" before > before-mainnet.jsonl
python3 tokencheck.py capture "$sample/manifest.json" after > after-mainnet.jsonl
python3 tokencheck.py compare "$sample/manifest.json" before-mainnet.jsonl after-mainnet.jsonl
```

## Use it for an application cutover

1. Copy the example template. Set the expected chain ID, the source and destination token addresses, explicit block hashes and each contract's view naming style (`snake` or `camel`). Pick two finalized states that represent the same logical cutover. Normal transfers between those points will appear as differences. The same contract address may appear on both sides of an in-place upgrade.
2. Seed `holders` with known addresses and `allowances` with known [owner, spender] pairs from application registries, imports or historical snapshots. Merge the source token's exported events from deployment through the source block. Supply one raw event object per line, with `from_address`, `keys` and `data`. The importer recognizes OpenZeppelin's indexed Transfer and Approval layouts. Keep each approval pair even if the owner currently holds zero or previously revoked the approval.
3. Collect the views from an RPC endpoint with historical state on the named chain. The collector issues only `starknet_chainId` and `starknet_call`. Both sides can use different providers if they serve the expected chain. A server must accept JSON-RPC batches with string IDs. Adjust `--batch-size` to its request limit.
4. Inspect changed keys and each side's difference between supply and the listed balance sum. Values in the report are decimal integer strings in base units.

To try the committed example, using only local files:

```sh
python3 tokencheck.py inventory examples/template.json examples/events.jsonl > manifest.json
python3 tokencheck.py plan manifest.json before --batch-size 64
python3 tokencheck.py compare manifest.json examples/before.jsonl examples/after.jsonl
```

The last command intentionally exits 1 and identifies the omitted allowance. For your own completed manifest, set `STARKNET_RPC_URL` to a provider for the source block and then the destination block as needed:

```sh
python3 tokencheck.py capture manifest.json before > before.jsonl
python3 tokencheck.py capture manifest.json after > after.jsonl
python3 tokencheck.py compare manifest.json before.jsonl after.jsonl
```

Every view request is pinned to its side's block hash. Request IDs bind side, chain, address, block, selector and calldata. The collector validates all required results before emitting a capture. Reply order can vary. A missing, duplicate, foreign or errored reply, a chain mismatch or an invalid u256 produces an input error. [Starknet JSON-RPC 0.10.5 specification](https://github.com/starkware-libs/starknet-specs/blob/v0.10.5/api/starknet_api_openrpc.json)

| Compare exit code | Meaning |
| ---: | --- |
| 0 | All listed keys match and the listed balances sum to supply on both sides |
| 1 | At least one listed value differs or at least one balance sum differs from supply |
| 2 | Invalid manifest or incomplete, malformed or mismatched capture |

## How to interpret coverage

A Cairo Map stores values under derived storage addresses. Its interface does not enumerate every original key. A transfer history can identify holders, while approval events identify owner–spender pairs that transfers never mention. Imported state, custom event layouts, missing history or a different implementation can leave keys out. Supply reconciliation is meaningful for standard nonnegative ERC-20 balance accounting. There is no analogous total that certifies the allowance inventory. An application must document its key sources and their coverage. [Cairo storage mappings](https://www.starknet.io/cairo-book/ch101-01-01-storage-mappings.html)

The tool checks the endpoint's returned values under the caller's chosen anchors. It trusts the endpoint and does not verify a state proof, a complete event export or that writes were frozen. Token metadata, permit nonces, roles, bridge custody, reserves and L1 redemption require their own migration checks. Both contracts in this experiment ran in the local Cairo VM.

With H holder keys and A allowance pairs, each side requires H + A + 1 contract views plus one chain-ID read. In a generated inventory of 10,000 holders and 20,000 pairs, the planner produced 30,002 requests in 469 batches per side at a batch size of 64. This is an offline request count. Provider throughput and fees were not measured.
