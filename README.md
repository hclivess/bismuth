# Bismuth

Bismuth is a **proof-of-work cryptocurrency written in Python**. A node
validates blocks, maintains the ledger, talks to peers, mines, and serves wallets and explorers.

> **Status — modernization fork.** This tree is an in-progress modernization of the Bismuth node. The
> guiding rule is that **consensus does not change**: the same blocks must produce the same hashes and
> validate identically. Every change is replay-verified (the chain is re-hashed end-to-end through a
> frozen serialization boundary) and gated by the test suite, so storage, networking and APIs can be
> modernized safely behind a fixed consensus layer. See the [Roadmap](#roadmap) and
> [`doc/05`](doc/05-database-and-ledger.md).
>
> For production, use a tagged release — `main` may be ahead of what's network-validated.

---

## Quickstart

### Download (Windows, Linux, macOS)

No Python needed. Get the archive for your system from the
[latest release](https://github.com/hclivess/bismuth/releases/latest):

| System | File |
|---|---|
| Windows x64 | `bismuth-node-<version>-windows-x64.zip` |
| Linux x64 | `bismuth-node-<version>-linux-x64.tar.gz` |
| macOS arm64 | `bismuth-node-<version>-macos-arm64.tar.gz` |

Unpack it and run `bismuth-node` (`bismuth-node.exe` on Windows). Everything the node writes — `config.toml`,
`wallet.der`, the ledger in `static/` — stays in that folder. If you start it from a folder that already has a
`config.toml`, it uses that folder instead. The first start computes a 1 GiB PoW file and then downloads the ledger from
a peer. Stop the node with `Ctrl+C`. To upgrade, stop it and unpack the new version over the old folder; back up
`wallet.der` first.

Every archive has a `.sha256` next to it: `sha256sum -c <file>.sha256` on Linux, `shasum -a 256 -c <file>.sha256` on macOS.

**Windows says the app is not safe.** The Windows build is not signed, so SmartScreen does not know its publisher.
Compare the output of `Get-FileHash <file>.zip` with the `.sha256`, run `Unblock-File <file>.zip` before you unpack it, or
choose *More info* → *Run anyway*. If an antivirus removes the program, report the false positive to its vendor
([Microsoft](https://www.microsoft.com/wdsi/filesubmission)).

**macOS refuses to open it.** The build is not notarized. Run `xattr -dr com.apple.quarantine <folder>` once.

### From source

Requires **Python 3.10+** (developed/tested on 3.12; the release builds use 3.11).

### One-command install (Debian/Ubuntu)

```bash
git clone https://github.com/hclivess/bismuth.git && cd bismuth
sudo ./install_node.sh
```

`install_node.sh` installs the system + Python dependencies (LMDB, ed25519 with the Python 3.12 build
fix, secp256k1), verifies every import, writes and enables the `bismuth-node` systemd service and starts
it. A fresh node bootstraps its LMDB ledger from a peer's DB-direct snapshot (doc/43) and syncs the rest.
Flags: `--no-start`, `--restart`, `--deps-only`, `--no-apt`, `--regnet`, `--tor`, `--service-name NAME`,
`--user USER` (`./install_node.sh --help`). Idempotent — re-run it after a `git pull`.

Upgrading a node whose block store predates the LMDB-only ledger: stop it and run
`python3 scripts/upgrade_ledger.py static/blockstore-ledger.db --anchor http://<a synced REST node>:5659`
(the node refuses to start on an old schema and prints this command; the installer warns too).

### Manual

```bash
# 1. install dependencies
pip3 install -r requirements-node.txt

# 2. run a node (mainnet)
python3 node.py

# 3. stop it cleanly
python3 node_stop.py
```

### Run as a service (systemd) — recommended

Don't babysit a `screen`/`nohup`. Install the node as a systemd service — it survives reboots, restarts
on failure, and stops **gracefully** (systemd sends `SIGTERM`, the node finishes its in-flight block and
drains `db_lock`; every block commit is one atomic LMDB transaction anyway):

```bash
sudo ./install_node.sh                    # deps + service (full installer, above)
sudo bash scripts/install-node-service.sh # service only, deps already installed
```

The service-only installer auto-detects the repo dir, `python3`, and user; gracefully stops any node already running
on `:5658`; writes `/etc/systemd/system/bismuth-node.service`; and enables + starts it. After that:

```bash
systemctl status  bismuth-node     # up / synced?
systemctl stop    bismuth-node     # graceful stop
systemctl restart bismuth-node     # graceful restart
journalctl -u bismuth-node -f      # follow the logs
```

The service sets `BISMUTH_IGNORE_CONFIG_CUSTOM=1` so it always boots **mainnet** even if a leftover
regnet `config_custom.toml` is present.

### Local dev chain (regnet) + tests

`regnet` is a private, instantly-mineable chain for development — no peers, no real PoW. The test
suite spins one up automatically:

```bash
# run the full test suite (launches a throwaway regnet node)
python3 -m pytest

# or run a regnet node yourself (REST API on :3031, socket on :3030)
cp tests/config_custom.toml config_custom.toml
python3 node.py regnet2
```

Configuration lives in `config.toml` (template: `config.toml.example`; see
[`doc/11`](doc/11-configuration.md)); regnet/test overrides are in `tests/config_custom.toml`. An existing
`config.txt` is migrated to `config.toml` automatically on first start.

---

## REST API

A modern, read-only HTTP API runs alongside the legacy socket protocol (on by default,
`rest_api = false` turns it off; port `5659`, regnet `3031`). It is self-describing — `GET /api` (or the bare root `/`) lists
every method:

| Endpoint | Purpose |
|---|---|
| `GET /api/status` | node height, peers, difficulty, consensus |
| `GET /api/capabilities` | REST/transport capabilities for peer sync (reachable = capable) |
| `GET /api/block/height/{n}` · `GET /api/block/hash/{h}` | a single block |
| `GET /api/blocks/since/{h}` · `GET /api/blocks/range/{a}/{b}` | block ranges, for **parallel** sync |
| `GET /api/balance/{address}` | confirmed balance |
| `GET /api/transaction/{txid}` | a transaction |
| `GET /api/address/{address}/transactions` | recent txs (`?limit=N`) |
| `GET /api/mempool` · `GET /api/peers` | pending txs · known peers |

**Transport compression** is applied at the HTTP layer: responses are `gzip`/`br` compressed for any
client that sends `Accept-Encoding` (browsers, and the bundled `rest_client.py`). Add `?compress=none`
to read plaintext, or `?compress=gzip|br` to force a codec.

`rest_client.py` is the parallel block-fetch client: it discovers a peer (`GET /api/capabilities`) and
pulls `/api/blocks/range` in concurrent, compressed chunks — the modern alternative to the serial
socket sync. Full REST API reference: [`doc/15`](doc/15-rest-api.md).

---

## Architecture at a glance

| Concern | Where | Notes |
|---|---|---|
| Consensus serialization | `bismuth_serialize.py` | **frozen** signing/block-hash byte forms; the boundary everything hides behind |
| Block processing | `digest.py` | validates and applies blocks |
| PoW / difficulty | `mining_heavy3.py`, `difficulty` | Heavy3 hashing |
| Ledger / storage | `block_store.py`, `dbhandler.py`, `amounts.py`, LMDB | one LMDB environment: blocks, difficulty, signature/address/balance/txid indexes, committed atomically per block |
| Ledger upgrade | `scripts/upgrade_ledger.py` | brings an older block store to the current schema (difficulty replay + reindex) |
| Mempool | `mempool.py` | pending transactions |
| Networking (legacy) | `node.py`, `connections.py` | length-prefixed JSON over sockets |
| Networking (modern) | `rest_api.py`, `rest_client.py`, `transport.py` | HTTP API + parallel fetch + compression |
| Crypto / keys | `polysign/` | RSA / ECDSA / ed25519 signers |

Full design docs are in [`doc/`](doc/) — start with [`doc/00-overview.md`](doc/00-overview.md) and the
[file reference](doc/13-file-reference.md).

---

## Documentation

| | | |
|---|---|---|
| [00 Overview](doc/00-overview.md) | [02 Architecture & threads](doc/02-architecture-and-threads.md) | [03 Consensus, blocks, digest](doc/03-consensus-blocks-digest.md) |
| [04 PoW & difficulty](doc/04-pow-and-difficulty.md) | [05 Database & ledger](doc/05-database-and-ledger.md) | [06 Networking protocol](doc/06-networking-protocol.md) |
| [07 Mempool](doc/07-mempool.md) | [08 API & commands](doc/08-api-and-commands.md) | [09 Crypto, wallets, keys](doc/09-crypto-wallets-keys.md) |
| [10 Features](doc/10-features.md) | [11 Configuration](doc/11-configuration.md) | [12 Tooling, build, tests](doc/12-tooling-build-tests.md) |
| [13 File reference](doc/13-file-reference.md) | [14 Known issues & improvements](doc/14-known-issues-and-improvements.md) | [15 REST API](doc/15-rest-api.md) |
| [17 Roadmap](doc/17-roadmap.md) | [26 Storage migration](doc/26-storage-postfork.md) | |

---

## Roadmap

Detailed plan: [`doc/17-roadmap.md`](doc/17-roadmap.md). Database deep-dive: [`doc/05`](doc/05-database-and-ledger.md).

**✅ Done**
- **Frozen consensus boundary** — signing-buffer and block-hash byte forms extracted into
  `bismuth_serialize.py` and characterization-locked, so storage/transport can change without touching
  consensus.
- **LMDB-only ledger** — one LMDB environment holds the chain, the difficulty record and every index
  (signature, address history, balances, content txids); a block commits — and a reorg rolls back — in one
  atomic transaction. LMDB end to end.
- **Integer atomic-unit storage** — exact integer amounts behind the frozen boundary, replay-verified
  (every block hash byte-identical), **live on regnet** behind `ledger_integer_amounts` (default off).
- **Modern HTTP layer** — read-only REST API; capability discovery (reachable = capable); parallel,
  gzip/br-compressed block fetch client (`rest_client.py`); `mainnet0023` capability signal.

- **The `hf2` hard fork, built and signal-gated** ([`doc/18`](doc/18-hardfork-hf2.md)) — binary/integer
  serialization, content-hash BLAKE2b txid (every scheme signs it), coinbase compaction,
  coinbase maturity, a new difficulty retarget and the blake2b Heavy3 PoW; activates when miners signal `hf2`.
- **REST sync** — `api_sync` reconstructs a peer's chain over the HTTP API alone (default off until
  mainnet peers serve REST).

**🗺️ Next**
- **GPU-miner blake2b host path** — the operational gate before hf2 is signalled on mainnet.
- **Deprecate the blocking socket protocol** in favour of the HTTP API for node-to-node traffic.
- **Repository reorganization** — group modules, retire dead files.

---

## Building the release archives

```bash
pip3 install -r requirements-node.txt pyinstaller
python3 build.py                                     # dist/bismuth-node-<version>-<os>-<arch>.*
python3 tests/packaged_smoke.py dist/bismuth-node-*.tar.gz
```

Pushing a tag builds and tests all three systems and attaches the archives to the release
(`.github/workflows/release.yml`).

## Changes in 4.7.0.5

- A node that follows the chain over REST (`api_sync`) no longer stops at an ordinary one-block fork.
- Downloads for Windows, Linux and macOS, with the token plugin included.
- From hf2 every signature scheme signs the transaction id. Third-party wallets need this change before hf2.
- The post-hf2 difficulty rule is steadier and cannot be moved with false timestamps.
- A full mempool keeps the transactions that pay most per byte.
- The token index builds in the background.

All changes: [RELEASE_NOTES.md](RELEASE_NOTES.md).

---

## Community & links

- **Website:** https://bismuth.cz · https://bismuth.world · **Explorers:** https://explorer.bismuth.cz · https://bismuth.im
- **Wallets:** [download from bismuth.cz](https://bismuth.cz) ·
  [BIS Paper Wallet](https://github.com/AngainorDev/BIS-Paper) ·
  [Android](https://github.com/redDwarf03/my_bismuth_wallet)
- **Markets:** wrapped BIS (wBIS) pools on [Uniswap V2 / Ethereum](https://etherscan.io/address/0xf4f82f8d84c529987201609cecee8ab136a50c8c) ·
  [PancakeSwap V2 / BNB Chain](https://bscscan.com/address/0x731b8244f818fd488d9dc516edd976a96459ae59)
  (the node reads price + liquidity from them on-chain: `/api/stats/market`) ·
  [CoinMarketCap](https://coinmarketcap.com/currencies/bismuth/)
- **Social:** [Discord](https://discord.gg/dKVZd4z) · [Reddit](https://www.reddit.com/r/cryptobismuth) ·
  [Telegram](https://t.me/cryptobismuth)
- **Source:** https://github.com/hclivess/Bismuth

## License

GNU General Public License — see [LICENSE](LICENSE).
