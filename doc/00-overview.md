# 00 — Overview (start here)

The single top-level map of the Bismuth full node **as it stands today**: what Bismuth is, how the node
is put together, the state of every subsystem, and where each detailed doc lives. Read this, then
[`02`](02-architecture-and-threads.md) (startup + threads), then the subsystem you care about.
Consensus rules are authoritative in [`03`](03-consensus-blocks-digest.md) and
[`04`](04-pow-and-difficulty.md); the full doc index is [`README.md`](README.md).

## 1. What Bismuth is

Bismuth is a Proof-of-Work cryptocurrency written in Python. A single program — `node.py` — is the full
node: it validates and stores the chain, talks to peers, serves wallets/explorers/exchanges over the
legacy socket API and the REST API, and accepts mined blocks. The GUI/CLI wallets live in separate
repositories (TornadoWallet, tk-wallet); this repo is the node, its built-in solo miner, the pool
software and the no-GUI helpers.

Distinguishing design choices:

- **Transactions are 8-field tuples** (`timestamp, sender, recipient, amount, signature, public_key,
  operation, openfield`). The `operation` + `openfield` pair is a generic data channel that features
  (tokens, aliases, messages) are built on *without* changing the base tuple.
- **Transaction id.** *Pre-fork* the txid is the first 56 chars of the signature. *Post-fork* the
  canonical txid is a **content hash** — `blake2b-256` over the transaction content (the binary v2
  pre-image, [`29`](29-hf2-serialization-v2.md)), 64 lowercase hex chars, indexed in the ledger's
  `txid` sub-db. Lookup is shape-dispatched: a 64-char hex query resolves through the `txid` index,
  anything else through the `sig` (signature[:56]) index. Pre-fork rows keep their bytes and ids.
- **One LMDB ledger.** The whole chain and every index the node reads (difficulty, signatures, address
  history, balances, txids, pubkey registry) live in one LMDB environment; each block commits — and each
  reorg rolls back — in a single transaction ([`05`](05-database-and-ledger.md)).
- **Memory-hard PoW ("Heavy3")** over a deterministic 1 GiB lookup file, with a PID-style difficulty
  controller targeting a 60-second block time; hf2 switches to LWMA difficulty and the blake2b inner
  hash ([`04`](04-pow-and-difficulty.md), [`21`](21-mining.md)).
- **Signatures** via the vendored `polysign` abstraction: RSA-4096 by default, plus ECDSA
  secp256k1/secp256r1, ED25519 and post-quantum ML-DSA-44/65/87 ([`09`](09-crypto-wallets-keys.md),
  [`20`](20-post-quantum.md)). *Post-fork*, only **ordinary single-sig secp256k1** signs the 32-byte
  content txid with a 65-byte recoverable signature and drops the `public_key` field (signer recovered
  via `ecrecover`, low-s enforced). RSA, ED25519, ML-DSA and native multisig keep signing the legacy
  buffer with an explicit public key.
- **A bespoke wire protocol**: 10-byte zero-padded length header + JSON payload over raw TCP
  ([`06`](06-networking-protocol.md)), alongside the modern REST API ([`15`](15-rest-api.md)).

### At a glance

| | |
|---|---|
| **Language** | Python 3 (single-process, multi-threaded node) |
| **Consensus** | PoW Heavy3 + PID retarget (LWMA post-hf2), 60 s target block time |
| **Addresses** | `sha224(public_key_pem).hexdigest()` → 56-char hex (RSA); scheme-specific for the other signers |
| **Storage** | One LMDB environment per network; in-memory mempool; tokens/aliases in the plugin's own LMDB store |
| **Configuration** | `config.toml` + `config_custom.toml` ([`11`](11-configuration.md)) |
| **Genesis address** | `4edadac9093d9326ee4b17f869b14f1a2534f96f9c5d7b48dc9acaed` |
| **Version** | app `4.7.0.3` (`node.VERSION`); protocol per `config.toml` `version` / `version_allow` |

### Networks

| Network | Purpose | Port | `ledger_path` → LMDB ledger | Notes |
|---|---|---|---|---|
| **mainnet** | production | 5658 | `static/ledger.db` → `static/blockstore-ledger.db` | REST on 5659 |
| **testnet** | public test chain | 2829 | `static/ledger_test.db` → `static/blockstore-ledger_test.db` | |
| **regnet** | local regression testing | 3030 | `static/regmode.db` → `static/blockstore-regmode.db` | fixed difficulty, blocks minted on demand (`regtest_generate`) |

`ledger_path` names the ledger; the LMDB environment is `blockstore-<ledger name>` beside it
(`kvstore.store_path`), so every network has its own store.

## 2. The shape of the node

```
                         ┌──────────────────────── node.py ────────────────────────┐
  peers (TCP 5658) ────► │ ThreadedTCPServer → per-conn handler (socket command set)│
  wallets/explorers ───► │           │                                              │
  (legacy socket API)    │           ├─ digest_block()  ── consensus core ──────────│
                         │           │     ├ mining_heavy3 (PoW verify)             │
  REST clients ────────► │ rest_api  │     ├ difficulty / difficulty_lwma (retarget)│
  (HTTP :5659)           │ (aiohttp) │     ├ polysign / SignerFactory (sig verify)  │
                         │           │     └ DbHandler → BlockStore (LMDB ledger)   │
                         │  Mempool ◄┘     (in memory)       tokens_aliases plugin  │
                         │  ConnectionManager → worker() threads → outbound sync     │
                         └───────────────────────────────────────────────────────────┘
```

Data flow for a new block: a miner or peer sends a `block` (or `blocksfnd` during sync); the handler
calls `digest_block()` (`digest.py`), which takes `node.db_lock`, validates every transaction
(signature → balance/overspend → double-spend), verifies the PoW against the current difficulty,
computes the reward, commits the block in one LMDB transaction, prunes the mempool and advances the
tip. Outbound `worker()` threads relay the new tip; fork choice is described in
[`47`](47-fork-resolution.md).

## 3. Subsystem map

| Area | What | State |
|---|---|---|
| **LMDB ledger** | `block_store.py` — sub-dbs `blocks`, `hashes`, `pk`/`pkr` (pubkey dedup), `diff`, `sig`, `addr`, `bal`, `txid`, `pkref`, `meta`; `dbhandler.py` is a thin facade; `kvstore.py` is the LMDB layer ([`36`](36-kvstore-engine-seam.md)) | **the ledger** on every network; schema upgrades via `scripts/upgrade_ledger.py` ([`05`](05-database-and-ledger.md), [`26`](26-storage-postfork.md)) |
| O(1) balances | `bal` sub-db — per-address credited/rewards/debited/fees in integer units, written inside the block commit | **active** — the overspend check and every balance API read it |
| Allocations | `ledger_genesis.MAINNET_ALLOCATIONS` — the concluded Development Reward / Hypernode Payouts totals as fixed balance allocations (meta `alloc`) | **active** on mainnet |
| Integer amount storage | `amounts.py`, `ledger_integer_amounts` | regnet-validated; default off |
| Unified rollback | `chain_ops.rollback` → `BlockStore.rollback`, then the plugin stores | **done** (`test_rollback_reorg`) |
| Consensus guardrail | `tests/test_consensus_invariants.py` — no overspend / double-spend / negative / foreign-sender / tampered-sig | **every test run** |
| Difficulty | `difficulty.py` (PID); `difficulty_lwma.py` gated on `node.fork_height` | LWMA **gated**, inert until hf2 activates |
| #23 divergence self-heal | `chain_ops.detect_difficulty_divergence` ([`35`](35-difficulty-divergence-selfheal.md)) | detect + autoheal **default on**, loop-guarded |
| Auto-recovery rollback | `essentials.rollback_allowed`, `rollback_consensus` | **default on**, reputation-gated |
| Fork resolution | `fork_resolution.py` — tri-state probes, possession-before-rollback, corroborated deep reorgs ([`47`](47-fork-resolution.md)) | **active** |
| Peer reputation | `peers_reputation.py` | **wired** — reputation-weighted tip |
| Accuser | equivocation detect/prove/propagate ([`31`](31-accuser.md)) | Phase 1, inert by default |
| Settled history | `ledger_checkpoint.MAINNET`: one digest over all rows below it, final ([`30`](30-ledger-checkpoint.md)) | **active** |
| hf2 scheduler | `fork.dynamic_fork_height` + coinbase signal + `/api/fork` | **wired** end-to-end on regnet (`test_fork_wiring`); inert on mainnet until miners signal |
| Coinbase maturity | rewards unspendable until `COINBASE_MATURITY` deep ([`42`](42-coinbase-maturity.md)) | hf2-gated |
| Solo miner | `miner.py`, dual-algo Heavy3 (`mining_heavy3.py`) ([`21`](21-mining.md)) | built; blake2b path gated on hf2 |
| Pool | `pool/` server + miners ([`39`](39-pool-mining.md)) | built |
| GPU miner | `gpuminer/` — CUDA (`bis.cu`) + OpenCL | sha224 + blake2b, pool and solo; kernels proven on the CPU only, a run on real GPUs is the operational gate before a mainnet hf2 signal |
| REST API | `rest_api.py` (+ `rest_client.py`, `transport.py`) ([`15`](15-rest-api.md)) | **on by default** (:5659), reads; writes need `rest_api_write` |
| api_sync | `api_sync.py`, `api_sync_worker.py` — headers-first chain fetch over REST | proven by a two-node harness; default off (`api_sync`) |
| Bootstrap | `snapshot_p2p.py` — DB-direct LMDB snapshot from peers, tip height + hash verified; else genesis + sync ([`43`](43-p2p-snapshot.md)) | **on by default** (`snapshot_serve`, `bootstrap_p2p`) |
| Bitcoin JSON-RPC | `rpc_bitcoin.py` — bitcoind-style chain/mempool/mining/network reads + gated send/submit; -32601 for UTXO/Script/PSBT/wallet | implemented, flag `rpc_bitcoin` (off) |
| Ethereum shim | `rpc_ethereum.py` — `eth_*` chain and account reads (blocks, txs, balances, receipts, filters); contract-execution calls (`eth_call`, `eth_getCode`, …) answered -32601 since there is no contract VM | implemented, flag `rpc_ethereum` (off) |
| Market data | `rest_stats.py` `/api/stats/market` — wBIS price/liquidity read on-chain from the Uniswap V2 (Ethereum) and PancakeSwap V2 (BNB Chain) pools | **active** |
| Tokens / aliases | `plugins/tokens_aliases` + `token_index.py`, own LMDB store, rolled back on every reorg ([`27`](27-plugins.md)) | **shipped** |
| HD + multisig wallets | `hd_wallet.py`, `bip39.py`, `multisig_wallet.py` ([`23`](23-hd-multisig.md)) | **shipped** |
| Browser wallet | non-custodial `window.bismuth` provider ([`33`](33-browser-wallet.md)) | shipped |
| Tor | off / external / managed + ephemeral onion ([`38`](38-tor-onion.md)) | built |
| Explorer | `explorer.bismuth.cz` (`web/explorer`, SPA over the REST API) — blocks, tx, address, tokens, nodes, supply, stats | **live** |

"Inert" = present and tested but not triggered on mainnet until its gate opens.

## 4. The hf2 hard fork

There is **exactly one** consensus fork — `hf2` ([`18`](18-hardfork-hf2.md)) — and everything that
changes consensus folds into it. Activation is signal-driven: upgraded miners place the readiness signal
`hf2` in their coinbase, every node computes the same activation height from the chain
(`fork.dynamic_fork_height`, cached on the single `node.fork_height`), and the new rules switch on at the
next round boundary. The bundle:

- binary/integer serialization and the content-hash txid ([`29`](29-hf2-serialization-v2.md));
- secp256k1 single-sig signing the txid (recoverable signature, no `public_key` field);
- coinbase compaction: the freed coinbase signature slot carries the mining nonce, the `public_key` slot
  carries only the readiness signal `hf2` or `""`, and `operation`/`openfield` are free-form
  ([`41`](41-hf2-coinbase-free-fields.md)) — the reward formula is unchanged;
- coinbase maturity ([`42`](42-coinbase-maturity.md));
- LWMA difficulty and the blake2b-inner Heavy3 PoW ([`04`](04-pow-and-difficulty.md), [`21`](21-mining.md)).

**Continuity:** old blocks keep their bytes and hashes; new rules apply forward only; validation is
height-gated; no re-sync.

## 5. Principles

1. **Consensus changes only at the signalled `hf2` fork.** The block-hash and signing pre-images are
   frozen in `bismuth_serialize.py` and characterization-locked.
2. **Replay-verified.** Every storage/representation change re-hashes the chain through the frozen
   boundary (`replay_verify.py`, `tests/test_replay.py`) and must be byte-identical.
3. **Incremental and config-flagged.** New behaviour is validated on regnet + replay before it can
   matter on mainnet; old peers keep working.
4. **Modernize at the edges, freeze the core.** New clean modules at the seams; the consensus core is
   touched only through the frozen layer, and only at the fork.

## 6. Repository layout (top level)

| Path | What |
|---|---|
| `node.py`, `node_init.py` | the node (entry point) and its startup |
| `digest.py`, `digest_tx.py`, `chain_ops.py`, `fork_resolution.py` | validate/commit pipeline, rollback, fork choice |
| `mining_heavy3.py`, `miner.py`, `difficulty.py`, `difficulty_lwma.py`, `hmac_drbg.py` | PoW, solo miner, difficulty |
| `block_store.py`, `dbhandler.py`, `kvstore.py`, `txrec.py`, `sigbytes.py`, `addrbytes.py`, `ledger_genesis.py` | storage (LMDB ledger, facade, codecs, genesis + allocations) |
| `mempool.py` | unconfirmed-transaction pool (in memory) |
| `connections.py`, `connectionmanager.py`, `peershandler.py`, `peers_*.py`, `worker.py`, `snapshot_p2p.py`, `tor_manager.py` | networking + bootstrap |
| `apihandler*.py`, `commands.py`, `rest_api.py`, `rest_stats.py`, `rpc_bitcoin.py`, `rpc_ethereum.py` | API surfaces + CLI |
| `essentials.py`, `wallet_keys.py`, `hd_wallet.py`, `bip39.py`, `multisig_wallet.py`, `polysign/` | crypto / wallets / signatures |
| `fork.py`, `bismuth_serialize.py` | hf2 scheduling + frozen serialization |
| `plugins/`, `plugins.py`, `plugin_base.py`, `token_index.py`, `regnet.py` | feature layers |
| `options.py`, `config.toml`, `mandatory_message.json`, `peers*.txt` | configuration / data |
| `pool/`, `gpuminer/` | pool server/miners, GPU miners |
| `web/` | bismuth.cz site, explorer, browser wallet |
| `tests/`, `scripts/`, `tools/` | test suite, maintenance scripts |
| `doc/` | this documentation |

Per-file detail: [`13`](13-file-reference.md).

## 7. Entry points

| Command | Purpose |
|---|---|
| `python3 node.py` | run a node (reads `config.toml` / `config_custom.toml`) |
| `python3 node.py regnet2` | run a regnet node (used by the tests) |
| `python3 node_stop.py` | ask a local node to stop |
| `python3 commands.py <cmd> [args]` | CLI wrapper over node socket commands |
| `python3 send_nogui_noconf.py …` | build/sign/submit a transaction without prompts |
| `python3 miner.py` | built-in solo miner ([`21`](21-mining.md)) |
| `python3 -m pytest -q` | full test suite (boots a real regnet node) |
| `python3 tests/regnet_smoke.py` | dependency-light smoke/characterization gate |

## 8. Operational deployment (live)

- **Node:** synced mainnet node, REST API on :5659.
- **bismuth.cz** and **explorer.bismuth.cz:** nginx + Let's Encrypt; the explorer is a static SPA with a
  same-origin `/api/` proxy to the node.
- Fresh nodes bootstrap from **peers** (DB-direct LMDB snapshot, [`43`](43-p2p-snapshot.md)), else
  genesis + sync.

## 9. What's left

1. **GPU-miner check on real hardware** (`gpuminer/`, blake2b ported): the operational gate before hf2 is signalled on mainnet.
2. **Serialization Stages 3-4** (pubkey-by-reference, true-bytes storage) behind replay validation
   ([`29`](29-hf2-serialization-v2.md), [`40`](40-storage-truebytes.md)).
3. **Mainnet integer-amount cutover** (`ledger_integer_amounts`).
4. **REST-capable mainnet peers** so `api_sync` can replace socket sync.
5. **Accuser Phase 2** (on-chain slashing) folded into hf2.

Roadmap detail: [`17`](17-roadmap.md); known issues: [`14`](14-known-issues-and-improvements.md).
