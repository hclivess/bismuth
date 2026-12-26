# 15 — Modern REST API (parallel, opt-in)

The node can expose a modern HTTP/JSON REST API **in addition to** the legacy length-prefixed-JSON
socket protocol ([06](06-networking-protocol.md)). The two run side by side: existing peers and
wallets keep using the socket protocol unchanged, while new clients can use the REST API.

The key difference is the concurrency model. The legacy protocol is a **serial pipeline** — a client
opens a socket and exchanges framed messages one after another on that single connection. The REST
API uses a `ThreadingHTTPServer`: **each HTTP request is handled concurrently in its own thread**,
with its own short-lived DB handler, so many clients can query in parallel without head-of-line
blocking.

Implementation: `rest_api.py` (`BismuthRESTServer`, a daemon thread). It is started from `node.py`
startup unless disabled.

## Enabling it

It is **enabled by default** (`rest_api` defaults to `True` in `options.py`), so a node with no REST
config serves the read-only API on port 5659. To move the port or opt out, set it in `config.toml`
(or `config_custom.toml`):

```toml
rest_api = true         # default; set false to disable the API entirely
rest_api_port = 5659    # optional; default 5659
```

**Reads** (GET) never affect consensus. **Transaction
submission** (`POST /api/transaction`) is now implemented as the post-hardfork transport that moves
submission off the socket protocol onto the API — it is gated by a separate `rest_api_write=True`
flag (off by default) so a read-only node stays read-only until an operator opts in. A submitted tx
goes through the **same `mempool.merge` validation** the socket `mpinsert` uses (signature, balance,
duplicate, format), so the endpoint is a new transport, not a new consensus rule or a bypass.

## Endpoints (v1)

| Method & path | Returns |
|---|---|
| `GET /api` | API index (name, version, endpoint list) |
| `GET /api/status` | node status: protocol, version, blocks, last hash, difficulty, connections, consensus, uptime |
| `GET /api/difficulty` | the current difficulty tuple as a named object |
| `GET /api/block/height/{n}` | `{block_height, transactions[]}` |
| `GET /api/block/hash/{hash}` | `{block_hash, block_height, transactions[]}` |
| `GET /api/blocks/since/{h}?limit=N` | positive-height blocks after `h` (`limit` ≤ 1000, about 8 MB) — for parallel sync |
| `GET /api/blocks/range/{start}/{end}` | blocks in `[start, end]` (at most 1000 blocks or about 8 MB) — for parallel sync. `end` in the answer is the last height covered; ask again from `end + 1` |
| `GET /api/balance/{address}` | `{address, balance}` (O(1) from the ledger's `bal` index, `BlockStore.balance`) |
| `GET /api/transaction/{txid}` | a transaction, **shape-dispatched** by the id: a 64-char lowercase-hex id resolves the post-fork content-hash txid with one read of the ledger's `txid` index; anything else matches by legacy signature prefix (index range read) |
| `GET /api/address/{address}/transactions?limit=N&offset=M` | txs of an address, newest first (`limit` ≤ 500; `offset` skips the first M, so a client can page through the whole history) |
| `GET /api/mempool` | `{count, transactions[]}` of pending txs |
| `GET /api/peers` | `{count, peers}` of known peers |
| `GET /api/headers/range/{start}/{end}` | block headers in `[start, end]` (lightweight headers-first sync) |
| `GET /api/nodes` | known nodes with reachable-API status + reputation (explorer node browser); deduplicated to one row per host (the connection set is normalized to bare host so a connected peer isn't listed twice) |
| `GET /api/capabilities` | peer-sync capability descriptor: `version`, `node_version`, `rest_api`/`rest_port`, `compress` (transport codecs), `blocks`, `rest_api_write`, `testnet`/`regnet` — reachability of this endpoint is itself the REST-capable test |
| `GET /api/fork` | hf2 readiness: signalling %, lock-in state, activation height |
| `GET /api/fee` | current fee params: `base_fee` (demand-responsive post-fork), target/window; plus `next_height`, `fork_height`, `size_unit`, `size_divisor`, `free_operation_bytes`, `max_tx_bytes` for computing the exact fee |
| `GET /api/snapshot/info` | snapshot manifest — DB-direct: `{available, db_direct, format:"lmdb", height, tip_hash}`, read O(1) from the live LMDB ledger (doc/43) |
| `GET /api/snapshot` | streams a whole-chain snapshot **generated on demand** from the live LMDB ledger (`env.copyfd`, consistent + compacted, no pre-built file; limits below). Headers carry `X-Bismuth-Snapshot-{Height,Format,Tip-Hash}`; no `Content-Length` (compacted on the fly) so the body ends at connection close (doc/43) |
| `GET /api/supply` | circulating BIS supply (background-computed; returns `"computing"` until the first scan finishes) |
| `GET /api/tokens` | issued tokens (from the token index) |
| `GET /api/token/{name}` | a token's supply + holders |
| `GET /api/token/tx/{address}?limit=N` | token transfers (sent or received) for an address, newest first; each a dict `{token, block_height, timestamp, sender, recipient, amount, signature}` (from the `tokens_aliases` plugin's LMDB token index) |
| `GET /api/alias/{name}` | resolve an alias to its owner address: `{alias, address}` (`address` null if unclaimed/free) |
| `GET /api/aliases/{address}` | all aliases owned by an address: `{address, count, aliases}` |
| `GET /api/proxy?target={url}` | same-origin relay to another node's read-only `/api` (lets the https explorer browse an http node despite the browser's mixed-content block); read-only, GET-only, `/api`-paths-only, SSRF-guarded (IP-pinned, no-redirect, port-allowlisted, JSON replies only, 20 s deadline, no relaying to `/api/proxy` or `/api/snapshot`, rate-limited); gated by `rest_api_proxy` (default on) |
| `POST /api/transaction` | submit a signed tx (gated by `rest_api_write`; aliases: `POST /api/sendtx`, `POST /api/mempool`). Returns `{submitted, accepted, txids, result}`: `200` means the node looked at it, `accepted` counts the txs the mempool admitted and `result` holds its messages. `txids` echoes each canonical id (post-fork the content-hash txid; pre-fork the legacy signature prefix)¹ |
| `POST /api/block` | submit a mined block, body `{"block": [[tx, …, coinbase]]}` (gated by `rest_api_write`). `{accepted: true, block_height, block_hash}` or `{accepted: false, reason}`; the reason `node is digesting another block; retry` means it was not examined |
| `GET /api/pubkey/{address}` | whether the address's public key is registered, so a post-fork tx may omit it (doc/40) |
| `GET /api/stats/summary` | network dashboard: height, difficulty, recent avg block time, peers, consensus, mempool, token count (`rest_stats.network_summary`) |
| `GET /api/stats/monthly` | per-month series in one cached scan: tx count, value transferred, fees, coin emission, cumulative `issued` (block-reward issuance, NOT exact circulating supply), and active (distinct-sender) addresses (`rest_stats.monthly`) |
| `GET /api/stats/tx_per_month` | transactions-per-month histogram — served from the `monthly` cache; returns `status:"computing"` until the first scan finishes (`rest_stats.tx_per_month`) |
| `GET /api/stats/new_addresses` | newly-created addresses per month (first positive-height receive); background-cached, incremental per-recipient first-seen test (`rest_stats.new_addresses`) |
| `GET /api/stats/rich_list` | top addresses by balance (the ledger's `bal` entries, the same values consensus reads); `?top=N` (≤500); background-cached, incremental over touched addresses (`rest_stats.rich_list`) |
| `GET /api/stats/top_miners` | mining distribution: blocks + reward + share% per coinbase recipient; `?top=N`; background-cached, additive (`rest_stats.top_miners`) |
| `GET /api/stats/largest_txs` | largest transactions by amount; `?top=N` (≤100); background-cached, incremental top-K merge (`rest_stats.largest_txs`) |
| `GET /api/stats/market` | wBIS market data read **on-chain** from the wrapped-BIS AMM pools — Uniswap V2 (Ethereum, wBIS/WETH priced via USDC/WETH) and PancakeSwap V2 (BNB Chain, wBIS/WBNB priced via USDT/WBNB) over public JSON-RPC: `price_usd` (liquidity-weighted), `liquidity_usd`, `market_cap_usd` (× circulating supply), `circulating_supply`, `source`, and per-pool `pools[]` (`dex`, `price_usd`, `liquidity_usd`). Server-side TTL-cached (5 min); gated by `rest_api_market`, default on (`rest_stats.market`) |
| `GET /api/stats/difficulty` | difficulty time-series sampled from the ledger's per-block difficulty index (~180 points, cheap — no full scan) (`rest_stats.difficulty_series`) |
| `GET /api/stats/geo` | geolocated peers for the explorer world map (best-effort ip-api.com batch lookup, cached with a TTL; gated by `rest_api_geo`, default on) (`rest_stats.geo_nodes`) |

All heavy `/api/stats` aggregates (`monthly`, `new_addresses`, `rich_list`, `top_miners`, `largest_txs`) are full-ledger scans run **once** in a background daemon thread, persisted to a small JSON cache beside the ledger, then topped up incrementally as the tip advances. They share **one** lock, so a cold stats-page load can never fire several multi-GB scans at once — they run strictly one at a time and warm over a few page loads. The explorer's Stats page renders them as inline-SVG charts + tables over an equirectangular world map (`web/explorer`), zero external JS.

Responses are JSON with appropriate status codes (`200`, `400` bad request, `403` forbidden, `404` not
found, `429` rate-limited, `500` server error, plus `502`/`503` from the relay) and
`Access-Control-Allow-Origin: *`. Transactions are formatted with `essentials.format_raw_tx` (the same
shape as the socket `*json` commands), so amounts/fields match the legacy JSON responses; synced amounts
go through `amounts.consensus_amount` (the exact, never-float value) so a REST-synced node derives the
same hashes as a socket-synced one.

¹ The post-fork txid is `bismuth_serialize.tx_id_v2` over the binary pre-image: the timestamp as integer
centiseconds and the amount as integer atomic units. `"1"` and `"1.00000000"` therefore give the same id, the one
the transaction has once mined.

Example:

```bash
curl http://127.0.0.1:5659/api/status
curl http://127.0.0.1:5659/api/block/height/1589600
curl http://127.0.0.1:5659/api/balance/4edadac9093d9326ee4b17f869b14f1a2534f96f9c5d7b48dc9acaed
```

## Browsing other nodes from the hosted explorer (mixed-content relay)

The explorer is served over **https** (explorer.bismuth.cz, nginx → node `127.0.0.1:5659`). When the
explorer's "connect node…" / "Nodes" browser points at a *peer* node — which speaks plain **http** on
`5659` — a browser refuses the cross-origin `fetch` (an https page may not load an http subresource:
*mixed content*). This is a browser policy, not a node problem; the peer's API is reachable (e.g. by
`curl`) the whole time.

`GET /api/proxy?target=<url>` solves it without weakening the browser rule. The explorer detects the
https→http case and routes the request through **its own** same-origin node (`/api/proxy`); that node
fetches the target's `/api` **server-side** (node→node http — no browser policy involved) and returns
the JSON. The browser only ever talks to its own https origin. The relay is locked down: GET only, the
target scheme must be http(s), the target path must be under `/api`, and the host must resolve to a
**public** address — loopback / private / link-local (incl. the `169.254.169.254` cloud-metadata IP) /
multicast / reserved / unspecified targets are refused (`403`) so the node can't be used as an SSRF
pivot. Disable entirely with `rest_api_proxy=False`. Upstream status codes propagate (a target `404`
returns `404`), and an unreachable target returns `502`.

The SSRF guard was hardened against the bypasses a basic public-address check still leaves open:

- **IP-pinned fetch (no DNS rebind).** The host is resolved **exactly once**; *every* returned address
  must be public, and the single validated IP is then **pinned** for the actual connection
  (`_proxy_guard_host` → `_proxy_fetch`). The guard's lookup and the connecting socket can no longer
  resolve to different addresses, closing the rebind TOCTOU. For https the TLS handshake still uses the
  hostname for SNI + cert validation while the socket connects to the pinned IP.
- **No redirects.** The relay refuses any `3xx` (`PROXY_MAX_REDIRECTS = 0`); a `Location` to an internal
  host would never be re-validated, so a redirect is treated as a `403` rather than followed.
- **Port allowlist.** The target port must be one of `80, 443, 5658, 5659` (`PROXY_DEFAULT_PORTS`) plus
  any `rest_api_proxy_ports` set on the node, so the relay can't be turned into an arbitrary-port scanner /
  service oracle. A disallowed port is `403`. (`rest_api_proxy_ports` is not a config
  key; it is set programmatically.)
- **Rate limit + concurrency cap.** A coarse per-client-IP token bucket (`PROXY_RATE_MAX = 30` per
  `PROXY_RATE_WINDOW = 10`s → `429`) and a global in-flight cap (`PROXY_MAX_CONCURRENCY = 8`, a
  `BoundedSemaphore` → `503` when saturated) bound the amplification surface. Bodies are capped at
  `PROXY_MAX_BYTES` (8 MB → `502`).

```bash
# relay another node's status through this node (what the explorer does under the hood)
curl "http://127.0.0.1:5659/api/proxy?target=http%3A%2F%2F185.100.232.5%3A5659%2Fapi%2Fstatus"
```

## Transaction lookup

A 64-hex id is read directly from the ledger's `txid` index; anything else is a prefix search in the signature
index. Neither scans blocks, so there is no window or limit to pass. A legacy id is base64 and may contain `/`,
`+` or `=`: send it raw or percent-encoded, both resolve.

## Requests and errors

Path segments are percent-decoded. A malformed URL, a non-numeric height or a height out of range is `400`.
`OPTIONS` answers `204` with the CORS headers, so a browser page on another origin (the wallet) can `POST` JSON.

`GET /api/snapshot` streams at most 2 snapshots at a time and one per client IP; a request beyond that is `503`
with `snapshot_busy`. A transfer must average 1 MiB/s over the size of the store (10 minutes at least), after
which the connection is closed. The bootstrap client moves on to another peer in both cases.

## Behind a reverse proxy

The write gates, the snapshot limit and the relay's rate limit work per client IP. When the TCP peer is loopback
the node takes the client from `X-Real-IP` (else the last hop of `X-Forwarded-For`); from any other peer those
headers are ignored, so they cannot be forged. **The proxy must set the header**: without it every forwarded
request looks like `127.0.0.1`, which the node trusts. For nginx:

```nginx
location /api/ {
    limit_except GET { deny all; }               # a read-only site: also covers HEAD, refuses POST and OPTIONS
    proxy_set_header X-Real-IP $remote_addr;     # overwrites whatever the client sent
    proxy_pass http://127.0.0.1:5659;
}
```

Leave out `limit_except` only on a host that is meant to accept transactions over HTTPS.

## Tested

`tests/test_rest_api.py` runs against a regnet node (`rest_api=True`, port 3031) and exercises the core
read endpoints + 404 handling. The newer endpoints are covered by their feature tests:
`/api/fee` by `test_fee_dynamics`/`test_transactions`;
`/api/supply`, `/api/tokens`, `/api/nodes` by `test_explorer_endpoints`; `/api/stats/*` by
`test_stats_endpoints` (summary/tx_per_month/difficulty/geo shapes). The `/api/proxy` relay (happy
path + SSRF/scheme/path guards + the disabled state) is covered by the `proxy` tests in `test_rest_api`.

`POST /api/transaction` (the write path) is covered by `test_rest_api_write` — a signed tx submitted
over HTTP alone (no socket) moves funds; a malformed body is 400; an unsigned/garbage tx is accepted by
the endpoint but refused by mempool validation (never reaches a block).

## Roadmap

- **Writes** — ✅ `POST /api/transaction` (submit a signed tx) implemented, gated by `rest_api_write`,
  going through `mempool.merge`. Still to do: optional auth/rate-limit for public exposure, and migrating
  the demo relays + tooling off the socket `mpinsert` onto this endpoint (then the raw socket submit path
  can be retired).
- **Sync over REST** — ✅ read side added: `GET /api/blocks/since/{h}` and
  `GET /api/blocks/range/{start}/{end}` return positive-height blocks for **parallel** HTTP fetching
  (the serial socket sync stays for old peers). Still to do: a client-side parallel-fetch syncer.
- **Pagination & filtering**, OpenAPI/Swagger description, optional API keys / rate limiting.
