# doc/41 — hf2: free-form coinbase `operation`/`openfield` (miners carry no mandatory message)

**Status:** IMPLEMENTED + regnet-validated end-to-end (node consensus + solo miner + regnet + pool server).
Gated on `node.fork_height` (folds into the single hf2 fork — no new signal). Builds on doc/29
(binary/integer serialization).

> **Resolved — supersedes the shipped hf2 §2.C "coinbase slots must be empty" rule.** §2.C had merely
> emptied the coinbase `signature`+`public_key` slots to trim spam; it was not a load-bearing invariant
> (the coinbase is authorized by PoW + the reward formula). doc/41 REUSES those freed slots for the mining
> header (slot[4]=PoW nonce, slot[5]=fork-signal commitment), which is what frees
> `operation`/`openfield` to be optional free-form miner data. hf2 is not yet active on mainnet, so this
> pre-activation refinement landed as ONE unit: serialization core + `SignerFactory` rule (no longer
> requires empty; recipient==address kept) + digest readers (nonce from slot[4], signal from slot[5],
> coinbase never sig-verified/replay-checked) + miner.py/regnet.py/optipoolware.py construction + the
> fork-signal reader reading per-era (openfield pre-fork, public_key post-fork) + the §2.C tests inverted.
> Validated on live regnet: test_hf2_fork_transition, test_regnet_dual_pow,
> test_fork_wiring, test_pool_integration.
>
> **GPU miners:** the host drivers and kernels in `gpuminer/` are ported (blake2b, the 64-hex work hash, the
> coinbase layout above for solo mining); they still need a run on real GPUs.

## Goal

Post-hf2 a miner is **not required to populate `operation` or `openfield`**, may put **arbitrary
bytes** there, and **nothing is enforced** on them (no length cap, no mandatory marker). For *every*
transaction (not just the coinbase) an empty `operation`/`openfield` is **omitted** from the
signed/hashed pre-image (compaction), so empty fields cost ~0 bytes and change nothing a wallet must
think about.

## The problem this solves

Today the coinbase `openfield` is the most overloaded field on the chain — a packed string carrying
TWO consensus payloads at once (see fork.py, digest_tx.py):

```
openfield = [FORK2_SIGNAL "hf2"]  +  <PoW nonce>
```

- **PoW nonce** — `miner.py:86,119` writes it; `digest_tx.py:73` reads `received_openfield[:128]` →
  `mining_heavy3.diffme_heavy3` (the PoW input).
- **hf2 fork signal** — `fork.has_fork_signal` / `db_fork_signal_reader`; also `rest_api.py:743`.

So a miner literally cannot leave `openfield` empty without breaking PoW verification and fork
signaling. "Nothing enforced" is impossible while these ride in `openfield`.

## Design — relocate the load-bearing payloads into the coinbase's freed slots

hf2 coinbase compaction (doc/29 §2.C) already makes the coinbase `signature` and `public_key` wire
fields **empty** — the coinbase is authorized by PoW + the reward formula, never by a signature. Those
two slots are dead weight. We **repurpose them post-fork as the coinbase mining header**, with NO
schema change (the wire stays the 8-field tuple, the DB columns are unchanged):

| 8-tuple slot | pre-fork (legacy) | **post-fork coinbase** |
|---|---|---|
| `[4] signature`  | RSA sig | **PoW `nonce`** (raw, ≤255 bytes, `lp1`) |
| `[5] public_key` | b64 pubkey | **mining commitment** = optional `"hf2"` fork-readiness vote |
| `[6] operation`  | op / "0" | **free-form, optional, uncapped miner data** |
| `[7] openfield`  | nonce+signal | **free-form, optional, uncapped miner data** |

Regular (non-coinbase) txs keep `signature`/`public_key` as the signature + key; only their
`operation`/`openfield` gain omit-when-empty (below).

### Pre-image / block-hash commitment (consensus)

The nonce and the signal commitment MUST stay committed to the post-fork block hash (else a miner
could grind/forge them). So `_v2_tx_bytes(is_coinbase=True)` commits the freed slots as the mining
header instead of omitting them:

```
coinbase v2 pre-image =
  ts_cs(u64) | amount(u64) | addr(lp1) | recip(lp1)
  | nonce(lp1)              # from slot[4]
  | commitment(lp1)         # from slot[5]: ["hf2"]
  | FLAGS(u8)               # bit0 operation present, bit1 openfield present
  [ | operation(lp4) ]      # only if present (non-empty)
  [ | openfield(lp4) ]      # only if present (non-empty)
```

Non-coinbase v2 pre-image (`signature_buffer_v2` and `_v2_tx_bytes`) gains the same trailing
`FLAGS | [operation] | [openfield]` shape — empty fields are absent, not zero-length-prefixed.

`FLAGS` disambiguates "field absent" from "field present and empty" deterministically; two
implementations cannot diverge on quoting. The u8 `nonce`/`commitment` length prefixes match the
historical `[:128]` nonce bound and the 0- or 3-byte commitment (`""` or `"hf2"`).

### Enforcement removed (post-fork only)

- `operation` 30-char cap and `openfield` 100000-byte cap are **not applied to the post-fork
  coinbase** at all, and remain only as anti-DoS *mempool* bounds for *non-coinbase* txs (the coinbase
  never transits the mempool). The miner may append any bytes.
- The config-driven `mandatory_message` rule (mempool.py) is unchanged (never applied to a coinbase).

### Readers move, fork-gated (pre-fork path byte-identical)

| reader | pre-fork source | post-fork source |
|---|---|---|
| `digest_tx` nonce | `openfield[:128]` | `signature` slot |
| `fork.has_fork_signal` / `db_fork_signal_reader` | `openfield` | `public_key` slot |
| `rest_api` `/api/fork` query | `openfield LIKE` | `public_key LIKE` |

Each reader selects by `block_height >= node.fork_height` (or, for the coinbase row, by the
compaction marker = empty legacy sig on the reward row). Below the fork, every byte form is unchanged
and locked by `tests/test_characterization.py`.

### Writers (miner-facing)

`miner.py` / `pool/optipoolware.py`: post-fork, write `nonce` → signature slot and the optional
`"hf2"` signal → public_key slot; leave `operation`/`openfield` empty unless the operator
chooses to stamp their own data. The miner no longer assembles a packed `openfield` string.

## First consumer of the freed openfield — the accuser attestation (doc/31 §5.2)

The freed coinbase `openfield` is not just "free for the miner to ignore"; it is the carrier for the
post-fork equivocation-slashing artifact. A **staked** miner attaches a `consensus_key`-signed
**attestation** over the block identity `blake2b(height ‖ parent_hash ‖ tx_commitment)`, laid out as a
trailing TLV `ATTEST_MARKER ‖ keyref ‖ sig` in the coinbase `openfield`. `tx_commitment` is the
`block_hash_at` pre-image with the attestation region itself excluded (so it never signs itself).

This is what makes [doc/31](31-accuser.md)'s equivocation proof non-forgeable post-fork: the coinbase
has no signature to bind (this doc removed it), so the binding admission moves to this separate,
optional, key-attributable attestation — which exists *because* doc/41 freed the openfield. Unstaked
PoW miners attach nothing. (Design only; gated on hf2 + a staking module, neither active yet.)

## Block limits and the work commitment

"Uncapped" is per field. The block as a whole is bounded (`block_limits.py`, consensus, post-fork): at most
**5,000** transactions and **2,000,000** bytes, counted as the UTF-8 length of every field plus 32 bytes per
transaction. The coinbase and its free fields count too. The mempool refuses a transaction that could never
fit in a block.

The nonce is the whole signature slot and is never shortened. The proof of work covers the complete block
except that slot, including the coinbase free fields ([21](21-mining.md), "What the work covers").

## Safety / invariants

- One fork only (hf2); no second signal. Pre-fork serialization, PoW, and fork-signal reads are
  byte-for-byte unchanged (characterization-locked).
- Nonce + signal commitment remain in the block-hash pre-image → PoW keeps its teeth.
- v2 forms are still staged/inert (no mainnet activation yet), so changing the v2 pre-image now is not
  a live-consensus change; the characterization vectors for v2 are regenerated intentionally with this
  doc.
