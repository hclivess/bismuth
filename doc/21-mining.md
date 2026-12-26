# 21 — Mining (Heavy3 PoW, the solo miner, and the dual-algo fork)

Bismuth's proof-of-work is **Heavy3**: `hash(miner_address + nonce + block_hash)` → a memory-hard
**anneal** (7 random-access XOR lookups into a 1 GB `heavy3a.bin` "junction noise" file) → the difficulty
is the longest prefix of the block hash's bits that appears as a *substring* of the annealed result. The
1 GB table is what limits per-GPU advantage. Validation and mining share one function,
`mining_heavy3.diffme_heavy3`.

## Who builds a block

A block = the pending mempool transactions + a **coinbase** (the miner's reward tx) that carries the
mined nonce. Pre-fork the nonce rides in the coinbase **openfield**; **post-fork it moves to the
coinbase `signature` slot** and the optional `hf2` readiness signal to the `public_key` slot, freeing
`operation`/`openfield` as free-form miner data (→ see **doc/41**). Bismuth blocks are built by the
entity that mines them:

| Component | File | Role |
|---|---|---|
| PoW (hash + anneal + difficulty) | `mining_heavy3.py` | shared by the node (validate) and miners (mine) |
| **Solo miner / block-builder** | **`miner.py`** | assembles a full block (mempool txs + signed coinbase), mines Heavy3, digests it |
| GPU miners | `gpuminer/` (CUDA `bis.cu`, OpenCL `heavy3.cl`) | brute-force nonces in parallel, for a pool or solo over a node's REST API |
| Validator | `digest.py` → `mining_heavy3.check_block` | rejects a block whose PoW doesn't meet difficulty |

`gpuminer/` miners normally work for a **pool**: they get work and submit nonces, and the pool builds the block.
In solo mode they build it themselves (`pool/blocktemplate.py`) and send it to `POST /api/block`. `miner.py` is the in-tree **block-builder/orchestrator** (a working CPU solo miner, and the
reference a pool patch follows).

## The solo miner (`miner.py`)

Enable with `mine=True` and a funded wallet; it runs in its own thread (`mining_loop`), serialised with
sync via `db_lock`. Each block:

1. `mine_nonce` — search a winning coinbase nonce on the current tip (no lock; pure compute).
   **Pre-fork** the mined value is a coinbase `openfield` = a **fixed prefix** (the `hf2` readiness
   signal, or empty) + the nonce. **Post-fork** (→ doc/41) the nonce goes to the coinbase `signature`
   slot and `hf2` (or `""`) to the `public_key` slot; `openfield` is no longer assembled.
2. acquire `db_lock`, **re-check the tip** (discard if it moved while mining),
3. `_build_block` — the block in the exact tuple shape the digester wants. Pre-fork: `[pending mempool txs…,
   signed coinbase]`, assembled now. Post-fork: the block that was mined (see below) with its nonce filled in,
4. `digest_block` — validate + commit (it manages `db_lock` release).

The only mining-header payload besides the nonce (pre-fork the coinbase openfield prefix
`_coinbase_prefix`; post-fork the `public_key` slot per doc/41):
- `hf2` — hard-fork readiness for the WHOLE bundle, incl. the modernised PoW, if `fork_signal=True` (doc/18).

Pre-fork it rides (with the nonce) inside the single PoW-hashed `openfield` string, and the node
detection **searches** for the marker. **Post-fork** (→ doc/41) the nonce sits in the `signature` slot
and `hf2` (or `""`) in the `public_key` slot; both stay committed to the block-hash pre-image.

### What the work covers

The PoW pre-image is `address + nonce + H`. The annealed result must match the **previous block hash**, before
and after the fork (`pattern` in `mining_heavy3.check_block`). It never has to match the post-fork `H`: a miner can
vary that at will and could pick one that is easier to match. `H` itself is:

- pre-fork `H` is the **previous block hash**. The work does not cover the block's own contents, so whoever
  sees a mined block could swap its transactions or timestamp and keep the nonce;
- post-fork `H` is `bismuth_serialize.mining_hash_v2(transactions, previous_hash)`: a blake2b-256 commitment
  (64 hex characters) to **everything in the block except the nonce slot** — every transaction with its
  signature, the coinbase timestamp, miner address, signal and free fields, and the parent.

A post-fork miner therefore builds the block first (`_build_template`) and mines on it. It rebuilds the
template every `TEMPLATE_REFRESH` = 10 s to pick up new transactions and a fresh timestamp. A pool hands its
workers `H` as the work hash, and the previous block hash as the pattern ([39](39-pool-mining.md)).

## Dual-algo PoW — the modernisation (doc/18-D, bundled into hf2)

The PoW transition rides the SAME single signalled fork as the rest of the bundle (it briefly had its
own `pow2` signal; that was folded into hf2 on 2026-06-12). `diffme_heavy3(address, nonce, block_hash,
new_pow=…)` selects the inner hash:

- `new_pow=False` → **sha224** (today's Heavy3),
- `new_pow=True` → **blake2b** (28-byte digest, same 224-bit width).

Everything else — the 1 GB memory-hard anneal and the substring-prefix difficulty — is **unchanged**, so
a node/miner switches purely on `new_pow`.

Activation is the hf2 signalling itself (`fork.dynamic_fork_height`):
- miners stamp `hf2` (`fork.FORK2_SIGNAL`) into the coinbase once they are ready for the WHOLE bundle —
  including mining the modernised PoW;
- when the trailing window is all-signalled it locks in and activates at a buried boundary;
- the digester caches `node.fork_height`; `block_height >= node.fork_height` ⇒ `new_pow=True`,
  fed to `check_block` (validation) and used by `miner.py` (mining) — the same height that gates
  the retarget, fees and the serialization era.

So the miner runs old→new across the fork automatically: below the height it mines/validates sha224, at
and above it mines/validates blake2b. The CPU paths already do this (`mining_heavy3.diffme_heavy3:87` —
`blake2b(_data, digest_size=28)` vs `sha224(_data)`; `miner.py:88`).

**GPU kernels.** `gpuminer/bis.cu` (CUDA) and `gpuminer/opencl_alt/kernels/heavy3.cl` (OpenCL) implement both inner
hashes and both lengths of `H`; the work they are given says which. The tests compile them for the CPU and compare them
with `diffme_heavy3` (`tests/test_cuda_kernel.py`, `tests/test_opencl_kernel.py`). They have **not** been run on a real GPU
since the port, so that is still the **operational gate**: check a rig on real hardware before it signals hf2, because
after activation a miner with a wrong kernel finds no blocks.

## Configuration

| Key | Default | Meaning |
|---|---|---|
| `mine` | `False` | run the built-in solo miner (`miner.py`) |
| `fork_signal` | `False` | stamp the `hf2` signal into mined coinbases — asserts whole-bundle readiness, incl. the blake2b Heavy3 (on a GPU rig, first check the ported kernels on the real hardware — see above) |
| `heavy` / `heavy3_path` | — | require/locate the 1 GB `heavy3a.bin` (generated on first boot, ~5 min, then cached) |

## Tested (regnet)

`tests/test_miner.py` drives the **real** miner via the `regtest_mine` command (not the regnet-only
generator): it asserts the miner **embeds a pending mempool tx** and advances the chain, that the
**coinbase carries the `hf2` signal**, and — via `regtest_powcheck`, run inside the node where the Heavy3
mmap lives — that the **dual-algo PoW switches** (sha224 vs blake2b give different difficulties).
