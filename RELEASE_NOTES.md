# Bismuth Node — Modernization Release

A large, **behavior-preserving** modernization of the Bismuth node. The guiding rule throughout:
**consensus does not change except at an explicit, signalled hard fork.** Everything that would alter a
block hash is built, replay-validated on regnet, and ships **inert** — it does nothing on mainnet until
the chain itself votes it in. So this release is safe to run today: the operator-facing wins are live now,
and the consensus-touching work waits behind the fork it was designed for.

> **Legend:** ✅ **active now** · 🕒 **gated** — present + tested, switches on only at a signalled fork.

---

## What's new in 4.7.0 — LMDB-only ledger

The node no longer uses SQLite anywhere. Consensus is unchanged: same blocks, same hashes, same validation.

- **One LMDB ledger** ✅ — `static/blockstore-ledger.db` holds the blocks, the per-block difficulty and
  every index (signature, address history, integer-unit balances, content txid, pubkey registry). A block
  and all of its index entries commit in ONE transaction; a reorg rolls back in one. `ledger.db`,
  `hyper.db`, `index.db`, `mempool.db`, hyperblocks, RAM mode, the commit-marker lockstep, reconcile,
  sequencing checks and autoheal are gone, with ~11k lines of code.
- **In-memory mempool** ✅ — pending transactions live in memory (they are re-broadcast by peers after a
  restart); admission rules unchanged.
- **Dev / Hypernode reward mirrors removed** ✅ — the negative-height synthetic rows are gone; their
  concluded totals (Dev 3,151,476.52720086 BIS, HN 6,521,167.33333333 BIS) are fixed ledger allocations
  (`ledger_genesis.py`), applied automatically, so both balances match the network.
- **Tokens & aliases** ✅ — served only by the always-on `tokens_aliases` plugin (its own LMDB store). The
  first start after upgrading builds that index once from the ledger, in the background.
- **No self-connections** ✅ — the node never dials any address of its own machine (public IP included),
  so a peer list gossiped back to us can no longer make the node "agree" with itself at 100% consensus.
- **Installer** ✅ — `sudo ./install_node.sh` is the documented one-command install; it now also checks an
  existing ledger's schema and prints the upgrade command.
- **TOML configuration only** ✅ — `config.toml` / `config_custom.toml`; an existing `config.txt` is migrated automatically (verified identical) on first start and kept as `config.txt.migrated`.

**4.7.0.1** — TOML configuration only (above); the fork-signal scan reads just the coinbase field; the
regnet test harness can no longer inherit an operator's `api_sync`. Validated on mainnet: an upgraded
4.6 node rolled off a stale 61-block minority fork and synced 31,865 blocks to the network tip
(identical tip hash); 8,321 of 8,337 balances match a reference node exactly (7 malformed early-chain
addresses are not queryable there; 9 dormant addresses carry historical manual corrections).

**4.7.0.2** — security release, upgrade recommended.

- **Exploit fixes** — two ways to have a payment count twice are closed: in the mempool and the miner at once ✅, and as a
  consensus rule with hf2 🕒.
- **Work over the whole block** 🕒 — after hf2 the proof of work covers every transaction, the timestamp and the
  miner address, not only the previous hash. The pattern to match stays the previous hash. Miners and pools must run this version before they signal hf2.
- **Block limits and data fee** 🕒 — after hf2 a block holds at most 5,000 transactions and 2,000,000 bytes, and
  `operation` above 30 bytes is charged like `openfield`.
- **Pool** ✅ — builds its own block templates, counts each reward once, and after hf2 pays only matured rewards.
  `/work` changed: upgrade pool and miners together.
- **GPU miners** — the CUDA and OpenCL kernels compute both the current and the post-fork work. They are checked
  against the node's verifier on a CPU; test them on your own card before signalling hf2.
- **API and wallet** ✅ — `api_getconfig` returns public options only, no submission route bypasses the mempool
  size limit, `/api/proxy` has stricter target checks, and encrypted wallets use scrypt.
- **Networking and storage** ✅ — connections have a handshake gate and read deadlines, a full LMDB map grows instead of
  failing the commit, peers that leave no longer count toward consensus, and one peer lying about its
  height can no longer stop the sync.

**4.7.0.3** — upgrade recommended, in particular from 4.7.0.2.

- **Legacy consensus is frozen until hf2** ✅ — 4.7.0.2 would have started to reject four rare kinds of block at height
  5,131,000 that older nodes accept, which could have split the chain. All of these rules now activate with hf2. Until
  then the mempool and the miner refuse the transactions involved.
- **Ledger checkpoint** ✅ — history up to a fixed height is one record in the code: a digest over every stored row, fees
  and rewards included ([doc/30](doc/30-ledger-checkpoint.md)). It replaces the block-hash checkpoints and every special
  case for early mainnet blocks. No rollback goes below it.
- **Snapshots** ✅ — a fresh node keeps exactly the history the checkpoint commits to, rebuilds all balances and indexes
  from it and syncs everything newer block by block. Nothing is taken on trust from the peer that serves it.
- **Removed** — syncing mainnet from block 1, and the options `sync_from_genesis`, `assume_valid_height` and
  `validation_exceptions_file`. They are ignored if still in a config file.

**4.7.0.4** — upgrade recommended. Changes marked 🕒 activate with hf2; miners must run this version before they signal it.

- **Downloads for every system** ✅ — Windows x64, Linux x64 and macOS arm64 archives with everything a node needs, the
  `tokens_aliases` plugin included. Each has a `.sha256`.
- **Same addresses on every system** ✅ — the node no longer takes RIPEMD-160 from OpenSSL. Where OpenSSL 3 ships without it
  (Ubuntu 22.04, for example) a node could not check secp256k1 and multisig transactions.
- **Windows** ✅ — a node can serve a ledger snapshot, and the ledger's memory map no longer grows fourfold at every start.
- **One signed message** 🕒 — from hf2 every signature scheme signs the transaction id, and a signature or key has one valid
  spelling. The legacy form depends on the Unicode tables of the Python that runs it, so nodes could disagree about a
  transaction. Until hf2 the mempool refuses the texts concerned. Third-party wallets have to sign the id from hf2 on.
- **Difficulty** 🕒 — the post-fork rule moves by at most 1 % per block, follows the average of recent block times, and
  cannot be pushed down with false timestamps.
- **Mempool** ✅ — a full pool keeps the transactions that pay most per byte. The amount sent no longer matters.
- **Token index** ✅ — builds in the background, survives a stop at any point, and a malformed operation cannot stall it.
- **Networking and API** ✅ — time and size limits on peer replies and block ranges, and private-key generation over the
  socket only for the local machine or an address listed by name.

**4.7.0.5** — upgrade recommended, above all with `api_sync` on.

- **REST catch-up on a fork** ✅ — a node with `api_sync` whose newest block lost an ordinary one-block race took its
  source's next block for invalid, banned the source and stopped following the chain. It now asks the source for its
  own tip first and settles a fork by the same rules as the peer protocol: find the common block, hold the longer branch,
  then roll back once.

**Upgrading an existing node** (block store from 4.6.x):

```bash
sudo systemctl stop bismuth-node
git pull
python3 scripts/upgrade_ledger.py static/blockstore-ledger.db --anchor http://<a synced REST node>:5659
sudo systemctl start bismuth-node
```

The upgrade replays the difficulty history (anchored on the peer's published values) and rebuilds every
index from the blocks — ~10 minutes on mainnet, no download. The old SQLite files can be deleted
afterwards. A node with no ledger needs nothing: it bootstraps from a peer snapshot.

## What's new in 4.6.0

Continuation of the modernization, same rule (consensus only changes at a signalled fork). New since the
4.5.0.x series — see `doc/CHANGELOG-2026-06.md` for the commit-anchored detail:

- **One-command node onboarding** ✅ — `git clone … && sudo ./install_node.sh`: all deps, the
  `bismuth-node` service, and an **auto-bootstrapped ledger** on first run (no manual download). The
  website "Run a node" page now reflects this.
- **TOML configuration** ✅ — `config.toml` via stdlib `tomllib` (zero new dep), fully backward-compatible
  with `config.txt`; non-destructive `scripts/migrate_config.py`. (doc/11)
- **Modern Tor / onion routing** ✅ — tri-state `tor` (off/external/**managed**): the node can launch and
  own its own tor with an ephemeral v3 hidden service; `install_node.sh --tor` bundles it. Default off /
  clearnet-unaffected. (doc/38)
- **Faster restarts & lighter queries** ✅ — fixed the multi-minute sync-resume (bounded peer dial +
  bounded startup difficulty scan); every heavy read is now an ordered LMDB index range scan.
- **The ledger is one LMDB environment** ✅ — blocks, per-block difficulty and every index (signature,
  address history, balances in integer units, content txid, pubkey registry) in `blockstore-<ledger>`,
  one transaction per block commit and per reorg. The relational ledger files, hyperblocks, the index
  and mempool databases and the negative-height reward rows are gone (the concluded Dev/HN totals are
  fixed allocations). Existing block stores upgrade with `scripts/upgrade_ledger.py`. (doc/05, 26, 36)
- **Difficulty-divergence detector + guarded self-heal** ✅ — recurrence-prevention for the difficulty
  corruption class, with a permanent restart-loop guard. (doc/35)

---

## Highlights

- **Run the node as a systemd service** — no more `screen`/`nohup`.
- **Graceful shutdown** that keeps the ledger consistent, plus **self-healing** startup recovery.
- A **real solo miner** in-tree (mempool txs + Heavy3 PoW), and a **dual-algorithm Heavy3** ready to switch on by signal.
- A **post-quantum signature suite** (ML-DSA / FIPS 204) added to the pluggable signer layer — real, tested code.
- An on-chain-signalled **auto hard-fork** mechanism so the bundled consensus upgrades activate without a chain split.

---

## Operations ✅

- **systemd service installer** (`scripts/install-node-service.sh`). One command installs `bismuth-node`:
  auto-detects repo/python/user, gracefully stops any running node, enables + starts it, survives reboots,
  restarts on failure. `systemctl stop/restart` is graceful; `journalctl -u bismuth-node -f` for logs.
- **Graceful shutdown.** `SIGTERM`/`SIGINT` (and the `stop` command) now finish the in-flight block and
  drain `db_lock` before exit. Even an abrupt kill leaves a clean ledger: each block is one LMDB
  transaction.
- **Reputation-weighted consensus.** Peers earn/lose reputation on whether the heights they advertise turn
  out real; the "most common block" tip rule is weighted by reputation and gates deep rollbacks (anti-sybil).
- **Connectivity fixes.** No longer self-dials `127.0.0.1` and reports false 100% consensus; saner peer
  retry backoff.

## Mining

- **Built-in solo miner** ✅ (`miner.py`, opt-in `mine=True`). Assembles a full block — pending mempool
  transactions + a signed coinbase carrying the fork-readiness signals — mines real Heavy3, and digests it.
  The in-tree block-builder the GPU nonce-finders (`gpuminer/`) feed into.
- **Dual-algorithm Heavy3** 🕒. The inner hash can modernize `sha224 → blake2b` (same anneal, same
  difficulty); miner and validator switch together at the **single signalled `hf2` fork** (the interim
  separate `pow2` signal was folded into hf2 on 2026-06-12 — stamping `hf2` asserts blake2b readiness,
  and GPU kernels must swap in lockstep at the activation height). Built and regnet-tested; off until
  miners signal. Stale `pow2` keys in old regnet lock-in sidecars are ignored; wipe regnet datadirs
  that carried split (hf2≠pow2) lockins before replaying them. The transition is gated by
  `tests/fork_transition_smoke.py` (lock-in → mid-transition restart → boundary crossing → reorg
  across the boundary → lost-sidecar self-healing), and fork-height detection now runs BEFORE each
  block is judged, so a lost sidecar can never wedge a node on era-mismatched PoW.

## Cryptography — a signature menu ✅ (consensus acceptance 🕒)

- The pluggable `polysign` layer gains a **post-quantum family**: **ML-DSA-44 / 65 / 87** (FIPS 204 /
  CRYSTALS-Dilithium, NIST Cat 2/3/5) and **secp256r1 / P-256** (passkeys / hardware), alongside the
  existing RSA / ECDSA / ed25519. Wallet key is a 32-byte seed; address is a hash of the public key.
- These are **real, tested signers** (sign/verify, deterministic keys, tamper rejection) and are
  registered in the factory — they just aren't accepted in consensus until a future `pq` fork. The
  pivot, if a quantum timeline ever becomes credible, is "flip the fork," not "write the crypto."

## Consensus & the hard fork 🕒

- **Auto hard-fork (`hf2`).** Upgraded miners stamp a coinbase signal; every node computes the same
  activation height from the chain (no split); rules switch on at a buried round boundary. `/api/fork`
  reports readiness.
- Bundled behind it: **a new difficulty retarget** (one rule up and down, no window), **dynamic base fee** (algorithmic,
  from recent block fullness), integer/binary serialization + content-hash txid + canonical sig encoding.
  Old blocks keep their exact bytes and hashes; new rules apply forward only; no re-sync.

## Storage 🕒 / Edges ✅

- **Storage (active):** one LMDB ledger — pubkey-deduped blocks, the difficulty record and O(1)
  balance / signature / address / txid indexes committed atomically per block; integer atomic-unit
  amounts (opt-in). Replay-verified byte-identical block hashes.
- **Edges (live):** parallel compressed **REST API** (now **on by default**), the **block explorer**
  (blocks / tx / address / tokens / nodes / supply), Bitcoin-JSON-RPC and Ethereum/ERC compatibility
  shims (opt-in), and a zero-downtime **bootstrap snapshot**.
- **The whole chain in LMDB** — mainnet's 4,937,451 blocks / 6,426,832 txs are **9.7 GB** in the LMDB
  ledger, less than half the previous on-disk ledger (−58%), byte-verified. The saving is pubkey dedup —
  the entire chain has only **5,586 distinct public keys** across 6.4M txs. Stores built before the
  ledger became LMDB-only are brought to the current schema with `scripts/upgrade_ledger.py` (difficulty
  history replayed and anchored on peers' published values, then every index rebuilt); the node names
  the script and refuses to start on an old schema.
- **`/api/snapshot` is on-demand and DB-direct** — generated from the live LMDB ledger at request time via
  `env.copyfd` (consistent, compacted, streamed straight to the socket): **no pre-built tarball, no doubled
  ledger on disk, never stale**. Measured: **9.7 GB in 75 s**, and the bytes open as a valid block store with
  a tip hash matching the advertised header. `snapshot_serve` + `bootstrap_p2p` are now **on by default**, so
  fresh nodes bootstrap from **peers** (else seed genesis and sync) rather than one hosted file.
- **LMDB stores are namespaced per ledger** (`blockstore-ledger.db` vs `blockstore-regmode.db`).
  They previously shared one directory across mainnet/testnet/regnet, so a regnet run could hand its blocks
  to a mainnet node and the test suite's startup wipe destroyed a live node's stores.

## Documentation ✅

- A complete `doc/` suite (`00`–`21` + README), **audited against the code** this cycle — including new
  deep-dives on the hard fork (`18`), post-quantum (`20`), and mining (`21`).

---

## Upgrade notes

- **Recommended:** `sudo bash scripts/install-node-service.sh` to move off `screen`/`nohup`.
- **Required deps:** `ed25519` + `coincurve` (mainnet carries those tx types — a node without them silently
  rejects every such block). **Optional:** `dilithium-py` (ML-DSA) and `cryptography` (P-256), lazy-loaded.
- **No flag day.** Nothing consensus-affecting turns on until the signalled `hf2` fork — ONE fork that
  bundles everything, including the blake2b PoW swap. Running this release changes how you *operate* the
  node, not how it *validates* the chain — until the network deliberately votes the fork in.
