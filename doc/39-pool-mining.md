# doc/39 — Mining pool (Optipoolware), vendored + hf2-ready + modernized

Status: **landed** (`pool/`). The Optipoolware share pool (`bismuthfoundation/Optipoolware`) is vendored
into this repo so it lives in lockstep with the node, made fork-aware, cleaned up, and its web stack
modernized. **Consensus-critical PoW changes mirror the node's already-tested code; the full
fork-transition still needs live validation on a real pool + miners (see §5).**

## 1. Layout (`pool/`)

| File | Role |
|---|---|
| `optipoolware.py` | the pool **server** — a stdlib `http.server` (port 8525): `GET /work` + `POST /share` to miners; builds blocks; submits to the node over REST; hourly payouts in proportion to the shares. |
| `blocktemplate.py` | builds the block of a job; shared with the solo GPU miners. |
| `poolclient.py` | the miner side: work, share checks, submission; shared by all external miners. |
| `optihash/optihash.py` | the bundled **CPU miner** miners run (gets work, hashes, submits shares). |
| `optiexplorer.py` | the **web dashboard** (port 9080) — now pure stdlib `http.server`. |
| `templates/index.html` | the dashboard UI (self-contained dark page, no CDN/Jinja). |
| `pool.toml` / `optihash/miner.toml` | pool / miner config (stdlib `tomllib`, typed; replaced the old `.txt`). |

It imports the node's modules from the repo root (`connections`, `mining_heavy3`, `options`, `essentials`,
`fork`) — so it uses the node's **already-hf2-ready** `mining_heavy3` directly.

## 2. hf2 readiness (Stage 1 — node-mirrored)

The PoW modernization (sha224 → blake2b) and the readiness signal are **bundled into the single hf2
fork** (doc/18-D). The pool + miner now mirror the node's `miner.py` / `mining_heavy3.py`:

- **Dual-algo Heavy3.** The miner's hot pre-filter and the authoritative `mining_heavy3.diffme_heavy3`
  both switch the inner hash to `blake2b(digest_size=28)` when `new_pow` is set (else sha224). `new_pow`
  is passed end to end; the 1 GB anneal + substring difficulty are unchanged.
- **`new_pow` source.** The pool's `_refresh_fork_state()` reads the node REST `/api/fork` each block and
  sets `new_pow = (tip+1) >= fork_height`, exactly like `miner._new_pow`.
- **Coinbase mining header (→ see [doc/41](41-hf2-coinbase-free-fields.md)).** doc/41 SUPERSEDES the old
  "fold the nonce + `cb_prefix` into the coinbase openfield" scheme. Post-fork the miner grinds a **BARE
  nonce** over `address + nonce + blockhash`, where `blockhash` is the job's work hash (see below); the **pool** places its
  `cb_prefix` commitment — `fork.FORK2_SIGNAL` (`"hf2"`) when signalling — into the coinbase **public_key
  slot**, and the bare nonce into the coinbase **signature slot**. `operation`/`openfield` are left
  free-form (optional, uncapped). So the node reads the nonce from the signature slot and the signal from
  the public_key slot, never the openfield. The pool **server** (`optipoolware.py`) is updated for
  this and validated by `tests/test_pool_integration.py`.
- **Template jobs.** Post-fork the PoW runs over `H = bismuth_serialize.mining_hash_v2(txs, prev_hash)` (doc/21), so
  the pool builds the whole block first: its own timestamp, the mempool rows `block_limits.select` lets in, the
  coinbase. `/work` hands out `H` as `blockhash`. The pool keeps `H → template` for the current tip (at most 64),
  validates a share only against a job it knows, credits each `(job, nonce)` once, and submits exactly the stored
  template with the nonce filled in. Jobs are rebuilt every 10 s and when the tip moves; older jobs on the same tip
  stay good, jobs on an old tip are stale. Pre-fork the work is the previous block hash as before; the block is
  finished, with the pool's clock, when a nonce is found.
- **`/work` fields:** `blockhash, diff, pool_address, netdiff, cb_prefix, new_pow, prev_hash, height`. A miner must
  honour `new_pow` and a 64-character `blockhash`.

- **Difficulty.** A job needs what `mining_heavy3.required_difficulty` says for its timestamp, the function
  `check_block` uses, including the emergency drop 180 s after the parent. `/api/difficulty` is used only when its
  `block_height` is the tip the job is built on.
- **Payouts.** Rewards count once they are final: 30 blocks deep pre-fork, `coinbase_maturity` post-fork. Each share
  records the height it was mined for, and the round is cut at the same height. `PoolStore.distribute` turns shares and
  rewards into amounts in `owed`, in one LMDB transaction; `start_payment` moves an amount into a signed tx in `sent`
  before it is posted. `settle` runs every 10 minutes: a tx 30 blocks deep is done, a missing one is posted again
  unchanged. A new tx is signed only when a block 30 deep is already newer than the old one may be (2 h) and the
  chain does not hold it, so both can never confirm.

**Signalling** is controlled by the node's own `fork_signal` config flag (the pool reads
`config.fork_signal`); set it on the pool's node to vote the fork in. **Until activation,
`new_pow=False`/`cb_prefix=""`, so the pool behaves exactly as pre-hf2 — zero change on mainnet today.**

**Miner clients.** The CPU miner (`optihash/`), the CUDA miner and the OpenCL miner (`gpuminer/`) all speak this
protocol through `poolclient.py`: both inner hashes, both hash lengths, a new job at once when the tip moves, and every
nonce re-checked with `diffme_heavy3` before it is sent.

## 3. Cleanup (Stage 2)

`optihash.py`: removed dead `diffme()` + `bin_convert_orig()` (a post-fork wrong-algo footgun); fixed the
`str.strip(charset)` config-parse bug (→ `split('=',1)`); fixed the worker that re-raised and deadlocked
`runit()`'s `hq.get` (now bounded), and the join loop that joined only the last process; added a sys.path
bootstrap so the in-repo miner uses the modernized root `connections`/`mining_heavy3`; dropped the stale
`optihash/connections.py` duplicate (wire-identical to the root copy).

## 4. Web modernization (Stages 3–4)

`optiexplorer.py` dropped **Flask + Tornado** for pure stdlib `http.server` (mirrors the node's
`rest_api.py`): `GET /` serves a dark, dependency-free, auto-refreshing dashboard; `GET /api/stats`
returns `{ network, pool, miners, payouts, pending }`. It **never reads the ledger** — network
height/difficulty, hf2 fork status, and the pool's rewards/payouts come from the node REST
(`/api/status`, `/api/difficulty`, `/api/fork`, `/api/address/<pool>/transactions`), cached 20 s; per-miner
state comes from the pool's LMDB store (`poolstore/`, `pool/pool_store.py`). The dashboard shows a sha224↔blake2b PoW badge and a
pre-fork/locked-in/active HF2 card. Deps pruned (no flask/tornado) — Stage 5.

## 5. What's verified vs needs live validation

**Hermetic tests:** `test_pool_jobs.py` (jobs, timestamps, limits, stale and duplicate shares, payout paging; blocks judged
by the real consensus functions, before and after the fork), `test_poolclient.py` (pool and solo clients, the CPU miner and
the CUDA host over real HTTP), `test_cuda_kernel.py` and `test_opencl_kernel.py` (the GPU kernels compiled for the CPU,
against `diffme_heavy3`). With a regnet node: `test_pool_integration.py` (`BISMUTH_RUN_MULTINODE=1`).

**Verified here (headless, no node/ledger):** `py_compile` of all changed files; a PoW **byte-identity**
cross-check (miner pre-filter input == `diffme_heavy3` input == node `miner.py` PoW input; `hf2` signal
detected; pre-fork path unchanged); and an HTTP smoke test of the Flask-free explorer (`/` → 200 HTML,
`/api/stats` → 200 JSON, bad route → 404).

**Needs live validation on a real pool + miners across the activation height**, with real GPUs: the end-to-end blake2b transition (miner finds a blake2b share → pool
validates `new_pow=True` → builds a signalling coinbase → node accepts); and the exact activation-boundary `(tip+1) >= fork_height` off-by-one.
Deploy Stage 1 and confirm against a synced node **before** the fork.

## 6. Node communication: 100% REST (no legacy socket to the node)

The pool now talks to the node **entirely over the REST API** — no `connections` socket calls to the node
remain (via the `_node_get`/`_node_post` helpers). Off the old socket commands:

| was (socket) | now (REST) |
|---|---|
| `blocklast` / `diffget` (worker) | `GET /api/status` + `/api/difficulty` |
| `api_mempool` (coinbase build) | `GET /api/mempool` |
| `mpinsert` (payouts) | `POST /api/transaction` |
| fork state | `GET /api/fork` |
| `block` (submit mined block) | **`POST /api/block`** (new) |

**`POST /api/block`** (node, `rest_api.py`) is the REST transport for the legacy socket `block` command:
it routes the submitted block through the **identical `digest_block` path** (no new consensus logic) with
the same mainnet guards (allowed/whitelist, ≥5 connections, not mid-digest, synced), gated by
`rest_api_write` so it is **inert on prod by default**. The pool POSTs the found block to its local node
(which propagates it); the old socket peer-broadcast stays only as a fallback when REST is unavailable.
Run the node with `rest_api=True` + `rest_api_write=True`. *(Verified live on regnet: 403 without
rest_api_write, 400 on a missing block, malformed block routes to `digest_block` → graceful
`accepted: false`.)*

**Invariants preserved:** the coinbase reward tx tuple shape, the 9-field share tuple, and the digest path
are unchanged. The **miner↔pool protocol is now HTTP too**: the pool runs a stdlib `http.server`
(`GET /work` → the work package; `POST /share` → a found nonce, JSON both ways) and the miners
use `poolclient.py` — no `socketserver`, no `connections` on the miner side. The **only** socket
call left anywhere in the pool is the optional block-broadcast **fallback** used when the node REST is
unavailable. So the pool stack is now HTTP/REST end to end.

## 7. Running

```bash
# from the repo root: config.toml, privkey.der/pubkey.der and poolstore/ are taken from the working directory
# pool server (needs a running node)
python3 pool/optipoolware.py
# web dashboard (reads the node REST; default node rest_api_port 5659)
python3 pool/optiexplorer.py              # http://0.0.0.0:9080
# a miner (edit optihash/miner.toml: pool ip/port, miner_address, threads)
cd pool/optihash && python3 optihash.py
```
