# Bismuth Node — Developer Documentation

This directory documents the Bismuth full‑node codebase in its entirety: architecture, consensus
rules, the database model, the peer‑to‑peer protocol, the API surface, cryptography, and the
supporting tooling. It is written for developers who want to understand, operate, or modify the node.

> **Removed components.** The RISC-V (RV32I) contract VM and its dApps, the shielded/RingCT privacy
> layer, the EVM bridge, Hypernodes/Hyperlane and SQLite were all **deleted** from the node. The VM never
> activated on any network; `vm:` operations are stored as ordinary inert transaction data and never
> execute. Dated records — the security audit (25), the storage-format studies (29, 40) and the
> changelogs — may still describe them as they stood when written; they are history, not current
> behaviour.

## Project at a glance

| | |
|---|---|
| **What** | Bismuth — a Proof‑of‑Work cryptocurrency |
| **Language** | Python 3 (single‑process, multi‑threaded node) |
| **Consensus** | PoW "Heavy3" (memory‑hard, 1 GiB lookup file) + PID‑style difficulty retarget, 60 s target block time |
| **Signatures** | RSA‑4096 default via the vendored `polysign` abstraction (also ECDSA secp256k1/r1, ED25519, ML‑DSA, native multisig) |
| **Addresses** | `sha224(public_key_pem).hexdigest()` → 56‑char hex |
| **Storage** | One LMDB environment (`static/blockstore-ledger.db` on mainnet): blocks, difficulty record and every index, committed atomically per block ([05](05-database-and-ledger.md)); in-memory mempool; tokens/aliases in the plugin's own LMDB store |
| **Networking** | Custom protocol: 10‑byte zero‑padded length header + JSON payload over raw TCP; REST API on :5659 |
| **Networks / ports** | mainnet `5658`, testnet `2829`, regnet `3030` |
| **Genesis address** | `4edadac9093d9326ee4b17f869b14f1a2534f96f9c5d7b48dc9acaed` |
| **Reported version** | app `4.7.0.1`; protocol per `config.toml` `version` / `version_allow` (`mainnet0021..0023`) |

## How to read these docs

Start with **00 (overview)** for what Bismuth is and where the project is today, then
**02 (architecture & threads)** for the big picture, then dive into the subsystem you care about. Consensus‑critical material lives in **03 (digest)** and **04 (PoW &
difficulty)** — treat those as authoritative for validation rules.

## Index

| Doc | Topic |
|---|---|
| [00-overview.md](00-overview.md) | **Overview (start here)**: what Bismuth is, networks, node shape, subsystem status, hf2 summary, repo layout, entry points |
| [02-architecture-and-threads.md](02-architecture-and-threads.md) | Node startup sequence, threading model, locks, shared state |
| [03-consensus-blocks-digest.md](03-consensus-blocks-digest.md) | Block digestion pipeline, transaction validation, rewards/fees, hardforks, ledger schema |
| [04-pow-and-difficulty.md](04-pow-and-difficulty.md) | Heavy3 PoW, `heavy3a.bin`, HMAC‑DRBG, difficulty retarget, legacy mining |
| [05-database-and-ledger.md](05-database-and-ledger.md) | The LMDB ledger: sub-databases, atomic block commit / rollback, typed rows, balances, allocations, schema upgrade |
| [06-networking-protocol.md](06-networking-protocol.md) | Wire protocol, P2P command catalog, worker lifecycle, peers/ban logic, RPC client |
| [07-mempool.md](07-mempool.md) | Mempool schema, acceptance rules, `merge()` flow, size tiers & fees, locking |
| [08-api-and-commands.md](08-api-and-commands.md) | Full `ApiHandler` reference, core socket commands, `commands.py` CLI, demo/cmd scripts |
| [09-crypto-wallets-keys.md](09-crypto-wallets-keys.md) | Address/key derivation, `wallet.der`, signing/verification, fee formula, aliases, logging |
| [10-features.md](10-features.md) | Tokens & aliases, plugin system + hooks, regnet |
| [11-configuration.md](11-configuration.md) | `config.toml` reference (every key, migration from `config.txt`), `mandatory_message.json`, peers files |
| [12-tooling-build-tests.md](12-tooling-build-tests.md) | Send/balance scripts, the test suite, chain snapshot tooling, build & CI |
| [13-file-reference.md](13-file-reference.md) | Accurate per‑file index of the whole tree |
| [14-known-issues-and-improvements.md](14-known-issues-and-improvements.md) | Verified bugs, fragile wiring, and the refactor/upgrade roadmap |
| [15-rest-api.md](15-rest-api.md) | The modern, parallel REST/JSON API (**on by default**, reads only; writes need `rest_api_write`) |
| [17-roadmap.md](17-roadmap.md) | Modernization roadmap: phases, what's shipped, refactor history |
| [18-hardfork-hf2.md](18-hardfork-hf2.md) | The bundled `hf2` hard fork: signal-activated scheduler, serialization/difficulty/PoW changes |
| [20-post-quantum.md](20-post-quantum.md) | Post-quantum signatures: ML-DSA-65 signer, the `pq` fork path |
| [21-mining.md](21-mining.md) | The built-in solo miner (`miner.py`) and dual-algo PoW signalling |
| [23-hd-multisig.md](23-hd-multisig.md) | BIP32/BIP39 HD wallets and M‑of‑N multisig (native signer) |
| [25-security-audit.md](25-security-audit.md) | Adversarial security audit: findings, fixes, regression tests |
| [26-storage-postfork.md](26-storage-postfork.md) | Storage migration record: the ledger is LMDB-only (complete) |
| [27-plugins.md](27-plugins.md) | Modern plugin framework; the `tokens_aliases` plugin (tokens/aliases out of core) |
| [29-hf2-serialization-v2.md](29-hf2-serialization-v2.md) | hf2 binary/integer serialization (authoritative spec) |
| [30-genesis-sync-exceptions.md](30-genesis-sync-exceptions.md) | From-genesis sync + the historical validation-exception registry |
| [31-accuser.md](31-accuser.md) | The Accuser: detect/prove/propagate miner equivocation |
| [33-browser-wallet.md](33-browser-wallet.md) | Browser wallet + injected `window.bismuth` provider (non-custodial) |
| [35-difficulty-divergence-selfheal.md](35-difficulty-divergence-selfheal.md) | #23 difficulty-divergence detector + guarded self-heal |
| [36-kvstore-engine-seam.md](36-kvstore-engine-seam.md) | Engine-agnostic KV store seam (`kvstore.py`, `open_store`) |
| [38-tor-onion.md](38-tor-onion.md) | Tor modes (off/external/managed) and the ephemeral onion service |
| [39-pool-mining.md](39-pool-mining.md) | Pool server/miner interop across the fork |
| [40-storage-truebytes.md](40-storage-truebytes.md) | hf2 Stage-4 true-bytes storage (raw sig/address/txrec packing) |
| [41-hf2-coinbase-free-fields.md](41-hf2-coinbase-free-fields.md) | Post-fork coinbase mining header in the freed sig/pubkey slots |
| [42-coinbase-maturity.md](42-coinbase-maturity.md) | Coinbase maturity: rewards unspendable until N blocks deep |
| [43-p2p-snapshot.md](43-p2p-snapshot.md) | **On-demand, DB-direct `/api/snapshot`** streamed from the live LMDB store + P2P bootstrap (both ON by default) |
| [47-fork-resolution.md](47-fork-resolution.md) | **Fork resolution (from nado):** tri-state ancestor probes, possession-before-rollback, one-shot same-height tie-break, corroborated deep reorgs — replaces the blind one-block-per-`blocknf` rollback |
