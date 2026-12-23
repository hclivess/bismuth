# Optipoolware — Bismuth mining pool

A reference share-mining pool for [Bismuth](https://github.com/hclivess/Bismuth), vendored into the node
repo so it stays in lockstep with consensus. It is **hf2-ready** (the Heavy3 PoW modernises sha224 →
blake2b at the fork, mirroring the node) and modernized (pure-stdlib web dashboard, no Flask/Tornado).

Three parts:

| Component | What it does | Default port |
|---|---|---|
| `optipoolware.py` | the **pool server** — hands miners work, validates shares, builds + broadcasts blocks, pays miners (PPLNS, hourly) | 8525 |
| `optihash/optihash.py` | the **CPU miner** miners run against the pool | — |
| `optiexplorer.py` | the **web dashboard** — live pool/network stats | 9080 |

> Deep design, the hf2 PoW flow, the preserved wire invariants, and exactly what is verified vs. needs
> live validation across the fork: **[`doc/39-pool-mining.md`](../doc/39-pool-mining.md)**.

## Quick start

A running Bismuth `node.py` is required (the pool relays blocks/txs to it and reads its REST API). Run
the pool components **from the repo root** so they resolve the node's modules (`connections`,
`mining_heavy3`, `options`, `essentials`, `fork`):

```bash
pip install -r pool/requirements.txt          # = the node runtime deps (requirements-node.txt); no flask/tornado
python3 pool/optipoolware.py                   # pool server on :8525  (Ctrl-C stops it cleanly)
python3 pool/optiexplorer.py                   # dashboard on http://0.0.0.0:9080
```

The pool needs its payout keypair (`privkey.der` / `pubkey.der`) and `pool.toml` in its working dir.

Miners run `optihash` (no node needed — just a Bismuth address):

```bash
cd pool/optihash && python3 optihash.py        # reads miner.toml
```

## hf2 readiness

The PoW swap (sha224 → blake2b) is bundled into the single hf2 fork. The pool reads the node's REST
`/api/fork` each block and, post-activation, validates shares with blake2b and builds the doc/41 coinbase
(bare PoW nonce in the signature slot, the optional `hf2` signal or `""` in the public_key slot; the work
package then carries `cb_prefix=""` so miners grind a bare nonce) — mirroring the node's `miner.py` /
`mining_heavy3`.

- **Signalling** is driven by the node's own `fork_signal` config flag (set it on the pool's node to vote
  the fork in).
- Until activation the pool behaves **exactly as pre-hf2** (no change today).
- ⚠️ The blake2b switch mirrors the node's tested code, but the **end-to-end fork transition** (incl. the
  post-activation coinbase layout and the exact boundary) **needs live validation on a real pool + miners
  before the fork** — see `doc/39`.

## Configuration

### `pool.toml` (pool server + dashboard)

| Key | Meaning |
|---|---|
| `mine_diff` | pool share difficulty (static) |
| `min_payout` | minimum balance (BIS) before the hourly autopayout pays an address |
| `pool_fee` | pool fee, percent (e.g. `1` = 1%) |
| `alt_fee` | fee to an alternate address (dev/charity/…), percent |
| `alt_add` | the alternate address; also the fallback share address so a miner sending a bad address isn't wasted |
| `worker_time` | how often (seconds) the pool refreshes blockhash/diff/fork state from the node |
| `m_timeout` | minutes without a share before a worker's hashrate is treated as 0 |

`fork_signal` comes from the **node's** config (`config.toml`), shared via the node's `options`.

### `optihash/miner.toml` (miner)

| Key | Meaning |
|---|---|
| `mining_ip` / `port` | the pool's address / port |
| `mining_threads` | number of mining processes |
| `miner_address` | the miner's Bismuth address (rewards go here) |
| `nonce_time` | seconds to mine before fetching fresh work |
| `miner_name` | base worker name (the thread number is appended) |
| `hashcount` | nonce-array sizing per cycle (typical `20000`) |
| `tor` | reserved (the HTTP miner uses plain `urllib`; to hide a miner, run it behind a `torsocks`/proxy wrapper) |

## How it works

The pool↔miner protocol is **HTTP/JSON** (the pool runs a stdlib `http.server`; the miner uses `urllib`):

1. `GET /work` → `{blockhash, diff, pool_address, netdiff, cb_prefix, new_pow}`.
2. The miner Heavy3-hashes `pool_address + openfield + blockhash` (sha224 pre-fork / blake2b post-fork,
   `openfield = cb_prefix + nonce`; post-fork `cb_prefix` is `""`, i.e. a bare nonce) until a nonce meets
   the share difficulty, then `POST /share` (the found nonce + the work `blockhash` as JSON).
3. The pool rejects a share whose `blockhash` is not the current work hash (stale/foreign), then validates
   it against the node's `mining_heavy3` (same algo the node consensus uses); if it meets the **network**
   difficulty it pulls the mempool from the node, builds the coinbase (RSA-signed pre-fork, PoW-authorized
   post-fork),
   and submits the block to the node via **`POST /api/block`** (socket broadcast only as a fallback).
4. Shares are recorded in the pool's LMDB store (`poolstore/`, `pool/pool_store.py`); the autopayout thread pays out hourly per PPLNS, minus fees.

Everything the pool sends to the node is REST (status/difficulty/mempool/transaction/fork/block); it never
opens a socket to the node and never reads the ledger directly.

## Files

- **Run from the repo root:** `pool/optipoolware.py`, `pool/optiexplorer.py`, `pool/pool.toml` (+ the
  pool's `privkey.der`/`pubkey.der`).
- **Miner:** `pool/optihash/optihash.py` + `miner.toml`. It talks to the pool over HTTP and only needs the
  node's `mining_heavy3` (the Heavy3 PoW), resolved from the repo root via a sys.path bootstrap; packaged
  standalone, ship `mining_heavy3` + the Heavy3 binary alongside it.

Standalone executables for Windows / Linux / macOS are produced by the repo's release CI and attached to
each GitHub release.
