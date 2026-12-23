# 06 — Networking & wire protocol

A fully custom, thread-per-connection P2P system over raw TCP. No external P2P framework.

## Wire protocol (`connections.py`)

Every message is **a 10-byte ASCII length header (zero-padded, big) + a JSON payload (UTF-8)**:

```
send(sdef, data):  header = str(len(json)).zfill(10);  sendall(header + json)
```

- `SLEN = 10`, `LTIMEOUT = 45 s`. Reads are chunked at 8192 bytes.
- `receive()` has two implementations chosen at import time: Linux uses `select.poll`, others use
  `select.select`. A logical timeout returns the sentinel `"*"`.
- Payloads are any JSON value; commands themselves are sent as JSON strings (`"version"`, `"sync"`…).
- A batch of blocks or transactions may be up to 100 MB (`MAX_PAYLOAD`); every other message the node reads as a
  server (commands, heights, hashes) up to 1 MB (`MAX_SMALL`).
- Every message has a total deadline (`message_deadline`): a grace period plus its size at 16 kB/s, so a peer
  that stalls or drips bytes cannot hold a thread.

`rpcconnections.py` provides a stateful, auto-reconnecting, thread-safe `Connection` class for
*clients* (wallets/scripts), speaking the same framing. It is not used by the node itself.

## Handshake (outbound `worker()` → peer)

1. `send "version"`, then `send node.version` → expect `"ok"`.
2. `send "getversion"` → receive peer version; reject if not in `node.version_allow`.
3. `send "hello"` → peer begins sending sync commands.

The inbound side refuses the commands that make it sync, reorganise or exchange peers and mempools
(`node.HANDSHAKE_COMMANDS`) until the connection has sent `version`; whitelisted addresses are exempt.

## Command catalog (P2P / sync)

| Command | Meaning |
|---|---|
| `version` / `getversion` | protocol version exchange |
| `hello` | sends peer list, then `sync` |
| `sendsync` / `sync` | drive the next sync round |
| `blockheight` | exchange block heights; decide who is ahead |
| `blocksfnd` / `blockscf` / `blocksrj` | "I have blocks" / "send them" / "rejected". Accepted from any peer that is ahead of us and was told our tip hash; the blocks are dropped if our tip moved meanwhile |
| `blocknf` / `blocknfhb` | "your hash not found" (fork signal); `hb` variant = legacy wire value, handled identically |
| `nonewblk` | tips match → exchange mempool |
| `mempool` | followed by the sender's mempool transactions |
| `block` | a freshly mined block (miner → node; mainnet requires ≥5 connections and a tip within 3 blocks of the reputation-weighted one) |

`worker()` lives in `worker.py` (the inbound dispatcher is `node.py`'s `handle()`). Lifecycle:
pre-checks (`IS_STOPPING`, ban, plugin filter) → connect (SOCKS5 via Tor if `tor=True`) → handshake →
open a `DbHandler` → receive loop (dispatch the commands above; call `digest_block()` on confirmed
blocks; cap at 3 concurrent syncers — `len(node.syncing) >= 3`) → on exception, close DB/socket and
remove from the pool. There is no in-worker reconnect; `client_loop()` respawns workers every 30 s
subject to a per-peer **capped** retry backoff (`add_try` in `peers_pool.py`): `30 s → 1 m → 2 m →
5 m` (the old `30 s→5 m→15 m→30 m` schedule stalled a catching-up node for many minutes when only a
handful of peers were live).

## `ConnectionManager` (`connectionmanager.py`)

A 30 s loop: periodically purge the mempool, run `peers.client_loop()` (the only place outbound
workers are spawned — skipped on regnet), log thread/sync/peer/mempool status, and fire the `status`
plugin hook with a dict (`blocks`, `connections`, `difficulty`, `consensus`, `uptime`, …).

## `Peers` (`peershandler.py`)

Thread-safe registry of known and connected peers. The class is now composed from mixins
(`Peers(PeersStorageMixin, PeersPoolMixin, PeersConsensusMixin, PeersAccessMixin,
PeersReputationMixin)`); the files `peers_storage.py` / `peers_pool.py` / `peers_consensus.py` /
`peers_access.py` / `peers_reputation.py` hold the respective method groups. Notable state:
`peer_dict` (`{ip: port}`), `connection_pool` (+ a mirror set `_connection_pool_set`),
`peer_opinion_dict` (`{ip: height}`) → `consensus` / `consensus_percentage`, `banlist` /
`whitelist`, `tried` (retry backoff), `_warning_counts`, and `_reputation` (`{ip: score}`).

- **Files** are single-line JSON `{ip: port}`: `peers.txt` (mainnet), `peers_test.txt` (testnet),
  `peers_reg.txt` (regnet, `{}`), plus `suggested_peers*.txt`. Writes are atomic (`.tmp` + move).
- **Bans**: `warning(ip, reason, count)` accumulates points; at `ban_threshold` the peer is banned.
  Warning sources: forked (+1 outbound / +2 inbound), rollback (+2, `fork_resolution = "legacy"` only). Two
  conditions auto-reset the banlist when the pool is small (`peershandler.py`): (a) when the
  outbound `pool_size < nodes_ban_reset` (and the node has been up >15 s), and (b) when the banlist is
  at least `nodes_ban_reset` long *and* as long as the pool, rate-limited to once per 600 s. (A third,
  separate `pool_size < 10` check resets only the `tried`/retry history, not the banlist.)
- **Limits**: at most 2 connections per IP C-class (`peers_pool.py`); inbound connections are accepted
  only while the peer threads, inbound and outbound, fill at most 2/3 of `thread_limit` and the address has at most
  10 of them (`INBOUND_PER_IP`; the local Tor daemon is exempt). Whitelisted peers always get in.
- **`is_allowed(ip, command)`** (`peers_access.py`): `stop`/`addpeers` only from `127.0.0.1`;
  `portget` always; `block` always for whitelisted peers; otherwise allowed if `ip in config.allowed`
  or `"any" in config.allowed`.

## Peer reputation & reputation-weighted consensus (`peers_reputation.py`)

The flat 1-peer-1-vote `most_common` height is hardened with a per-peer **reputation score** (the
`PeersReputationMixin`, state `_reputation`), bounded to `[REP_MIN=-100, REP_MAX=100]`:

- `penalize(ip, points, reason)` lowers a peer's score (`PENALTY_INVALID_BLOCK=40`,
  `PENALTY_TIMEOUT=5`); at/under `REP_BAN_BELOW=-50` the peer is banned.
  `reward(ip)` raises it (`REWARD_VALID_BLOCK=5`). Both are **whitelist-immune** and bounded, so they
  can never isolate the node. Scores are the node's *own* observations — a peer cannot inflate its own.
- Wired in: `digest.py` rewards a peer that delivers a valid block and penalizes one whose block fails
  validation, unless the failure was ours (a full disk, an unknown fork height) or the block was merely late. A claimed tip far above the others is not punished by itself, because the sender may simply be
  ahead: `fork_resolution` checks that the peer really has the blocks, and the digester that they are valid.
- **Reputation-weighted tip**: `consensus_reputation_weighted` is the median of the `peer_opinion_dict` heights,
  weighted by `reputation_weight(ip)` (≥1 per peer): raising it takes more than half of the weight. It decides
  whether we are synced enough to take a mined block. It does not decide whom to sync from: any peer ahead
  of us may serve, because waiting for the highest claim would let one liar stop the sync, and every block is
  validated anyway. A peer's height is forgotten when the connection that reported it last closes. `reputable_count` (peers with a positive score) gates deep auto-recovery rollbacks
  so a fresh sybil flood cannot force a reorg.

## Graceful shutdown

Every loop (worker, ConnectionManager, miner, main) honours the `node.IS_STOPPING` flag. It is raised
two ways: the localhost/whitelisted **`stop` socket command** (see [08](08-api-and-commands.md)), and a
**`SIGTERM`/`SIGINT` handler** installed in `node.py` (`_graceful_stop` → `IS_STOPPING = True`). On
either, the main loop waits for `db_lock` to free (so an in-flight block finishes its LMDB commit),
closes Heavy3, and exits. Even a hard kill cannot split state: every block commit is one LMDB
transaction, so the ledger reopens at a clean block boundary.
