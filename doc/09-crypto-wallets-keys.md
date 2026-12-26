# 09 — Cryptography, wallets & keys

## Addresses & keys

A Bismuth (legacy) address is `sha224(public_key_pem.encode("utf-8")).hexdigest()` — a **56-char
hex** string. The default scheme is **RSA-4096**; public-key PEMs are 271 chars (1024-bit, legacy) or
799 chars (4096-bit) and that length is validated on load.

All signing, verification and address validation go through **`polysign`** (`SignerFactory`), which
offers a **menu of signature schemes**. As of the revival, **polysign is vendored in-tree** under
`polysign/` and its non-RSA signers are lazy-loaded, so an RSA-only mainnet node depends only on
`pycryptodomex` (see [14](14-known-issues-and-improvements.md)). `SignerFactory` selects the signer by
address shape: 56-hex → RSA; `Bis1…` → ECDSA/ED25519.

The available signers (`SignerType` → class, with the mainnet base58 address-version prefix where the
family is self-identifying):

| Signer | `SignerType` | Module | Mainnet address version | Notes |
|--------|--------------|--------|-------------------------|-------|
| RSA-4096       | `RSA = 1`        | `signer_rsa.py`       | `00` (56-hex)   | default mainnet scheme; only hard dep is `pycryptodomex` |
| ECDSA secp256k1| `ECDSA = 2`      | `signer_ecdsa.py`     | `4f545b` (`Bis1…`) | Bitcoin-style curve; pubkey embedded |
| ED25519        | `ED25519 = 3`    | `signer_ed25519.py`   | `03b86cf3` (`Bis1…`) | Edwards curve; pubkey embedded |
| ML-DSA-65      | `MLDSA = 4` (`MLDSA65`) | `signer_mldsa.py` | `064d4453` | post-quantum, NIST Cat 3 (FIPS 204 / Dilithium3); hash-of-pubkey address |
| ML-DSA-44      | `MLDSA44 = 5`    | `signer_mldsa.py`     | `064d4432` | post-quantum, NIST Cat 2 (Dilithium2); hash-of-pubkey address |
| ML-DSA-87      | `MLDSA87 = 6`    | `signer_mldsa.py`     | `064d4438` | post-quantum, NIST Cat 5 (Dilithium5); hash-of-pubkey address |
| secp256r1 (P-256) | `SECP256R1 = 7` | `signer_secp256r1.py` | `06523100` | classical NIST curve; passkeys / hardware secure-elements; hash-of-pubkey address |

The ML-DSA family and secp256r1 keep their wallet key as a **32-byte seed** (deterministic KeyGen /
key-derivation) and use a **hash-of-pubkey address** (`base58(version + sha256(pubkey) + checksum)`),
exactly like RSA — the full pubkey rides in the tx's `public_key` field. Their crypto deps
(`dilithium_py`, `cryptography`) are imported on first use, so an RSA-only wallet does not need them. A node does. The post-quantum
ML-DSA signers are **inert on consensus** until a signalled `pq` fork (see [20](20-post-quantum.md)).

## `wallet.der`

Despite the `.der` extension, it is a **JSON text file** with three keys:

```json
{ "Private Key": "<PEM, or simplecrypt blob if encrypted>",
  "Public Key":  "<PEM>",
  "Address":     "<56-hex>" }
```

`essentials.keys_load[_new]` reads it (and auto-upgrades legacy `privkey.der`/`pubkey.der`);
`keys_check` generates a new RSA-4096 wallet on first run; `keys_save` writes it. There is no
explicit "encrypted" flag — an encrypted private key is detected by `RSA.importKey` failing, after
which `keys_unlock` prompts for a password and decrypts with `simplecrypt`. `wallet_keys.py` is a
minimal standalone reader/generator used by the `keygen` command.

## Signing & verification

`essentials.sign_rsa(timestamp, address, recipient, amount, operation, openfield, key,
public_key_b64encoded)` builds the canonical buffer
`str((str(timestamp), address, recipient, "%.8f"%amount, operation, openfield)).encode("utf-8")`,
signs it via `SignerFactory.from_private_key(...).sign_buffer_for_bis(buffer)`, verifies it
immediately, and returns the 8-field transaction tuple (or `False`). Verification anywhere uses
`SignerFactory.verify_bis_signature(signature, public_key_b64, buffer, address)`. The public key is
stored on-chain base64-encoded; **pre-fork** the txid is the first 56 chars of the signature.

**Post-fork (hf2) — content-hash txid.** Post-fork the canonical id is no longer a slice of the
signature but a **content-hash txid**: `blake2b-256` (`digest_size=32`, **64-hex**) over the **binary
pre-image** of `(timestamp, address, recipient, amount, operation, openfield)`, with the timestamp in
integer centiseconds and the amount in integer atomic units (`bismuth_serialize.tx_id_v2`, doc/29). The
ledger keeps a `txid` index written with each block, so a lookup is one read; the api is
**shape-dispatched**: a 64-char lowercase-hex query is a content-hash txid, anything else a prefix
search in the signature index. Pre-fork rows keep the byte-identical `signature[:56]` slice.

**Post-fork single-sig secp256k1 — recoverable path.** An ordinary (non-multisig) secp256k1 sender
switches to an Ethereum-shape model: it signs the **32-byte content txid itself** via
`signer.sign_buffer_for_bis_recoverable(txid_bytes)`, producing a **65-byte recoverable** compact
signature (`r‖s‖recovery_id`) as lowercase hex; the **`public_key` field is dropped**. Verification
(`SignerFactory.verify_tx_signature` → `SignerECDSA.verify_bis_signature_recovered(sig, txid_hex,
address)`) recovers the signer via **ecrecover** and requires the derived address to equal the sender
— there is no explicit public key to check. **Low-s is enforced** (high-s/zero is rejected, never
normalised) so the signature is non-malleable.

Every scheme signs the content txid post-fork, and it is the canonical id of every transaction. Signatures and keys are
accepted in one spelling only. What goes into `public_key` differs:

- **ED25519**: must be **empty**. The key is embedded in the address, the node takes it from there, and a
  tx that carries one is rejected.
- **RSA / ML-DSA / secp256r1 / native multisig**: the explicit key (for multisig the redeem), or empty once
  the address's key is registered by an earlier confirmed block (pubkey-by-reference, doc/40;
  `GET /api/pubkey/{address}` tells).

## Fees

`essentials.fee_calculate(openfield, operation='', block=0, base_fee=None, fork_height=None)`
= `base + size/100000`, **+10** for `token:issue`, **+1** when `openfield` starts with `alias=`; quantized
to 8 dp. `block` is the height the tx is mined into and selects the size rule:

- **pre-fork**: `size` = the characters of `openfield`; `operation` (30 characters at most) is free.
- **post-fork**: `size` = the UTF-8 **bytes** of `openfield` plus the bytes of `operation` above
  `FREE_OPERATION_BYTES` and the bytes of signature + public key above `FREE_WITNESS_BYTES` (2,048). Both fields are uncapped by themselves; the block limits bound the whole tx.

`base` is the static `BASE_FEE = 0.01` when `base_fee is None`.
This **static** formula is the **pre-fork** consensus fee — pinned by the characterization checks in
`tests/regnet_smoke.py` (and `tests/test_characterization.py`).

**Post-fork (hf2) — dynamic base fee.** Post-fork the base is **demand-responsive**, not
the static `0.01`. Once per block `node.base_fee` is set to
`fee_dynamics.base_fee(BASE_FEE, recent_loads, target=TARGET_WEIGHT)` (`fee_dynamics.py:39`): a
window-averaged (`WINDOW=20`), clamped (`[MIN_MULT=0.5, MAX_MULT=10]×` the static fee) multiple of
`0.01` that scales with recent **block WEIGHT** — `tx count + (openfield + operation bytes) // W_UNIT` (a
gas/vbyte-style measure), **not** tx count alone. The weight window is read from the **LMDB
ledger** (`block_store.recent_block_weights`). `digest` passes this `base_fee`
into every `fee_calculate` call; the only operation surcharges are `token:issue` (+10) and an `alias=`
openfield (+1) (`essentials.fee_calculate`). Wallets read the live minimum from `/api/fee`
(`base_fee`, plus `size_unit`, `size_divisor`, `free_operation_bytes`, `static_base_fee`, `post_fork`, `target_weight`, `weight_unit_bytes`, `window`, the
mult clamps). The formula is a pure, deterministic function of the recent chain (no saved fee state across
restarts), and the ledger is rolled back with the chain so the window is always canonical.

## `simplecrypt.py`

Based on `simple-crypt`: AES-256-CTR with scrypt key derivation (N=2^17, 128 MB) in format 3, which is what
`encrypt` writes; formats 0–2 (PBKDF2-HMAC-SHA256, 100,000 iterations at most) still decrypt. HMAC-SHA256 integrity, 32-byte salt. Wire format
`[4-byte header][32-byte salt][ciphertext][32-byte HMAC]`. `encrypt(password, data)` /
`decrypt(password, data)` are the API; used only by `keys_unlock`.

## Aliases (the `tokens_aliases` plugin)

Human-readable names, first-come-first-served, indexed by the always-on `tokens_aliases` plugin
(`plugins/tokens_aliases/`, doc/27) into its own per-ledger LMDB store (`token_index.TokenIndex`:
`alias_fwd` alias → address, `alias_rev` address → aliases, an `ajournal` undo log for reorgs). The
legacy claim is `openfield = "alias=<name>"` (the alias is the openfield with `alias=` stripped, via the
shared lru-cached `essentials.replace_regex`).

### Alias evolution ops (mutable ownership)

The `tokens_aliases` plugin (doc/27) adds three structured operations giving aliases **mutable
ownership** instead of one-shot first-claimant binding. These are **plugin-level (non-consensus)** —
projected into the plugin's own LMDB store from committed blocks; the base layer is unaffected:

| `operation` | `openfield` | Effect |
|---|---|---|
| `alias:register` | the alias to claim | claims `alias` for the sender (first claimant wins, like `alias=`) |
| `alias:transfer` | `recipient:alias` | moves ownership of `alias` to `recipient` — **owner-only** (sender must be the current owner) |
| `alias:free` | the alias to release | releases `alias` so anyone can claim it again — **owner-only** |

Coinbase rows are filtered (`reward == 0`), and structured ops are projected in one height-ordered
pass so a `transfer`/`free` always sees its prior `register`. The **legacy `alias=` first-claimant
convention still applies pre-fork** (and remains honored alongside the structured ops); the evolution
ops are the post-fork path to mutable, transferable names.

## Logging

`log.log(logFile, level="WARNING", terminal_output=False)` returns a `logging.Logger` (named
`'root'`) with a rotating file handler (5 MB × 2 backups) and a stdout handler; when
`terminal_output=False`, a filter shows only `Status:` lines and errors on the console. The node
stores it as `node.logger.app_log`.
