# doc/23 — HD deterministic-seed wallets & multisig

Status: **HD wallet implemented + tested** (`hd_wallet.py`). Multisig: see §2 below.

Both features are **wallet-side and non-consensus** in the sense that matters here: a Bismuth address is a
hash of a public key, so the chain neither knows nor cares how the key was *derived*, and the HD/multisig
key-management layers add no rules to the node. The address derivation works identically pre- and
post-fork. (The *spend* form does differ post-fork for single-sig ECDSA — hf2 adopts the Ethereum-shape
model where the signature signs the content txid and the public key is dropped; see §1 "To spend". That is
a consensus change in the signature scheme itself, orthogonal to how the key was derived.) They build on
the in-tree secp256k1 ECDSA signer (`polysign/signer_ecdsa.py`,
`Bis1...` Base58Check addresses), because secp256k1 is what makes both BIP32 derivation and key
aggregation natural; `coincurve` and `base58` are already hard dependencies.

---

## 1. HD wallet (BIP32-style) — a fresh address per payment

`hd_wallet.py`. One seed → unlimited deterministic keypairs → a new `Bis1...` receive address for every
payment, exactly like a Bitcoin HD wallet. Every derived address is a real Bismuth ECDSA address that the
node accepts and that can sign transactions (proven end-to-end on regnet — `test_hd_address_is_spendable`
funds a derived address from the RSA wallet, then spends from it with its derived key).

### Why ECDSA, not the default RSA
BIP32 child derivation is a scalar tweak on the private key — `child = parse256(IL) + k_par (mod n)` — a
one-line operation on secp256k1 and effectively impossible for RSA (whose keygen is an expensive prime
search, not a scalar op). So HD uses the ECDSA signer. RSA wallets keep working unchanged; HD is additive.

### Derivation (BIP32)
```
master:  I = HMAC-SHA512("Bismuth seed", seed); k = I[:32] (must be in 1..n-1), chain = I[32:]
CKDpriv(k_par, c_par, i):
   hardened (i >= 2^31): I = HMAC-SHA512(c_par, 0x00 || ser256(k_par) || ser32(i))
   normal   (i <  2^31): I = HMAC-SHA512(c_par, serP(point(k_par)) || ser32(i))
   k_i = (parse256(I[:32]) + k_par) mod n   — invalid (skip index) if I[:32] >= n or k_i == 0
default account path: m / 44' / coin' / account' / change / index    (BIP44 layout)
```
The seed domain tag is **"Bismuth seed"** (not Bitcoin's "Bitcoin seed") — a deliberately distinct
keyspace, so a Bismuth seed can never collide with a Bitcoin wallet derived from the same entropy.
`coin_type` defaults to `0` and is **not** an official SLIP-44 assignment; it only namespaces accounts
within a wallet. The invalid-key cases (IL ≥ n, or child = 0) are ~2⁻¹²⁷ rare; `addresses()` skips them
per BIP32, and `HDNode` rejects an out-of-range key rather than silently reducing it.

### API
```python
from hd_wallet import HDWallet
w = HDWallet(seed_bytes)                 # or HDWallet.from_passphrase("…")  (PBKDF2-HMAC-SHA512, BIP39 step)
addr   = w.receive_address(0)            # m/44'/0'/0'/0/0   -> "Bis1..."
signer = w.receive_signer(0)             # a polysign SignerECDSA ready to sign
for i, a in w.addresses(20): ...         # the external (receive) chain, fresh address per index
node   = w.master.derive_path("m/44'/0'/3'/0/7")   # arbitrary BIP32 path
```
**Passphrase wallets have a version.** `from_passphrase(text, version=1)` is the original PBKDF2 derivation and
stays the default, so existing addresses do not change. Version 2 uses scrypt and is what
`HDWallet.new_from_passphrase()` creates; it returns `(version, wallet)`. Back up the version with the passphrase:
the wrong version opens a different, empty wallet. A BIP39 mnemonic needs no version.

To spend from a derived address: `hd_wallet.sign_transaction(signer, ts, signer.address(), recipient,
amount, op, openfield, post_fork=False)` returns the 8-field tx tuple to `mpinsert` (the test client
exposes `LiteClient.send_with_signer`). It self-verifies before returning, and the wire form depends on the
fork:
- **Pre-fork (`post_fork=False`, the default).** Sign the canonical `signature_buffer` and carry the
  explicit public key. The one easy-to-get-wrong detail, centralised in `tx_public_key_b64`: the tx's
  `public_key` field for ECDSA/ED25519 is the **raw compressed pubkey bytes, base64-encoded** — NOT the hex
  string — because `verify_bis_signature` b64-decodes it and reconstructs the address from those bytes.
- **Post-fork (`post_fork=True`) for a single-sig secp256k1 sender.** hf2 adopts the Ethereum-shape model
  (`hd_wallet.sign_transaction`, `signer_ecdsa.sign_buffer_for_bis_recoverable`): the
  signature signs the **32-byte content txid** (`bismuth_serialize.tx_id_v2`, blake2b-256 over the binary
  6-field pre-image) as a **recoverable compact sig** (`r‖s‖recovery_id`, 65 bytes, lowercase hex), and the
  **`public_key` field is DROPPED** (left empty) — the node recovers the signer via ecrecover and requires
  the recovered address to equal the sender, enforcing low-s. The node selects this path fork-aware in
  `SignerFactory.verify_tx_signature(post_fork, …)`, gated on `is_single_sig_ecdsa(address)`.
- **Post-fork ED25519** signs the same content txid and leaves `public_key` **empty** too: the key is read from the
  address, and a tx that carries one is rejected.
- **Post-fork RSA, native multisig and ML-DSA** sign the content txid with the explicit key (or redeem), which may be
  left empty once it is registered on chain (doc/40).

### Tests (`tests/test_hd_wallet.py`)
Offline: address validity + factory routing, determinism, per-index/account/change uniqueness, seed
sensitivity, path parsing, child-pubkey consistency, **sign/verify through the real `SignerFactory`**,
wrong-key rejection, passphrase reproducibility, invalid-index skipping, out-of-range key rejection. Live:
fund a derived address and spend from it to another derived address.

### BIP39 mnemonic (`bip39.py`) — the 12/24-word backup
The standard human-readable phrase, implemented to spec so it is portable to/from any BIP39 tool:
`generate(strength)` → a 12–24 word mnemonic; `HDWallet.from_mnemonic(phrase, passphrase="")` restores a
wallet (rejecting a bad checksum); `HDWallet.new_mnemonic()` returns `(phrase, wallet)`. The bundled English
wordlist is the canonical 2048-word list (sha256 `2f5eed53…b24dbda`, re-checked by `bip39.verify_wordlist`).
Correctness is pinned to the official Trezor vectors — entropy→mnemonic→seed reproduced byte-for-byte
(`tests/test_bip39.py`), so a Bismuth seed phrase backs up and restores anywhere. The phrase↔seed mapping is
standard BIP39; Bismuth's BIP32 step still keys the master with `b"Bismuth seed"` (a deliberately distinct
keyspace — §1), so the same phrase gives portable BACKUP but Bismuth-specific ADDRESSES. The older
`from_passphrase` remains as a non-BIP39 brain-wallet option.

### Gap-limit scanning (`HDWallet.scan`)
Address/balance discovery across the chain — walk the receive (and change) chain, stopping after
`gap_limit` (default 20, per BIP44) consecutive UNUSED addresses — so restoring from a seed/mnemonic finds
all funded addresses without scanning forever. See §3 below.

---

## 2. Multisig (M-of-N)

### The native signer (base layer, consensus, hf2-gated)
M-of-N is a real multisig *address type*: the node verifies M signatures over the N-key redeem in its own
signature path. **Implemented.**

A normal Bismuth tx verifies **one** signature against the sender address
(`digest_tx.validate → SignerFactory.verify_bis_signature`); the native signer (§2.1) extends exactly that
path with a multisig verifier keyed on the `MAINNET_MULTISIG` / `TESTNET_MULTISIG` address version.

### 2.1 Native multisig signer (base layer, consensus) — IMPLEMENTED

`polysign/signer_multisig.py` + `multisig_wallet.py`. A real M-of-N **address type**: the sender IS a
multisig address, the spend carries M signatures over the N-pubkey redeem, and the node verifies the
threshold in its own signature path. The on-chain analogue of Bitcoin P2SH multisig, gated to post-hf2.

**Address (P2SH-style).** `redeem = bytes([M, N]) || pub₁(33) || … || pub_N(33)`, the compressed pubkeys
**sorted (BIP67)** so the address depends on the owner SET and threshold, never the listing order. The
address is `base58check(version_multisig || ripemd160(sha256(redeem)))` using the already-reserved
`MAINNET_MULTISIG` (`\x4f\x54\xc8`) / `TESTNET_MULTISIG` versions — a fixed textual prefix **`Bism…`**
(mainnet) / **`mBis…`** (testnet), distinct from regular ECDSA `Bis1…`, so factory routing never collides.

**Wire form (rides the existing 8 tx fields — no format change).**
```
public_key field = base64(redeem)
signature field  = base64( bytes([k]) || (owner_idx, sig_len, DER_sig) × k )   # idx STRICTLY INCREASING
```

**Verification (`SignerMultisig.verify_bis_signature`, the node's reject path).**
1. Parse the redeem → `(M, N, owners)`; **rebuild the address and require it == the sender** (so the
   redeem can't be swapped).
2. Parse the signature list; require `k ≥ M`, indices **strictly increasing and `< N`** (distinct owners,
   canonical order), and **every** provided signature valid over the canonical tx buffer under `owners[idx]`.
   Threshold met iff the valid count ≥ M.

**Fork gating.** The threshold check is pure crypto; the hf2 TIMING rule lives in the digester
(`digest.py`): a block carrying a multisig **sender** at/below `node.fork_height` is rejected (an upgraded
node must never accept a multisig spend a pre-fork node would reject — chain-split safety). Receiving
*into* a multisig address is allowed any time (it is just an address). Inert until activation, exactly like
the other hf2 gates. Post-fork a multisig spend still signs the frozen legacy buffer with explicit
pubkeys — it does not move to the content-txid path (only single-sig secp256k1 does).

**This directly answers the known native-multisig hazards** (signature ordering, threshold rules, replay,
serialization): ordering is canonicalised by the strictly-increasing index rule (which also kills
reorder-malleability and stops one owner filling two slots); the threshold is counted over *distinct,
all-valid* signatures; replay/tamper fails because the signatures are over the canonical buffer binding
every tx field (and Bismuth's existing duplicate-signature + timestamp-window guards still apply); the
redeem and signature list are length-prefixed and bounds-checked, never trusted for length.

**Limits (enforced, never truncated).** The tx `signature` field holds up to 8192 characters and `public_key` up
to 4096 (`essentials.MAX_TX_SIGNATURE_LEN` / `MAX_TX_PUBKEY_LEN`). A full 15-of-15 spend fits, so N is bounded by
`MAX_OWNERS = 15` alone. `serialize_redeem` and `MultisigAccount.assemble_signature` still reject an over-long
field **at build time**.

**Wallet (`multisig_wallet.MultisigAccount`).** `from_owners([keys…], M)` → address + redeem;
`partial_sign(buffer, owner)` → one owner's `(idx, sig)`; `assemble_signature([partials])` combines them;
`sign_transaction([≥M owners], …)` builds, combines, self-verifies and returns the 8-field tx. Owners can
be raw secp256k1 keys, `SignerECDSA`, or **HD-derived `hd_wallet.HDNode`s** — so a vault composes with §1's
deterministic-seed keys (each owner derives from its own seed). This is the create / sign / partial-sign /
combine / broadcast flow a multisig wallet needs.

**Tests (`tests/test_multisig_signer.py`).** 14 offline adversarial + 2 live regnet: address routing &
order-independence, every quorum verifies, **threshold-not-met / non-owner-sig / one-owner-two-slots /
out-of-order-index / replay-on-different-message / wrong-redeem / unsorted-redeem rejected**, build
validation, the signature-field size bound, serialize/parse round-trip + corruption, HD-owner composition;
and live: fund a 2-of-3 vault and spend it with two owners post-fork, plus an under-threshold spend the
node refuses.

### Still deferred for the native signer
- **More than 15 owners** (`MAX_OWNERS`).
- **Nested / script multisig** (multisig-of-multisig, weighted keys, per-key policy) — not supported.
- **HTLC composition** (a hashlock/timelock spend path on top of the redeem) for atomic swaps — not
  implemented.

---

## 3. Gap-limit scanning (wallet recovery)

`HDWallet.scan(is_used, gap_limit=20, account, change)` and `HDWallet.scan_used_addresses(...)`. When a
wallet is restored from a seed/mnemonic, the addresses it once handed out aren't recorded anywhere on the
wallet side — they must be rediscovered by walking the derivation chain and asking the chain "was this
address ever used?". The BIP44 **gap limit** bounds that walk: stop after `gap_limit` (default 20)
*consecutive* unused addresses. The gap counter resets on every hit, so a wallet with gaps smaller than
the limit is fully recovered, while an all-empty chain terminates quickly.

`is_used(address) -> bool` is a caller-supplied oracle, so the scanner stays node-agnostic — wire it to
whatever the wallet can see (e.g. `balanceget`, an address's tx history via the REST API, or an explorer).
`scan_used_addresses` sweeps both the external (receive) and internal (change) chains for an account.

Tests (`tests/test_hd_wallet.py`): offline — recover a sparse wallet (`{0,1,4,7,19}`), stop correctly past
the gap (index 25 invisible at limit 20, found at limit 30), empty chain, both chains; live — fund receive
indices 0 and 2 (leaving 1 empty), then rediscover exactly `{0,2}` from the seed via a balance oracle.
