# 03 — Consensus: blocks, digestion & rewards

The consensus core is `digest.py`. `digest_block(node, data, sdef, peer_ip, db_handler)` accepts a
list of blocks (each a list of raw transaction tuples) and validates+commits them atomically.
`fork.py` holds hardfork heights; `ledger_genesis.py` holds the genesis block and the fixed mainnet
balance allocations. This document is the
authoritative reference for validation rules — do not change behavior here without the
characterization tests (see [14](14-known-issues-and-improvements.md)) passing identically.

## Digestion pipeline (per block)

1. **Ban check** — if `node.peers.is_banned(peer_ip)`, raise immediately.
2. **Lock** — acquire `node.db_lock` (skip the whole digest if already held); spin until
   `mp.MEMPOOL.lock` is free.
3. For each block (`process_block_data` → `BlockProcessor`):
   1. **Stop check** — bail if `node.IS_STOPPING`.
   2. **Fork-reward guard** — past `fork.POW_FORK` (mainnet 1,450,000 / testnet 894,170), verify the
      reward stored at `POW_FORK+1` is `< REWARD_MAX (6)`; otherwise the node is on the old chain →
      `rollback_under(POW_FORK-1)` and abort.
   3. **Parse & sign-check every transaction** (`from_raw_transaction` + `Transaction.validate`):
      truncate fields to max lengths; verify the signature via the fork-gated
      `SignerFactory.verify_tx_signature(post_fork, …)` (`post_fork = block_height >= node.fork_height`,
      the single hf2 fork). **Post-fork ordinary single-sig secp256k1** uses the Ethereum-shape path:
      the signature is a 65-byte recoverable hex sig over the 32-byte **content txid** (the canonical
      pre-image `(timestamp, address, recipient, amount, operation, openfield)`), the `public_key`
      field is **dropped**, the signer is recovered via `ecrecover` and must match the sender address,
      and low-s is enforced. **All other cases** — every pre-fork tx, and post-fork RSA / ED25519 /
      ML-DSA / native multisig — keep the legacy path:
      `verify_bis_signature(sig, pubkey_b64, buffer, address)` over the explicit public key, where
      `buffer = str((timestamp, address, recipient, amount, operation, openfield)).encode()` (multisig
      requires M-of-N DER sigs over that frozen buffer — it does **not** sign the txid). The
      **last** transaction in the block is the coinbase/mining tx (amount 0). Pre-fork it has an RSA
      sender and the nonce is the first 128 chars of its openfield; **post-fork (→ see
      [doc/41](41-hf2-coinbase-free-fields.md)) the coinbase carries a mining header in its freed slots —
      the `signature` slot holds the bare PoW nonce and the `public_key` slot holds only the readiness
      signal `"hf2"` or `""` — so it is never signature-verified or
      replay-checked, and its `operation`/`openfield` are optional free-form miner data.**
   4. **Block timestamp ordering** — coinbase timestamp must be strictly greater than
      `node.last_block_timestamp`.
   5. **Duplicate-signature check** — no signature may already exist in the ledger (the `sig`
      index, `BlockStore.signature_exists`), and there are no intra-block duplicates. (Post-fork the coinbase's `signature` slot holds the PoW
      nonce, not a signature, and is exempt from this replay check — see [doc/41](41-hf2-coinbase-free-fields.md).)
   6. **Difficulty** — `difficulty(node, db_handler)` returns the 8-tuple; stored in `node.difficulty`.
   7. **Block hash** — `sha224(str(transaction_list_converted) + last_block_hash)`.
   8. **Duplicate-block check** — reject if `block_hash` already exists.
   9. **Proof-of-Work** — `mining_heavy3.check_block(height, miner_address, nonce, last_block_hash,
      diff, …, new_pow=…)` (the `nonce` is read post-fork from the coinbase `signature` slot rather than
      its openfield — see [doc/41](41-hf2-coinbase-free-fields.md)) where `new_pow` is true once
      `height >= node.fork_height` (the single
      hf2 fork — the PoW swap is bundled into it), selecting the modernised blake2b Heavy3
      (see [04](04-pow-and-difficulty.md)).
   10. **Balances & fees** — for every non-coinbase tx: enforce the per-block tx-age window, sum the
       sender's debits+fees across the block, compute the fee, and require
       `balance >= amount` and `balance - block_debit - block_fees >= 0`
       (the sender's balance read O(1) from the ledger's `bal` index, `BlockStore.balance`, cached per
       address). Remove each confirmed signature from
       the mempool.
   11. **Update tip** — set `node.last_block` / `node.last_block_hash` (then write).
   12. **Plugin hooks** — fire `block` / `fullblock`.
   13. **Post-fork sender-type timing gate** (`digest.py` ~637), still BEFORE the commit: a SENDER
       address of a post-fork-only type (native multisig, ML-DSA, secp256r1 —
       `SignerFactory.address_is_post_fork_sender_type`) is only accepted at/after `node.fork_height`; any
       such spend at a lower height (or while `fork_height` is unset) raises (chain-split safety —
       receiving INTO such an address is always fine).
   14. **Commit** — `db_handler.commit_block(height, block_hash, rows, diff_save)`: the rows, the
       difficulty record and every ledger index (signature, address history, balances, txid, pubkey
       registry) in ONE LMDB write transaction (`BlockStore.commit_block`).
   15. **Plugin state** — the `tokens_aliases` plugin projects `token:`/`alias=` ops into its own LMDB
       index from the block hook ([27](27-plugins.md)).
4. **Checkpoint** — `checkpoint_set(node)` advances `node.checkpoint` (the rollback floor).
5. **Cleanup (`finally`)** — release `db_lock`; fire `digestblock`.

On any exception, nothing of the failing block is in the ledger (its commit is all-or-nothing), the
chain tip is restored from the ledger, the peer earns a warning (and is
banned past threshold), and `ValueError("Chain: digestion aborted")` propagates.

## Transaction validation rules

Field maxima (truncation in `from_raw_transaction`): address/recipient 56, signature 684, public
key (b64) 1068, operation 30, openfield 100,000; nonce 128; timestamp `%.2f`; amount `%.8f`.

A transaction is rejected unless all hold:
- timestamp not in the future, and within 24 h of the last block timestamp;
- amount ≥ 0; sender and recipient pass `address_validate`;
- signature verifies and is non-empty and unique (ledger + intra-block);
- per-block tx-age window: ≤ 2 h before the block timestamp from block 1,450,000 onward (was 24 h);
- sender can afford `amount` and the block's cumulative debits + fees, summed per 56-character address as it is
  stored (`_block_address_totals`);
- pre-fork, its content (timestamp, sender, recipient, amount, operation, openfield) does not repeat a confirmed
  transaction (`tx_replay.py`). A signature has several valid encodings, so uniqueness of the signature string
  alone would let anyone repeat somebody else's payment. Mainnet blocks up to 5,131,000 are final and exempt;
- post-fork, the block has at most 5,000 transactions and 2,000,000 bytes (`block_limits.py`).

Coinbase tx additionally: must be last, amount exactly 0; pre-fork an RSA sender address. **Post-fork
the coinbase is unsigned — its `signature`/`public_key` slots instead carry the mining header (PoW nonce
+ the optional `hf2` readiness signal), so it is not signature-verified (→ see
[doc/41](41-hf2-coinbase-free-fields.md)).**

No `operation` whitelist exists — any string is allowed (≤30 characters pre-fork). `token:issue`/`token:transfer`
and `openfield` starting with `alias=` trigger feature processing and fee surcharges.

## Reward & fee model

**Mining reward** (`min` floor 0.5 BIS; the switch is keyed on the fixed `POW_FORK`, **not** hf2):

| Range | Formula |
|---|---|
| pre-`POW_FORK` (height < 1,450,000) | `15 - height/500000 - 2.4` |
| post-`POW_FORK` mainnet (≥ 1,450,000) | `15 - (height-1450000)/1100000 - 9.5` |
| post-`POW_FORK` testnet (≥ 894,170) | `15 - (height-894170)/1100000 - 9.5` |

The coinbase `reward` column stores `mining_reward + sum(fees in block)` — all fees go to the miner.

**Fee** (`essentials.fee_calculate`): `base + len(openfield)/100000` (post-fork: UTF-8 bytes of `openfield` plus the
bytes of `operation` above 30, instead of `openfield` characters), plus **+10** for
`operation == "token:issue"`, plus **+1** when `openfield` starts with `alias=`; quantized to 8 dp.
`base` is the static `BASE_FEE = 0.01` pre-fork (and whenever no `base_fee` is passed). **Post-fork**
the caller passes the **dynamic base fee** (`fee_dynamics.base_fee`): `0.01 × clamp(avg(recent block
weights)/TARGET_WEIGHT, 0.5, 10)`. The congestion signal is per-block **WEIGHT/`TARGET_WEIGHT` (30)**
read from the ledger (`block_store.recent_block_weights`). There are no other operation surcharges.

**Dev / HN rewards**: the Development Reward and Hypernode Payouts were minted every 10th block until
height 4,380,000 and have concluded. Their totals are fixed balance allocations carried by the mainnet
ledger (`ledger_genesis.MAINNET_ALLOCATIONS`, stored in the ledger's meta `alloc` and folded into the
balance reads) — no block rows.

## Hardforks (`fork.py`)

There are **two distinct forks**, gated by **different signals** — do not conflate them:

**1. Legacy `POW_FORK` (a FIXED height, `Fork.__init__`)** — the historical 2020 reward/version fork.

| Symbol | Value | Meaning |
|---|---|---|
| `POW_FORK` | 1,450,000 | mainnet legacy reward/version fork height |
| `POW_FORK_TESTNET` | 894,170 | testnet equivalent |
| `FORK_AHEAD` | 5 | blocks before the fork at which old protocol versions start being rejected |
| `REWARD_MAX` | 6 | reward at `POW_FORK+1` ≥ this ⇒ wrong chain ⇒ rollback (`check_postfork_reward`) |
| `versions_remove` | `mainnet0017..0020` | versions banned after the fork |

At `POW_FORK`: the reward formula switches, old versions are dropped (`limit_version`), the tx-age
window tightens to 2 h, and the checkpoint granularity drops from 1000 to 30 blocks (≈ max 59-block
rollback). This is a **fixed-height** fork — nothing here reads `node.fork_height`.

**2. Dynamic `hf2` fork (`node.fork_height`, signal-activated)** — the modern single bundle. Its height
is **not** a constant: it is derived deterministically from an on-chain miner signal
(`FORK2_SIGNAL = "hf2"` — read pre-fork from coinbase openfields, post-fork from the coinbase public_key
slot, → see [doc/41](41-hf2-coinbase-free-fields.md);
`dynamic_fork_height` locks in after a
`FORK2_WINDOW`-block run and activates a `FORK2_BURY`-buried round boundary later) and persisted to a
sidecar. `node.fork_height` is `None` until lock-in, so every rule below is inert on mainnet pre-fork.
Everything bundled into hf2 gates on `block_height >= node.fork_height`: the blake2b Heavy3 PoW swap
(`new_pow`, pipeline step 9), the fork-aware signature path (steps 3, `SignerFactory.verify_tx_signature`),
the post-fork sender-type timing gate (step 13),
and the LWMA difficulty retarget (`difficulty_lwma.py`, gated in `difficulty.py`). There is one signal
and one activation height — never add a second fork knob.

**Regnet** never participates in either fork's difficulty path: `difficulty(node, …)` returns a fixed
`regnet.REGNET_DIFF` tuple immediately when `node.is_regnet` (`difficulty.py:75`), so the LWMA/legacy
controllers are bypassed entirely.

## Ledger rows

A transaction is the 12-field row `(block_height, timestamp, address, recipient, amount, signature,
public_key, block_hash, fee, reward, operation, openfield)`, stored per block in the LMDB ledger's
`blocks` sub-db and returned with its column types restored (`block_store.typed_row`: height integer,
timestamp/amount/fee/reward numeric, the rest text). Every height is a real block (≥ 1, genesis from
`ledger_genesis`); the per-block difficulty lives in the `diff` sub-db. See
[05](05-database-and-ledger.md).
