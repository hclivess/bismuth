# doc/25 — Adversarial security audit (post-fork crypto & consensus)

> **Removed components.** The first audit pass (2026-06) also covered the shielded value layer
> (`shieldedv1.py`, `ringct.py`, `bulletproof.py`), the RISC-V VM (`vm_engine.py`, `vm_state.py`) and the
> DEX contract (`contracts/dex.py`). All of those were **deleted from the codebase in 2026-07/08** — none
> ever activated on any network. Their findings are kept below only as a short historical note; the
> sections that follow describe surviving code.

Scope (surviving): the **native multisig signer** (`polysign/signer_multisig.py`), the post-fork
**recoverable single-sig / content-txid** path, the **REST write path** (`rest_api.py`), and the
**rollback/reorg** machinery (`chain_ops.py`, `block_store.py`). The audit threat-models the well-known
crypto/blockchain attack classes of the past decade; crypto was tested empirically, not assumed.

**Method.** Each primitive was validated adversarially in isolation before consensus wiring. The audit then
red-teamed the integrated consensus paths with two independent reviewers (rollback completeness;
validate/apply soundness + determinism) plus direct crypto attacks. Every retained finding has a regression
test.

## Findings & fixes (surviving code)

| # | Severity | Class | Finding | Fix | Test |
|---|----------|-------|---------|-----|------|
| 4 | Low | Fork-activation consistency | The native-multisig fork-gate used `<= fork_height` (reject), activating multisig **one block later** than the other hf2 gates (`>= fork_height`). Benign for split-safety (more conservative) but a spec inconsistency. | `digest.py` gate changed to `< fork_height`, aligning activation. | (consistency; covered by the multisig live test post-fork) |

**Historical (removed components).** Findings #1–#3 were in code that no longer exists: #1 (Critical) a
Bulletproof verifier that trusted the proof's bit-width `n` (inflation; fixed by pinning `n`); #2 (High)
reorg paths that did not rebuild `vm_state` (custody inflation / state-root wedge; fixed by one shared
rebuild on every rollback path); #3 (Medium) a junk `amt` on a RingCT spend output that passed validate but
failed apply (sidecar desync). The rollback lesson from #2 carries forward in the current design: the
ledger and every index now roll back in **one LMDB transaction** (`BlockStore.rollback`), then the plugin
stores, on every reorg path. The same pass also cleared the removed layers against Frozen-Heart Fiat-Shamir,
Pedersen-generator independence, key-image double-spend, cross-version note confusion, DEX reentrancy /
overflow and ring/aggregate DoS bounds.

## Attack classes checked and the defense that holds

- **ECDSA signature malleability (BIP62/BIP146, txid-malleability class).** libsecp256k1 enforces low-s on
  verify, so a high-`s` malleated multisig component signature is rejected. (`test_multisig_signer::test_signature_malleability_low_s_rejected`.)
- **Post-fork single-sig recoverable path & content-hash txid (Ethereum-shape, txid-malleability class).**
  Post-hf2 the canonical id of *every* tx is the **content-hash txid** — `blake2b-256` of the pre-image
  consensus signs (timestamp/address/recipient/amount/operation/openfield), normalised via
  `amounts.ledger_value` so it is storage-mode agnostic, and indexed in the ledger's `txid` sub-db.
  Lookup is **shape-dispatched** (`rest_api`): a 64-char hex query resolves the content txid, anything else
  falls back to the legacy `signature[:56]` match; pre-fork rows keep their historical `signature[:56]` ids
  byte-for-byte. Only an **ordinary single-sig secp256k1** tx uses the recoverable-signature path: it signs
  the 32-byte content txid, carries a 65-byte recoverable hex signature, **drops the `public_key` field**,
  and the signer is recovered via `ecrecover` and required to equal the sender address — low-s is enforced
  (rejected, never normalised), so the signature is non-malleable and the txid is stable. **RSA, ED25519,
  ML-DSA and native MULTISIG keep legacy buffer + explicit-pubkey signing** post-fork (multisig verifies
  N-of-M over the frozen buffer — it does **not** sign the txid); all of them still receive the
  content-hash txid as their canonical id. (`test_hf2_recoverable`, `test_hf2_fork_transition`.)
- **Consensus determinism.** All randomness is confined to signing; every verify path (single-sig,
  recoverable, multisig) is pure — no time, float, env, or order-dependent result. Canonical encodings make
  signer and verifier byte-identical.
- **Multisig threshold / ordering / replay.** ≥ M distinct valid sigs at strictly-increasing owner indices
  (kills reorder-malleability and one-owner-two-slots); the address is rebuilt from the redeem and matched;
  BIP67-sorted redeem (one accepted redeem per address); sigs are over the canonical buffer binding every tx
  field (replay handled by Bismuth's existing dup-signature + timestamp-window guards). (`test_multisig_signer`.)
- **Rollback completeness.** A reorg reverses blocks, balances and every index atomically in one LMDB
  transaction, then the plugin stores. (`test_rollback_reorg`, `test_consensus_invariants`.)
- **DoS bounds.** The REST write body is capped; read parameters are length-capped (L-10 below).

## Residual / out of scope
- **PoW-economic attacks** (51%, selfish mining, time-warp) and **network-layer** attacks (eclipse) are
  properties of the base chain, unchanged by this branch. Reorg handling is covered by the measured
  fork-resolution design (doc/47), validated on the two-node regnet harness.

---

## 2026-06-21 audit — hf2 REST/proxy, txid/sig, mempool boundary, alias ops

A second deep adversarial pass (7 attack classes, each finding re-verified by an independent skeptic
before it was retained) over this session's new surface: the recoverable single-sig/ecrecover path,
content-txid determinism, the mempool fork transition, alias evolution ops, the `/api/proxy` relay, and
the new REST read endpoints. **No critical and no high-severity defect in the hf2 cryptographic or
block-determinism core** — the recoverable verifier rejects (does not normalise) high-s, binds the
recovered key to the sender, checks recovery-id + 65-byte length, prevents double-hashing, and the
scheme dispatch + fork-gating are unambiguous in both directions (see the attack-class list above).
Counts: **0 critical · 4 high · 4 medium · 11 low**. The high/medium issues were all in the REST/sync
transport, not the consensus rules.

### Fixed this session

| Sev | Finding | Fix | Test |
|---|---|---|---|
| High | **H-1** integer-mode REST sync shipped a lossy float amount (`display_amount`), diverging from the exact-string socket sync above 2⁵³ units → a REST-synced vs socket-synced partition once integer storage is on (latent today). | `amounts.consensus_amount` (exact, never float) on the sync wire (`rest_api._row_to_sync_tx`). | `test_audit_fixes::test_*consensus_amount*` |
| High | **H-2** `/api/proxy` followed HTTP redirects, so a 3xx `Location` to an internal host bypassed the SSRF guard. | refuse redirects (`_proxy_fetch` raises on 3xx). | `test_audit_fixes::test_proxy_fetch_refuses_redirect` |
| High | **H-3** DNS-rebind TOCTOU: the guard resolved once, `urlopen` re-resolved at connect. | pin the validated public IP and connect to it (Host/SNI keep the hostname). | `test_audit_fixes::test_proxy_guard_*` |
| High | **H-4** the 64-hex content-txid lookup full-scanned the whole post-fork ledger (unauth DoS). | bounded lookup (since superseded by the O(1) LMDB `txid` sub-db). | (regnet) `test_hf2_fork_transition` |
| Med | **M-1** proxy reachable to any public host/port (scanner/oracle). | target-port allowlist + collapsed error surface. | `test_audit_fixes::test_proxy_*port*` |
| Med | **M-2** no proxy rate/concurrency cap (amplification DoS). | per-IP token bucket + global concurrency semaphore. | `test_audit_fixes::test_proxy_rate_limit_blocks_floods` |
| Low | **L-2** `node.verify` (startup `--verify`) was fork-unaware → flagged every post-fork single-sig row invalid. | route through `SignerFactory.verify_tx_signature` by row height. | (same path as the tested `digest_tx.validate`) |
| Low | **L-10** token/alias/address read params uncapped. | length-cap + 400 early. | `test_audit_fixes` |

### Verified-safe (claimed but refuted on the second pass)
Alternate-IP-encoding SSRF (the guard validates resolved IPs, not the raw host), injection on the
token/alias/transaction endpoints (parameterised at the time; the store is now LMDB key lookups, with no
query language at all), alias ownership theft (transfer/free no-op
unless the owner == the consensus-authenticated sender), alias reorg-rollback correctness (reverse-order
undo), replay/double-spend (per-block balance check bounds the malleable-signature dedup so there is **no
inflation, no chain split**), coinbase RSA-lock (the ecrecover path is unreachable for coinbase).

### Also fixed this session (Batch 2)
- **L-1** post-fork single-sig secp256k1 now REJECTS a non-empty public key (`signerfactory.verify_tx_signature`)
  — the recoverable path drops the key, so any pubkey is unverified malleability noise. (`test_hf2_recoverable`.)
- **L-5** the tokens_aliases plugin's legacy `alias=` claim is now an `elif` of the structured-op chain, so a
  single `alias:register` tx can no longer ALSO claim a second (legacy) name. (`test_alias_register_no_legacy_double_claim`.)
- **L-6** `alias:transfer` rejects a self-transfer (no-op churn). (`test_alias_self_transfer_is_noop`.)

### Open / deferred (tracked)
- **M-3/M-4** consensus dedup keys on the signature, not the canonical content txid — bounded (no
  inflation; the balance check governs), but the txid is not a unique key under signature malleability.
  Deferred to a consensus-adjacent batch (dedup-on-txid post-fork + truncate-before-dedup); best done
  together with the txid binary form (doc/29).
- **GPU kernels** (`bis.cu`/`bismuth.cl`) are sha224-only — an **operational gate** on any mainnet hf2
  signal (post-fork PoW is blake2b); they must be ported first. See doc/21.
- The hf2 binary/integer serialization rework is specified in **doc/29**: Stages 0-2 (v2 tx pre-image
  codec, binary/integer block hash, binary signing pre-image for single-sig secp256k1) shipped; Stages 3-4
  (pubkey-by-reference, coinbase compaction) staged. **doc/41** refines the coinbase compaction: the freed
  coinbase `signature`/`public_key` slots are repurposed as the **mining header** (PoW nonce + the optional
  `"hf2"` readiness signal, or `""`) rather than left empty, and `operation`/`openfield`
  become optional free-form — the coinbase stays PoW-authorized, is never signature-verified, and remains
  inflation-safe (the reward formula governs).
