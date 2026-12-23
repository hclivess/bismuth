# Optipoolware — Bismuth mining pool

A reference share-mining pool for [Bismuth](https://github.com/hclivess/Bismuth), vendored into the node
repo so it stays in lockstep with consensus. It is **hf2-ready** (the Heavy3 PoW modernises sha224 →
blake2b at the fork, mirroring the node) and modernized (pure-stdlib web dashboard, no Flask/Tornado).

Three parts:

| Component | What it does | Default port |
|---|---|---|
| `optipoolware.py` | the **pool server** — hands miners work, validates shares, builds + broadcasts blocks, pays miners (hourly, in proportion to their shares) | 8525 |
| `optihash/optihash.py` | the **CPU miner** miners run against the pool | — |
| `poolclient.py` | the miner side of the protocol, shared by the CPU miner and the [GPU miners](../gpuminer/README.md); also solo mining over a node's REST API | — |
| `blocktemplate.py` | builds the blocks the pool (or a solo GPU miner) mines on | — |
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
(bare PoW nonce in the signature slot, the optional `hf2` signal or `""` in the public_key slot) — mirroring the
node's `miner.py` / `mining_heavy3`. While the node reports its fork state as still being computed, the pool hands
out no new job rather than guess.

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
| `nonce_time` | seconds to mine before fetching fresh work, 60 at most (a new block ends the round at once) |
| `miner_name` | base worker name (the thread number is appended) |
| `hashcount` | nonce-array sizing per cycle (typical `20000`) |
| `tor` | `1` = reach the pool through the local Tor SOCKS proxy, 127.0.0.1:9050 (needs PySocks; a local pool is always reached directly) |

## How it works

The pool↔miner protocol is **HTTP/JSON** (stdlib `http.server` in the pool, `poolclient.py` in the miners):

1. The pool builds a **job**: a block template with its own timestamp (always newer than the parent's). Post-fork
   it also holds the mempool transactions that fit the block limits (`block_limits.select`) and the coinbase.
2. `GET /work` → `{blockhash, diff, pool_address, netdiff, cb_prefix, new_pow, prev_hash, height}`. `blockhash` is
   what goes into Heavy3. Pre-fork it is the previous block hash (56 hex characters); post-fork it is the job's
   **work hash** (64 characters), which commits to every byte of the template except the nonce (doc/21).
3. The miner hashes `pool_address + nonce + blockhash` (sha224 pre-fork, blake2b-28 post-fork) until a nonce meets
   the share difficulty, then sends the nonce and the `blockhash` to `POST /share`. Pre-fork the nonce starts with
   `cb_prefix`; post-fork `cb_prefix` is `""`. The miner's timestamp is ignored.
4. The pool finds the job by its `blockhash` and re-checks the nonce with the node's `mining_heavy3`. A nonce is
   credited once per job. If it meets the **network** difficulty (which falls when a block takes more than 3 minutes, as in the node), the pool puts it into exactly that template and
   submits the block with **`POST /api/block`**. If the node refuses it, the next job on that tip has no mempool
   transactions, so one bad transaction cannot stop the pool.
5. Shares are recorded in the pool's LMDB store (`poolstore/`, `pool_store.py`); once an hour the pool shares
   out **all** its block rewards since the last run in proportion to the shares, minus fees. Only final rewards count:
   30 blocks deep before the fork, `coinbase_maturity` deep after it. Newer rewards wait for a later run, together with
   the shares made for those blocks.
6. A payout run first writes to the store, in one transaction, what each address is owed. Then it signs one
   transaction per address, stores it, and sends it. Every 10 minutes the pool looks for its open payouts on the chain
   and sends the missing ones again, always the very same transaction, until they are 30 blocks deep. A new one is signed
   only once the old one is too old for any block. So a crash, a timeout or a refusal neither pays twice nor loses a
   payout. An amount that does not cover the transaction fee stays owed and adds up. Keep `poolstore/` when you move
   the pool: it holds these amounts.

A job is rebuilt every 10 s, and at once when the tip moves. Older jobs on the same tip stay valid, for shares and
for blocks (at most 64 are kept); a job on an old tip is stale.

Everything the pool sends to the node is REST (status/difficulty/mempool/transaction/fork/block); it never
opens a socket to the node and never reads the ledger directly.

## Files

- **Run from the repo root:** `pool/optipoolware.py`, `pool/optiexplorer.py`, `pool/pool.toml` (+ the
  pool's `privkey.der`/`pubkey.der`).
- **Miner:** `pool/optihash/optihash.py` + `miner.toml`. It needs `pool/poolclient.py` and the node's
  `mining_heavy3`, both found from the repo root; packaged standalone, ship both plus the Heavy3 binary alongside.

Standalone executables for Windows / Linux / macOS are produced by the repo's release CI and attached to
each GitHub release.
