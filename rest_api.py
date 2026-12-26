"""
Modern, parallel REST/JSON API for Bismuth nodes.

This runs in its own ``ThreadingHTTPServer`` thread *alongside* — and is intended to eventually replace —
the legacy length-prefixed-JSON socket protocol, so existing peers and wallets keep working unchanged
during the transition. Unlike that protocol's serial request/response pipeline over a single socket,
every HTTP request here is served concurrently in its own thread, each with its own short-lived DB handler.

Enable it in config.toml:

    rest_api = true
    rest_api_port = 5659      # optional; defaults to 5659 (regnet/testnet pick their own in node.py)
    rest_api_write = true     # optional; enables POST /api/transaction (tx submission over REST)

READS (GET) are always available when ``rest_api`` is on and never affect consensus. WRITES — transaction
submission — are the post-hardfork transport that moves submission OFF the socket protocol onto the API,
so a wallet needs only HTTP. A submitted tx goes through the SAME ``mempool.merge`` validation the socket
``mpinsert`` uses (signature, balance, dup, format) — the REST endpoint is a new transport, NOT a new rule
or a consensus bypass. It is gated by ``rest_api_write`` (off by default) so a read-only node stays
read-only until an operator opts in.

Endpoints:
    GET  /api                                  - this index
    GET  /api/status                           - node status
    GET  /api/difficulty                       - current difficulty
    GET  /api/block/height/{n}                 - block at a height
    GET  /api/block/hash/{hash}                - block by hash
    GET  /api/balance/{address}                - address balance
    GET  /api/transaction/{txid}               - transaction by id (post-hf2 content txid, or the
                                                 legacy signature-prefix id)
    GET  /api/address/{address}/transactions   - recent txs for an address (?limit=N, max 500; ?offset=N)
    GET  /api/mempool                          - pending transactions
    GET  /api/fee                              - fee parameters of the next block
    GET  /api/peers                            - known peers
    GET  /api/snapshot[/info]                  - the live ledger as one LMDB image (needs snapshot_serve)
    POST /api/block                            - submit a mined block (needs rest_api_write)
    POST /api/transaction                      - submit a signed tx (needs rest_api_write); body:
                                                 {"transaction": [ts, address, recipient, amount,
                                                  signature, public_key, operation, openfield]}
"""
import http.client
import ipaddress
import json
import os
import re
import socket
import ssl
import threading
import time
from decimal import Decimal
from http.server import BaseHTTPRequestHandler
from urllib.parse import urlparse, urlsplit, unquote, parse_qs

import amounts
import api_common
import block_limits
import block_store
import dbhandler
import essentials
import mempool as mp
import snapshot_p2p
import transport
from quantizer import quantize_eight

__version__ = "0.1.0"

MEMPOOL_FIELDS = ("timestamp", "address", "recipient", "amount",
                  "signature", "public_key", "operation", "openfield")

PROXY_TIMEOUT = 10            # seconds to wait on the upstream node when relaying
PROXY_DEADLINE = 20           # seconds for one whole relayed exchange, however slowly the upstream sends
PROXY_MAX_TARGET = 2048       # characters in ?target=
# never relayed: a relay of a relay (two nodes could be made to call each other) and the multi-GB snapshot
PROXY_DENIED_ROUTES = ("proxy", "snapshot")
PROXY_MAX_BYTES = 8_000_000   # cap on a relayed response body (generous for any /api JSON page)
# Bismuth REST is conventionally :5659 (mainnet) / :5658 socket; 80/443 cover plain explorers. Restricting
# the relay to these (+ the node's own REST port) stops the proxy being used as an arbitrary-port scanner /
# response oracle (audit M-1) while keeping the real use case — browsing a peer node's :5659 /api — working.
PROXY_DEFAULT_PORTS = (80, 443, 5658, 5659)
PROXY_MAX_CONCURRENCY = 8     # in-flight relayed fetches, total (audit M-2: bound the amplification surface)
PROXY_RATE_MAX = 30          # per-client-IP relayed requests allowed per window (audit M-2)
PROXY_RATE_WINDOW = 10       # seconds
PROXY_MAX_REDIRECTS = 0      # the relay NEVER follows redirects (audit H-2): a 3xx to an internal host would
                            # bypass the SSRF guard, which only validates the initial target

# Bounded concurrency + a coarse per-IP token bucket for /api/proxy, shared across all handler threads.
MAX_TX_OFFSET = 1_000_000          # /api/address/{a}/transactions: rows a request may skip (an index walk)
MAX_HEIGHT = 2 ** 63 - 1
RANGE_BYTES = 8 * 1024 * 1024      # a block range answer ends after the block that fills this
ROW_BYTES = 400                    # the fixed-size fields of one row
_PROXY_SEM = threading.BoundedSemaphore(PROXY_MAX_CONCURRENCY)
_proxy_rl_lock = threading.Lock()
_proxy_rl = {}               # client_ip -> deque-ish list of recent request timestamps


# /api/snapshot: each stream reads the whole ledger and holds an LMDB read transaction (which stops page reuse)
# until it ends, so only a few run at once, one per client, and a client slower than snapshot_p2p.MIN_RATE is cut off.
SNAPSHOT_MAX_STREAMS = 2
SNAPSHOT_MIN_DEADLINE = 600       # seconds any stream gets, however small the ledger
_SNAPSHOT_SEM = threading.BoundedSemaphore(SNAPSHOT_MAX_STREAMS)
_snapshot_lock = threading.Lock()
_snapshot_ips = set()


def _snapshot_deadline(store):
    try:
        size = os.path.getsize(os.path.join(store.path, "data.mdb"))
    except (OSError, AttributeError, TypeError):
        size = 0
    return max(SNAPSHOT_MIN_DEADLINE, size / snapshot_p2p.MIN_RATE)


def _shutdown_socket(sock):
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


def _proxy_rate_ok(ip):
    """Coarse per-IP rate limit for the relay: at most PROXY_RATE_MAX requests per PROXY_RATE_WINDOW
    seconds. Keeps a bounded timestamp list per active IP and prunes stale ones opportunistically."""
    now = time.time()
    cutoff = now - PROXY_RATE_WINDOW
    with _proxy_rl_lock:
        q = _proxy_rl.get(ip)
        if q is None:
            q = []
            _proxy_rl[ip] = q
        while q and q[0] < cutoff:
            q.pop(0)
        if len(q) >= PROXY_RATE_MAX:
            return False
        q.append(now)
        if len(_proxy_rl) > 4096:                       # don't let the table grow unbounded
            for k in [k for k, v in _proxy_rl.items() if not v or v[-1] < cutoff]:
                _proxy_rl.pop(k, None)
        return True


class _NotFound(Exception):
    pass


class _BadRequest(Exception):
    pass


class _Forbidden(Exception):
    pass


_PROXY_HOST = re.compile(r"[A-Za-z0-9._-]{1,253}|[0-9A-Fa-f:.]{2,45}")   # a DNS name / IPv4, or an IPv6 literal


def _proxy_target(target):
    """Parse and vet a relay target: ``(scheme, host, port, path?query)``. The text goes into an outgoing request
    line, so only plain URL characters pass (no CR/LF, spaces or backslashes); no credentials; the path has to
    stay under /api when a front proxy decodes and normalises it."""
    if not target:
        raise _BadRequest("proxy requires ?target=<node /api url>")
    if len(target) > PROXY_MAX_TARGET:
        raise _BadRequest("proxy target too long")
    if not all("!" <= c <= "~" and c != "\\" for c in target):
        raise _BadRequest("proxy target contains characters that are not valid in a URL")
    try:
        u = urlsplit(target)
        host, port = u.hostname, u.port
    except ValueError:
        raise _BadRequest("proxy target is not a valid URL")
    if u.scheme not in ("http", "https"):
        raise _BadRequest("proxy target must be an http(s) URL")
    if not host:
        raise _BadRequest("proxy target has no host")
    if "@" in u.netloc or not _PROXY_HOST.fullmatch(host):
        raise _BadRequest("proxy target host is not valid")
    path = u.path
    while "%" in path and unquote(path) != path:
        path = unquote(path)
    segments = path.replace("\\", "/").split("/")
    if not (u.path == "/api" or u.path.startswith("/api/")) or "." in segments or ".." in segments:
        raise _Forbidden("proxy only relays /api paths")  # never an arbitrary-URL fetcher
    route = [p for p in segments if p][1:2]
    if route and route[0].lower() in PROXY_DENIED_ROUTES:
        raise _Forbidden("proxy does not relay /api/%s" % route[0].lower())
    if port is None:
        port = 443 if u.scheme == "https" else 80
    return u.scheme, host, port, u.path + (("?" + u.query) if u.query else "")


# --- circulating-supply cache persistence -------------------------------------------------------
# Circulating supply = SUM(reward) - SUM(fee) over the whole chain. The cold figure is read from the
# ledger's maintained per-address balance parts (one pass over the balance table, no block scan), then
# memoized on node._supply_cache and topped up incrementally over just the new blocks as the tip advances.
# The cache is mirrored to a small JSON file next to the ledger so a restart reloads it and only the cheap
# incremental top-up runs. Amounts are integer atomic units throughout (storage-mode agnostic).

SUPPLY_CACHE_BASIS = "units-v3"   # cache files from an older basis are ignored and recomputed


def _ledger_file(node):
    path = getattr(node, "ledger_path", None)
    if not path:
        path = getattr(getattr(node, "ledger", None), "path", None)
    return path


def supply_cache_path(node):
    """Path of the on-disk supply cache, alongside the ledger and NAMESPACED BY LEDGER FILENAME
    (e.g. static/supply_cache-ledger.db.json). Mainnet and regnet share one static/ directory, so a
    shared filename would let regnet test runs overwrite the mainnet cache; the namespacing makes the
    isolation structural, like fork.lockin_path."""
    ledger_path = _ledger_file(node)
    if not ledger_path:
        return None
    ledger_path = str(ledger_path).rstrip("/")
    base = os.path.basename(ledger_path) or "ledger"
    return os.path.join(os.path.dirname(ledger_path) or ".", "supply_cache-%s.json" % base)


def load_supply_cache(node, intmode):
    """Load the persisted supply cache into node._supply_cache when present, well-formed, and matching
    the node's current storage mode and cache basis. Returns the loaded dict (also set on the node) or
    None. Any missing/corrupt/empty/mismatched file is ignored so the caller falls back to a fresh compute."""
    path = supply_cache_path(node)
    if not path or not os.path.exists(path):
        return None
    try:
        with open(path, "r") as f:
            raw = json.load(f)
        if raw.get("basis") != SUPPLY_CACHE_BASIS:
            return None  # built from another source/basis: recompute
        if bool(raw.get("intmode")) != bool(intmode):
            return None  # storage-mode cutover
        cache = {"height": int(raw["height"]),
                 "circ": Decimal(str(raw["circ"])),  # string -> Decimal, no float drift
                 "intmode": bool(raw["intmode"])}
        if raw.get("hash"):
            cache["hash"] = str(raw["hash"])
    except Exception as e:
        try:
            node.logger.app_log.warning("supply cache load failed ({}): {}".format(path, e))
        except Exception:
            pass
        return None
    node._supply_cache = cache
    return cache


def save_supply_cache(node, cache):
    """Persist the supply cache to disk (circ as a decimal string). Best-effort; failures are logged
    but never raised, so reporting never disturbs node operation. Written atomically via a temp file."""
    path = supply_cache_path(node)
    if not path:
        return
    try:
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            raw = {"height": int(cache["height"]),
                   "circ": str(cache["circ"]),
                   "intmode": bool(cache["intmode"]),
                   "basis": SUPPLY_CACHE_BASIS}
            if cache.get("hash"):
                raw["hash"] = cache["hash"]
            json.dump(raw, f)
        os.replace(tmp, path)
    except Exception as e:
        try:
            node.logger.app_log.warning("supply cache save failed ({}): {}".format(path, e))
        except Exception:
            pass


def supply_units_total(store):
    """(tip, its block hash, SUM(reward) - SUM(fee) in units) over the whole chain, from the per-address
    balance parts (every reward is credited to its recipient and every fee debited from its sender). The tip is
    re-read around the pass so the figure is pinned to one block; it raises when the tip never holds still."""
    for _ in range(5):
        tip = int(store.tip() or 0)
        tip_hash = store.block_hash(tip)
        total = 0
        for _a, (_credit, reward, _debit, fee) in store.iter_balances():
            total += reward - fee
        if int(store.tip() or 0) == tip and store.block_hash(tip) == tip_hash:
            return tip, tip_hash, total
    raise RuntimeError("the tip moved during every pass")


def supply_on_chain(node, cache):
    """Is the block the cached figure was taken at still on the chain? A reorg replaces it (or removes it),
    and with it rewards and fees the figure counts."""
    return not cache.get("hash") or node.ledger.block_hash(cache["height"]) == cache["hash"]


def supply_units_range(store, lo, hi):
    """SUM(reward) - SUM(fee) in units over blocks (lo, hi]."""
    total = 0
    for _h, rows in store.blocks_in_range(int(lo) + 1, int(hi)):
        for r in rows:
            total += block_store.units(r[block_store.REWARD]) - block_store.units(r[block_store.FEE])
    return total


def start_supply_compute(node, height=None, intmode=None):
    """Compute the cold supply figure in a daemon thread (so it never blocks a request), store the result
    on node._supply_cache, and persist it to disk so future restarts skip it. Idempotent: a no-op while a
    compute is already in flight. Called on demand by /api/supply and once proactively at REST-server
    start so the first-ever compute (no cache file yet) runs ahead of demand."""
    if getattr(node, "_supply_computing", False):
        return
    if intmode is None:
        intmode = bool(getattr(node, "ledger_integer_amounts", False))
    node._supply_computing = True

    def work():
        try:
            tip, tip_hash, units = supply_units_total(node.ledger)
            node._supply_cache = {"height": tip, "hash": tip_hash, "circ": amounts.to_decimal(units),
                                  "intmode": intmode}
            save_supply_cache(node, node._supply_cache)  # persist so a restart skips the compute
        except Exception as e:
            node.logger.app_log.warning("supply compute failed: {}".format(e))
        finally:
            node._supply_computing = False

    threading.Thread(target=work, daemon=True).start()


def _coinbase_signals(height, rows, fork_height):
    """Does the coinbase (the block's last row) at ``height`` carry the hf2 readiness signal? doc/41: the
    signal moved coinbase slots at activation. BELOW fork_height it rides in the openfield (legacy; the
    nonce/root hex there can't false-match 'hf2'); AT/AFTER fork_height the coinbase openfield is free miner
    data and the signal rides in the freed public_key slot (the "hf2" readiness marker) — so match per-era to avoid
    both misses (post-fork) and false hits. Pre-activation (fork_height None) every block is pre-fork ->
    openfield only."""
    import fork
    if not rows or height < 1:
        return False
    cb = rows[-1]
    if fork_height is not None and height >= int(fork_height):
        return fork.FORK2_SIGNAL in str(cb[block_store.PUB] or "")
    return fork.FORK2_SIGNAL in str(cb[block_store.OF] or "")


FORK_SCAN_CHUNK = 2000
FORK_REORG_BACKOFF = 1000
FORK_SYNC_SCAN_MAX = 20000   # chains up to this height build the signal set inline


def _fork_signal_scan(node, lo, hi, sigset):
    store = node.ledger
    fh = getattr(node, "fork_height", None)
    h = max(1, int(lo))
    while h <= hi:
        end = min(hi, h + FORK_SCAN_CHUNK - 1)
        for height, rows in list(store.blocks_in_range(h, end)):
            if _coinbase_signals(height, rows, fh):
                sigset.add(height)
        h = end + 1


def _fork_signal_set(node, tip):
    """The set of heights <= ``tip`` whose coinbase signals hf2, or None while the one-time cold scan runs
    in the background. Kept on the node as {"height", "hash", "fork_height", "set"} and advanced over only
    the new blocks. A reorg below the cached height (its block hash changed) re-derives the recent tail; a
    fork-height change rebuilds."""
    store = node.ledger
    fh = getattr(node, "fork_height", None)
    st = getattr(node, "_rest_fork_sigs", None)
    if st is not None and st["fork_height"] == fh:
        ch = st["height"]
        if ch > tip or store.block_hash(ch) != st["hash"]:
            # reorg / rollback under the cached height: re-derive the last FORK_REORG_BACKOFF blocks (far
            # deeper than any rollback the node accepts) from the current chain
            ch = max(0, min(ch, tip) - FORK_REORG_BACKOFF)
            st = {"height": ch, "hash": store.block_hash(ch), "fork_height": fh,
                  "set": {x for x in st["set"] if x <= ch}}
        if tip > ch:
            sigs = set(st["set"])
            _fork_signal_scan(node, ch + 1, tip, sigs)
            st = {"height": tip, "hash": store.block_hash(tip), "fork_height": fh, "set": sigs}
        node._rest_fork_sigs = st
        return st["set"]
    if tip <= FORK_SYNC_SCAN_MAX:
        # a short chain (regnet / tests): build inline, it is a few thousand block reads at most
        sigs = set()
        _fork_signal_scan(node, 1, tip, sigs)
        node._rest_fork_sigs = {"height": tip, "hash": store.block_hash(tip), "fork_height": fh, "set": sigs}
        return sigs
    if not getattr(node, "_rest_fork_computing", False):
        node._rest_fork_computing = True

        def work():
            try:
                sigs = set()
                _fork_signal_scan(node, 1, tip, sigs)
                node._rest_fork_sigs = {"height": tip, "hash": store.block_hash(tip), "fork_height": fh,
                                        "set": sigs}
            except Exception as e:
                try:
                    node.logger.app_log.warning("fork signal scan failed: {}".format(e))
                except Exception:
                    pass
            finally:
                node._rest_fork_computing = False

        threading.Thread(target=work, daemon=True).start()
    return None


def _make_handler(node):
    """Build a request-handler class bound to the running ``node`` instance."""

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = api_common.HANDLER_TIMEOUT   # per-socket-op idle timeout: drops slowloris / dead clients

        def log_message(self, *args):  # silence the default stderr access log
            return

        def _write(self, code, payload):
            # A bytes payload is a pre-encoded BINARY body (e.g. the compact sync_codec sync format) sent
            # as application/octet-stream; anything else is JSON. Both still get HTTP gzip negotiation.
            if isinstance(payload, (bytes, bytearray)):
                body = bytes(payload)
                ctype = "application/octet-stream"
            else:
                body = json.dumps(payload).encode("utf-8")
                ctype = "application/json"
            # Transport compression at the HTTP layer (standard Content-Encoding) — this is where
            # bandwidth savings for parallel block fetching live, not in the legacy socket protocol.
            http_enc, codec = self._negotiate_encoding()
            if codec:
                body = transport.compress(codec, body)
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            if http_enc:
                self.send_header("Content-Encoding", http_enc)
                self.send_header("Vary", "Accept-Encoding")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(body)

        def _negotiate_encoding(self):
            """Pick an HTTP Content-Encoding. An explicit ?compress= override wins (none/identity =>
            plaintext, the documented way to read the raw API; gzip|br => force that codec); otherwise
            fall back to the request's Accept-Encoding. Returns (http_name, transport_codec) or
            ("", None) for an uncompressed response."""
            override = getattr(self, "_compress_override", None)
            if override is not None:
                if override in ("", "none", "identity", "plain", "raw"):
                    return "", None
                forced = {"gzip": ("gzip", "gzip"), "br": ("br", "brotli"),
                          "brotli": ("br", "brotli")}.get(override)
                if forced and transport.is_supported(forced[1]):
                    return forced
                return "", None  # unknown/unsupported override -> safe plaintext
            accepted = {e.strip().split(";")[0]
                        for e in (self.headers.get("Accept-Encoding") or "").split(",")}
            for http_name, codec in (("br", "brotli"), ("gzip", "gzip")):  # preference order
                if http_name in accepted and transport.is_supported(codec):
                    return http_name, codec
            return "", None

        def _snapshot_info(self):
            # doc/43: DB-DIRECT (on-demand, no pre-built file) — a snapshot generated straight from the live
            # LMDB ledger (tip height + tip_hash, read O(1)). Gated by snapshot_serve.
            if not getattr(node, "snapshot_serve", False):
                raise _NotFound("snapshot serving disabled")
            info = snapshot_p2p.db_snapshot_info(node)
            return info if info is not None else {"available": False}

        def _send_snapshot(self):
            # doc/43: prefer DB-DIRECT streaming — env.copyfd writes a consistent, compacted MVCC image
            # straight to the socket: no pre-built tarball, no doubled ledger copy on disk, fully on-demand
            # and consistent even while the node writes.
            if not getattr(node, "snapshot_serve", False):
                raise _NotFound("snapshot serving disabled")
            info = snapshot_p2p.db_snapshot_info(node)
            if info is None:
                raise _NotFound("no snapshot available")
            ip = self._peer_ip()
            with _snapshot_lock:
                busy = ip in _snapshot_ips or not _SNAPSHOT_SEM.acquire(blocking=False)
                if not busy:
                    _snapshot_ips.add(ip)
            if busy:
                return self._write(503, {"error": "snapshot_busy",
                                         "detail": "snapshot streams at capacity (one per client); retry later"})
            watchdog = threading.Timer(_snapshot_deadline(node.ledger), _shutdown_socket, (self.connection,))
            watchdog.daemon = True
            self.close_connection = True
            try:
                watchdog.start()
                self._stream_snapshot(snapshot_p2p, info)
            except Exception as e:
                # the response has started: a second one would land inside the image, so just end it
                node.logger.app_log.warning("snapshot stream to {} ended early: {}".format(ip, e))
            finally:
                watchdog.cancel()
                with _snapshot_lock:
                    _snapshot_ips.discard(ip)
                _SNAPSHOT_SEM.release()

        def _stream_snapshot(self, snapshot_p2p, info):
            # Size is unknown ahead of time (compacted on the fly), so signal end-of-body by closing the
            # connection instead of a Content-Length. Flush the header bytes BEFORE copyfd, which writes
            # the raw fd and would otherwise race ahead of still-buffered headers.
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("X-Bismuth-Snapshot-Height", str(info["height"]))
            self.send_header("X-Bismuth-Snapshot-Format", "lmdb")
            self.send_header("X-Bismuth-Snapshot-Tip-Hash", str(info.get("tip_hash", "")))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.flush()
            # copyfd writes the raw fd, which must be BLOCKING (the handler timeout puts it in O_NONBLOCK);
            # a kernel send timeout still bounds a client that stops reading.
            api_common.blocking_send_timeout(self.connection)
            snapshot_p2p.stream_db_snapshot(node, self.wfile)

        def _parse_url(self):
            """(raw path, percent-decoded path segments, query) of the request line; the segments are split
            before they are decoded, so an encoded slash stays inside its segment."""
            self._compress_override = None
            try:
                parsed = urlparse(self.path)
                return parsed.path, [unquote(p) for p in parsed.path.split("/") if p], parse_qs(parsed.query)
            except ValueError as e:
                raise _BadRequest("bad url: %s" % e)

        def do_OPTIONS(self):
            """CORS preflight: a page on another origin (the browser wallet) POSTs application/json."""
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Access-Control-Max-Age", "86400")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self):
            # Explicit transport override (nado-style): ?compress=none forces plaintext (the documented
            # way to read the raw API), ?compress=gzip|br forces that codec; absent => gzip/br is the
            # default for any client that advertises Accept-Encoding (browsers, our rest_client).
            db = None
            try:
                path, parts, query = self._parse_url()
                self._compress_override = (query.get("compress") or [None])[0]
                # parts[0] must be "api"
                # Self-describing welcome page, served at both "/" and "/api".
                if not parts:
                    return self._write(200, self._index())
                if parts[0] != "api":
                    raise _NotFound("use /api")
                route = parts[1:]
                if not route:
                    return self._write(200, self._index())
                if route == ["status"]:
                    return self._write(200, self._status())
                if route == ["difficulty"]:
                    return self._write(200, self._difficulty())
                if route == ["snapshot", "info"]:
                    return self._write(200, self._snapshot_info())
                if route == ["snapshot"]:
                    return self._send_snapshot()
                if route == ["peers"]:
                    return self._write(200, self._peers())
                if route == ["nodes"]:
                    return self._write(200, self._nodes())
                if route == ["fee"]:
                    return self._write(200, self._fee())
                if route == ["capabilities"]:
                    return self._write(200, self._capabilities())
                if route == ["proxy"]:
                    # Same-origin relay (no DB): lets an HTTPS-hosted explorer browse an HTTP peer node
                    # without the browser's mixed-content block. Propagates the upstream status code.
                    status, payload = self._proxy(query)
                    return self._write(status, payload)

                db = self._db()
                if route == ["mempool"]:
                    return self._write(200, self._mempool())
                if route[:2] == ["block", "height"] and len(route) == 3:
                    return self._write(200, self._block_by_height(db, route[2]))
                if route[:2] == ["block", "hash"] and len(route) == 3:
                    return self._write(200, self._block_by_hash(db, route[2]))
                if route[:2] == ["blocks", "since"] and len(route) == 3:
                    return self._write(200, self._blocks_since(db, route[2], query))
                if route[:2] == ["blocks", "range"] and len(route) == 4:
                    return self._write(200, self._blocks_range(db, route[2], route[3], query))
                if route[:2] == ["headers", "range"] and len(route) == 4:
                    return self._write(200, self._headers_range(db, route[2], route[3]))
                if route[:1] == ["balance"] and len(route) == 2:
                    return self._write(200, self._balance(db, route[1]))
                if route[:1] == ["transaction"] and len(route) >= 2:
                    # a legacy id is a base64 signature prefix and may contain "/" or "//": take the raw tail
                    return self._write(200, self._transaction(db, unquote(path.split("/transaction/", 1)[-1]), query))
                if route[:1] == ["address"] and len(route) == 3 and route[2] == "transactions":
                    return self._write(200, self._address_txs(db, route[1], query))
                if route == ["fork"]:
                    return self._write(200, self._fork(db))
                if route[:1] == ["pubkey"] and len(route) == 2:
                    return self._write(200, self._pubkey(route[1]))
                if route == ["supply"]:
                    return self._write(200, self._supply(db))
                if route[:1] == ["stats"] and len(route) == 2:
                    return self._write(200, self._stats(db, route[1], query))
                if route == ["tokens"]:
                    return self._write(200, self._tokens(db))
                if route[:2] == ["token", "tx"] and len(route) == 3:
                    return self._write(200, self._token_tx(db, route[2], query))
                if route[:1] == ["token"] and len(route) == 2:
                    return self._write(200, self._token(db, route[1], query))
                if route[:1] == ["alias"] and len(route) == 2:
                    return self._write(200, self._alias_lookup(db, route[1]))
                if route[:1] == ["aliases"] and len(route) == 2:
                    return self._write(200, self._aliases_for_address(db, route[1]))
                raise _NotFound("unknown endpoint")
            except _NotFound as e:
                self._write(404, {"error": "not_found", "detail": str(e)})
            except _BadRequest as e:
                self._write(400, {"error": "bad_request", "detail": str(e)})
            except _Forbidden as e:
                self._write(403, {"error": "forbidden", "detail": str(e)})
            except Exception as e:
                self._write(500, {"error": "server_error", "detail": str(e)})
            finally:
                if db is not None:
                    try:
                        db.close()
                    except Exception:
                        pass

        def do_POST(self):
            """WRITE path. Post-hardfork, transaction submission moves OFF the legacy socket protocol onto
            the REST API; this is that endpoint. Disabled unless ``rest_api_write`` is set (the GET API
            stays consensus-neutral by default). A submitted tx goes through the SAME mempool.merge
            validation the socket ``mpinsert`` uses — the API is just the new transport, no new rules."""
            self._body_read = False
            db = None
            try:
                _path, parts, query = self._parse_url()
                self._compress_override = (query.get("compress") or [None])[0]
                if parts[:1] != ["api"]:
                    raise _NotFound("use /api")
                route = parts[1:]
                if route in (["transaction"], ["sendtx"], ["mempool"]):
                    if not getattr(node, "rest_api_write", False):
                        raise _Forbidden("transaction submission is disabled; start the node with rest_api_write=True")
                    self._guard(api_common.check_tx_submit)        # access gate BEFORE reading the body
                    payload = self._read_body_json(api_common.MAX_TX_BODY)
                    db = self._db()
                    return self._write(200, self._submit_transaction(db, payload))
                if route == ["block"]:
                    if not getattr(node, "rest_api_write", False):
                        raise _Forbidden("block submission is disabled; start the node with rest_api_write=True")
                    self._guard(api_common.check_block_submit)     # access + sync guards BEFORE the body
                    payload = self._read_body_json(api_common.MAX_BLOCK_BODY)
                    db = self._db()
                    return self._write(200, self._submit_block(db, payload))
                raise _NotFound("unknown endpoint")
            except _NotFound as e:
                self._write(404, {"error": "not_found", "detail": str(e)})
            except _Forbidden as e:
                self._write(403, {"error": "forbidden", "detail": str(e)})
            except _BadRequest as e:
                self._write(400, {"error": "bad_request", "detail": str(e)})
            except Exception as e:
                self._write(500, {"error": "server_error", "detail": str(e)})
            finally:
                if not self._body_read:
                    # refused before the body was consumed: the unread bytes would be parsed as the next
                    # keep-alive request, so close the connection instead
                    self.close_connection = True
                if db is not None:
                    try:
                        db.close()
                    except Exception:
                        pass

        def _peer_ip(self):
            return api_common.client_ip(self)

        def _guard(self, check):
            """Run an api_common write guard for this client, mapping a refusal to 403 (access) / 400."""
            try:
                check(node, self._peer_ip())
            except api_common.SubmitRefused as e:
                if e.forbidden:
                    raise _Forbidden(str(e))
                raise _BadRequest(str(e))

        def _read_body_json(self, max_bytes):
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                raise _BadRequest("bad Content-Length")
            # hf2: operation/openfield are uncapped post-fork, so this is a TRANSPORT-level DoS guard (bound
            # the in-memory body read/JSON parse), NOT a consensus field cap — the per-byte openfield fee is
            # the real economic backpressure. A tx gets api_common.MAX_TX_BODY, a mined block MAX_BLOCK_BODY.
            if n <= 0 or n > max_bytes:
                raise _BadRequest("missing or oversized request body (max %d bytes)" % max_bytes)
            raw = self.rfile.read(n)
            self._body_read = len(raw) == n
            try:
                return json.loads(raw or b"{}")
            except Exception as e:
                raise _BadRequest("bad json: %s" % e)

        def _submit_transaction(self, db, payload):
            """Insert a signed transaction (or several) into the mempool, like the socket ``mpinsert``.
            Accepts an 8-field array, ``{"transaction": [...]}``, or an array of 8-field arrays — exactly
            the wire-form tuple a wallet builds and signs. Validation (signature, balance, dup, format) is
            mempool.merge's job, identical to the socket path; this never bypasses any check."""
            if isinstance(payload, dict):
                payload = payload.get("transaction", payload.get("transactions"))
            if payload is None:
                raise _BadRequest("provide a 'transaction' (8-field array) or an array of them")
            txs = payload if (isinstance(payload, list) and payload and isinstance(payload[0], list)) else [payload]
            for tx in txs:
                if not (isinstance(tx, list) and len(tx) == 8):
                    raise _BadRequest("each transaction must be an 8-field array %s" % (MEMPOOL_FIELDS,))
                if not all(isinstance(f, (str, int, float)) for f in tx):
                    raise _BadRequest("transaction fields must be scalar (wire form)")
            if mp.MEMPOOL is None:
                raise Exception("mempool not ready")
            peer_ip = self._peer_ip()
            self._guard(api_common.check_tx_submit)    # same 'mpinsert' access gate as the socket path
            # stringify to the canonical wire form merge expects, then merge (wait, no size_bypass: a full
            # mempool admits only higher-fee txs, whatever the transport)
            txs = [[str(f) for f in tx] for tx in txs]
            result = mp.MEMPOOL.merge(txs, peer_ip, db, False, True)
            # Echo each tx's canonical id: post-hf2 (the next block is at/after fork_height) the binary
            # pre-image content txid (normalised wire ts/amount, audit L-3), else the signature[:56] slice.
            txids = [api_common.mempool_txid(node, tx) for tx in txs]
            # merge reports one "Success" per admitted tx; anything else in the list says why one was not
            accepted = sum(1 for line in result or () if line == "Success")
            return {"submitted": len(txs), "accepted": accepted, "txids": txids, "result": result}

        def _submit_block(self, db, payload):
            """Submit a MINED block over REST — the consensus-neutral REST transport for the legacy socket
            'block' command (post-hf2 mining moves off the socket; doc/39, issue #380). It routes the block
            through the IDENTICAL digest_block path the socket handler uses (NO new validation logic) and
            applies the SAME guards as node.py's socket 'block' handler. Gated by rest_api_write."""
            from digest import digest_block
            segments = payload.get("block") if isinstance(payload, dict) else payload
            if not (isinstance(segments, list) and segments):
                raise _BadRequest("provide 'block': the mined block (a list of one block = a list of "
                                  "tx arrays incl. the coinbase), exactly as the socket 'block' command")
            peer_ip = self._peer_ip()
            # node.py's socket 'block' guards (re-checked here: node state may have moved during the read)
            self._guard(api_common.check_block_submit)
            try:
                # sdef is vestigial in the digest path (peers.warning ignores it); pass None.
                block_hash = digest_block(node, segments, None, peer_ip, db)
            except ValueError as e:
                return {"accepted": False, "reason": str(e)}
            if block_hash is None:      # digest_block skips when another digest holds the lock
                return {"accepted": False, "reason": "node is digesting another block; retry"}
            return {"accepted": True, "block_height": node.last_block, "block_hash": block_hash}

        # --- helpers -------------------------------------------------------
        def _db(self):
            return dbhandler.DbHandler.for_node(node)

        @staticmethod
        def _ledger():
            return node.ledger

        @staticmethod
        def _check_key(value, what="parameter", maxlen=256):
            """Reject an empty / over-long path parameter early (audit L-10) so a malformed token/alias/
            address lookup is a cheap 400 instead of a wasted ledger read."""
            if not value or len(value) > maxlen:
                raise _BadRequest("%s missing or too long (max %d chars)" % (what, maxlen))
            return value

        def _index(self):
            # Self-describing welcome page (served at "/" and "/api"): the list of API methods and what
            # each does, so the API is discoverable without external docs.
            return {"name": "Bismuth REST API", "version": __version__,
                    "node_version": node.app_version, "protocol": node.version,
                    "transport": "responses are gzip/br compressed when the client sends Accept-Encoding; "
                                 "add ?compress=none for plaintext, ?compress=gzip|br to force a codec",
                    "endpoints": {
                        "/api/status": "node status (height, peers, difficulty, consensus)",
                        "/api/capabilities": "REST/transport capabilities for peer sync (reachable = capable)",
                        "/api/difficulty": "current difficulty detail",
                        "/api/block/height/{n}": "block at a given height",
                        "/api/block/hash/{hash}": "block by hash",
                        "/api/blocks/since/{height}": "positive-height blocks after {height} (?limit=N, parallel sync)",
                        "/api/blocks/range/{start}/{end}": "blocks in the inclusive height range, up to about 8 MB: `end` is the last one included (parallel sync; "
                                                          "?format=sync for consensus-faithful digester tuples)",
                        "/api/headers/range/{start}/{end}": "compact block headers (height/hash/timestamp/txs) for "
                                                            "Bitcoin-style headers-first quick sync",
                        "/api/balance/{address}": "confirmed balance of an address",
                        "/api/transaction/{txid}": "transaction by id (post-hf2 content txid, or the "
                                                   "legacy signature-prefix id)",
                        "/api/address/{address}/transactions": "recent txs for an address (?limit=N, max 500; ?offset=N)",
                        "/api/mempool": "pending (unconfirmed) transactions",
                        "/api/fee": "fee parameters of the next block (base fee, size rule, transaction limit)",
                        "/api/peers": "known peers",
                        "/api/nodes": "browse the peer network: per-node height, version, reputation, "
                                      "connected/banned/whitelisted status",
                        "/api/supply": "circulating supply + chain height",
                        "/api/stats/summary": "network dashboard: height, difficulty, avg block time, peers, mempool, tokens",
                        "/api/stats/monthly": "per-month tx count, volume, fees, coin emission, cumulative supply, active addresses (background-cached, incremental)",
                        "/api/stats/tx_per_month": "transactions-per-month histogram (served from the monthly cache)",
                        "/api/stats/new_addresses": "newly-created addresses per month (background-cached, incremental)",
                        "/api/stats/rich_list": "top addresses by balance (background-cached, incremental); ?top=N (<=500)",
                        "/api/stats/top_miners": "mining distribution: blocks + reward per miner, share% (background-cached); ?top=N",
                        "/api/stats/largest_txs": "largest transactions by amount (background-cached); ?top=N (<=100)",
                        "/api/stats/market": "wBIS price / liquidity / market cap, read on-chain from the Uniswap + PancakeSwap pools (TTL-cached; rest_api_market to disable)",
                        "/api/stats/difficulty": "difficulty time-series sampled from the ledger's difficulty index",
                        "/api/stats/geo": "geolocated peers for the explorer node map (cached; rest_api_geo to disable)",
                        "/api/tokens": "all tokens on chain, ranked by transfer volume",
                        "/api/token/{name}": "a token's supply, holder count, and per-address balances",
                        "/api/token/tx/{address}": "token transfers (sent or received) for an address, newest "
                                                   "first; each {token, block_height, timestamp, sender, "
                                                   "recipient, amount, signature}",
                        "/api/alias/{name}": "resolve an alias to its owner address: {alias, address}",
                        "/api/aliases/{address}": "all aliases owned by an address: {address, count, aliases}",
                        "/api/fork": "hf2 auto-fork readiness: signalling run, lock-in, activation height",
                        "/api/pubkey/{address}": "hf2 pubkey-by-reference: is the address's key registered (safe to omit on the wire)",
                        "/api/snapshot/info": "height and tip hash of the snapshot this node serves (needs "
                                              "snapshot_serve=True)",
                        "/api/snapshot": "the live ledger as one consistent LMDB image, streamed (needs "
                                         "snapshot_serve=True; one stream per client)",
                        "POST /api/block": "submit a mined block (needs rest_api_write=True); body "
                                           "{\"block\": [[tx, ..., coinbase]]}",
                        "POST /api/transaction": "submit a signed tx (needs rest_api_write=True); body "
                                                 "{\"transaction\": [ts, address, recipient, amount, "
                                                 "signature, public_key, operation, openfield]} — the "
                                                 "post-hardfork submission path, no socket needed",
                        "/api/proxy?target={url}": "same-origin relay to another node's /api (GET only), so "
                                                   "an HTTPS-hosted explorer can browse an HTTP node without "
                                                   "the browser's mixed-content block (read-only, GET-only, "
                                                   "/api paths to public hosts; disable with rest_api_proxy=False)",
                    }}

        @staticmethod
        def _proxy_allowed_ports():
            """The ports the relay may target: the standard Bismuth REST/socket ports + 80/443, plus this
            node's own REST port, plus any operator-configured `rest_api_proxy_ports`. Restricting to these
            stops the proxy being used as an arbitrary-port scanner / service oracle (audit M-1)."""
            ports = set(PROXY_DEFAULT_PORTS)
            rp = getattr(node, "rest_api_port", None)
            if rp:
                try:
                    ports.add(int(rp))
                except (TypeError, ValueError):
                    pass
            extra = getattr(node, "rest_api_proxy_ports", None)
            if extra:
                for p in str(extra).replace(",", " ").split():
                    try:
                        ports.add(int(p))
                    except ValueError:
                        pass
            return ports

        @staticmethod
        def _proxy_guard_host(host):
            """SSRF guard. Resolve `host` ONCE, require EVERY resolved address to be globally routable
            (refuse loopback / private / CGNAT / link-local incl. the 169.254.169.254 cloud-metadata IP /
            multicast / reserved / unspecified / NAT64-wrapped internal IPv4), and RETURN one validated public IP to connect to. Pinning that IP for
            the actual fetch closes the DNS-rebind TOCTOU (audit H-3): the guard's lookup and the connection
            can no longer resolve to different addresses, because there is exactly one lookup."""
            try:
                infos = socket.getaddrinfo(host, None)
            except Exception as e:
                raise _BadRequest("proxy target does not resolve: %s" % e)
            chosen = None
            for info in infos:
                addr = info[4][0].split("%")[0]   # strip any IPv6 zone id
                try:
                    ip = ipaddress.ip_address(addr)
                except ValueError:
                    raise _Forbidden("proxy target resolves to a non-IP address")
                # require a GLOBAL unicast address (blocks CGNAT 100.64/10 too), looking through NAT64 /
                # IPv4-mapped / 6to4 forms at the embedded IPv4 target (api_common.ip_is_public)
                if not api_common.ip_is_public(ip):
                    raise _Forbidden("proxy target resolves to a non-public address (%s)" % ip)
                if chosen is None:
                    chosen = addr
            if chosen is None:
                raise _BadRequest("proxy target does not resolve")
            return chosen

        def _proxy_fetch(self, scheme, host, ip, port, path_qs):
            """Fetch `path_qs` from the validated, PINNED public IP (closes DNS-rebind H-3), REFUSING any
            redirect (closes the redirect SSRF bypass H-2 — a 3xx Location to an internal host would never
            be re-validated). For https the TLS handshake still uses the hostname for SNI + certificate
            validation while the underlying socket connects to the pinned IP. PROXY_TIMEOUT bounds every
            socket operation and PROXY_DEADLINE the whole exchange, so an upstream that drips bytes cannot
            pin a relay slot. Returns (status, raw bytes)."""
            headers = {"Accept": "application/json", "User-Agent": "bismuth-explorer-proxy",
                       "Connection": "close"}     # no Accept-Encoding -> upstream replies plaintext JSON
            started = time.monotonic()
            sock = socket.create_connection((ip, port), PROXY_TIMEOUT)
            expired = threading.Event()

            def _expire():
                expired.set()
                try:
                    socket.socket.shutdown(sock, socket.SHUT_RDWR)   # the plain shutdown, on a TLS socket too
                except OSError:
                    pass
            timer = None
            try:
                if scheme == "https":
                    sock = ssl.create_default_context().wrap_socket(sock, server_hostname=host,
                                                                    do_handshake_on_connect=False)
                timer = threading.Timer(max(0.0, PROXY_DEADLINE - (time.monotonic() - started)), _expire)
                timer.daemon = True
                timer.start()
                if scheme == "https":
                    sock.do_handshake()
                conn = (http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection)(
                    host, port, timeout=PROXY_TIMEOUT)
                conn.sock = sock
                conn.request("GET", path_qs, headers=headers)
                resp = conn.getresponse()
                status = resp.status
                if 300 <= status < 400:
                    raise _Forbidden("proxy does not follow redirects (target returned %d)" % status)
                if resp.headers.get_content_type() != "application/json" or not 200 <= status < 600:
                    raise ValueError("target did not answer with JSON")
                raw = resp.read(PROXY_MAX_BYTES + 1)
                if expired.is_set():
                    raise TimeoutError("relay deadline exceeded")    # a cut body may look complete
                return status, raw
            finally:
                if timer is not None:
                    timer.cancel()
                sock.close()

        def _proxy(self, query):
            """Same-origin relay so an HTTPS-hosted explorer (explorer.bismuth.cz) can browse an HTTP peer
            node despite the browser's mixed-content policy. The browser only ever talks to THIS node (its
            own HTTPS origin via nginx); this node fetches the *target* node's read-only ``/api`` itself
            (node->node HTTP — no browser policy involved) and returns the JSON. Read-only and locked down:
            GET only, target scheme must be http(s), target path must be under ``/api``, the target PORT
            must be allowed, the reply must be JSON, and the host must resolve to a public address — to which we PIN the connection
            (no rebind) and from which we refuse redirects (no SSRF pivot). Per-IP rate-limited and globally
            concurrency-capped. Returns ``(status, payload)`` so an upstream 404 propagates to the explorer
            instead of masquerading as a 200."""
            if not getattr(node, "rest_api_proxy", True):
                raise _Forbidden("node-browsing relay is disabled (set rest_api_proxy=True to enable)")
            if not _proxy_rate_ok(self._peer_ip()):
                return 429, {"error": "rate_limited", "detail": "too many relay requests; slow down"}
            scheme, host, port, path_qs = _proxy_target((query.get("target") or [None])[0])
            if port not in self._proxy_allowed_ports():
                raise _Forbidden("proxy target port %d is not allowed" % port)
            if not _PROXY_SEM.acquire(blocking=False):
                return 503, {"error": "proxy_busy", "detail": "relay at capacity; retry shortly"}
            try:
                ip = self._proxy_guard_host(host)             # one resolution -> validated public IP, pinned
                status, raw = self._proxy_fetch(scheme, host, ip, port, path_qs)
            except (_Forbidden, _BadRequest):
                raise                                         # guard / redirect refusal
            except Exception as e:                            # DNS/connection/timeout/TLS — generic (no oracle)
                try:
                    node.logger.app_log.warning("proxy fetch failed (%s): %s" % (host, e))
                except Exception:
                    pass
                return 502, {"error": "proxy_unreachable"}
            finally:
                _PROXY_SEM.release()
            if len(raw) > PROXY_MAX_BYTES:
                return 502, {"error": "proxy_too_large"}
            try:
                return status, json.loads(raw or b"null")
            except Exception:
                return 502, {"error": "proxy_bad_json"}

        def _pubkey(self, address):
            """hf2 pubkey-by-reference (doc/40): whether ``address`` already has a public key registered
            from a prior confirmed block — so a producer (wallet / pool) knows it can safely OMIT the key
            on the wire (``public_key=""``) and have the node resolve it by address. The registry lives in
            the ledger and is only populated from the fork height on; ``available=false`` before the fork
            height is known, so the caller must carry the key INLINE (fail-closed)."""
            if getattr(node, "fork_height", None) is None:
                return {"address": address, "registered": False, "available": False}
            fseen = self._ledger().pkref_first_seen(address)
            return {"address": address, "registered": fseen is not None,
                    "available": True, "first_height": fseen}

        def _fork(self, db):
            import fork
            tip = node.hdd_block
            # fork_status -> dynamic_fork_height scans the coinbase signal of EVERY block from genesis to tip
            # (the lock-in is the EARLIEST full window, deliberately tip-independent), so it is fed the full
            # SET of heights whose coinbase carried the signal (_fork_signal_set: built once by an ascending
            # ledger scan, then topped up over only the new blocks). fork_status's scan is then an in-memory
            # set loop with an IDENTICAL result to the per-block reader. Cached per tip.
            cached = getattr(node, "_rest_fork_cache", None)
            if cached is not None and cached[0] == tip:
                return cached[1]
            window, boundary, bury = fork.activation_params(node)
            sigset = _fork_signal_set(node, int(tip or 0))
            if sigset is None:
                return {"tip": tip, "window": window, "status": "computing"}
            result = fork.fork_status(lambda h: int(h) in sigset, tip, window, boundary, bury)
            result["coinbase_maturity"] = essentials.coinbase_maturity(node.is_regnet)   # doc/42, post-fork
            node._rest_fork_cache = (tip, result)
            return result

        def _status(self):
            diff = node.difficulty[0] if getattr(node, "difficulty", None) else None
            return {"protocol": node.version, "node_version": node.app_version,
                    "testnet": node.is_testnet, "regnet": node.is_regnet,
                    "address": node.keys.address if node.reveal_address else "",
                    "blocks": node.hdd_block, "last_block_hash": node.last_block_hash,
                    "difficulty": diff, "connections": len(node.peers.connection_pool),
                    "consensus": node.peers.consensus, "threads": threading.active_count(),
                    "uptime": int(time.time() - node.startup_time),
                    "server_timestamp": round(time.time(), 2)}

        def _capabilities(self):
            # Capability descriptor a peer fetches to decide whether to sync from us over the REST API
            # and which transport codec to negotiate. Reachability of THIS endpoint is itself the test:
            # if a peer can GET it, we are REST-capable — no socket handshake needed (doc/06, doc/15).
            return {"version": node.version, "node_version": node.app_version,
                    "rest_api": True, "rest_port": node.rest_api_port,
                    "compress": transport.available_codecs(),
                    "blocks": node.hdd_block,
                    # post-hardfork transaction submission over REST (POST /api/transaction); when this is
                    # True a client never needs the legacy socket protocol to send a tx.
                    "rest_api_write": bool(getattr(node, "rest_api_write", False)),
                    "testnet": node.is_testnet, "regnet": node.is_regnet}

        def _difficulty(self):
            d = getattr(node, "difficulty", None)
            if not d:
                return {"difficulty": None}
            keys = ["difficulty", "diff_dropped", "time_to_generate", "diff_block_previous",
                    "block_time", "hashrate", "diff_adjustment", "block_height"]
            return dict(zip(keys, d))

        def _peers(self):
            peers = node.peers.peer_dict if node.peers else {}
            return {"count": len(peers), "peers": peers}

        def _nodes(self):
            """Browse the peer network the node sees: each peer's reported height, version, reputation
            (peers_reputation), and connected / banned / whitelisted status — an at-a-glance, well-behaved
            -peers-first network view."""
            p = node.peers
            if not p:
                return {"count": 0, "tip": 0, "consensus": None, "nodes": []}
            opinions = dict(getattr(p, "peer_opinion_dict", {}) or {})
            versions = dict(getattr(p, "ip_to_mainnet", {}) or {})
            connected_raw = set(getattr(p, "_connection_pool_set", set()) or [])

            # The live connection pool is keyed by host:port, but opinions / versions / reputation are all
            # keyed by bare host. Unioning them verbatim listed every connected peer TWICE — once as
            # "host:port" (connected, but height/version/reputation all blank) and once as bare "host"
            # (known, with the real data). Normalize the connection set to bare host so each peer is one
            # row carrying both its connected flag and its height/version/reputation.
            def _host(x):
                s = str(x)
                head, sep, tail = s.rpartition(":")
                return head if (sep and tail.isdigit() and head.count(":") == 0) else s  # strip IPv4 :port only
            # Snapshot the live peer collections under the peers lock before iterating — a worker/consensus
            # thread resizing them mid-comprehension would otherwise raise "changed size during iteration".
            _lock = getattr(p, "peers_lock", None)
            if _lock is not None:
                with _lock:
                    _pool_snap = list(getattr(p, "connection_pool", []) or [])
                    _known_snap = list(getattr(p, "peer_dict", {}) or {})
                    _ban_snap = list(getattr(p, "banlist", []) or [])
            else:
                _pool_snap = list(getattr(p, "connection_pool", []) or [])
                _known_snap = list(getattr(p, "peer_dict", {}) or {})
                _ban_snap = list(getattr(p, "banlist", []) or [])
            connected = {_host(c) for c in connected_raw}
            connected |= {_host(c) for c in _pool_snap}
            # FULL peer set, not just live connections: the KNOWN set (peer_dict from peers.txt /
            # suggested_peers.txt — every node we've learned about / talked to) and the banlist, mirroring
            # rest_stats._peer_status / the geomap. Without this the list only showed the handful of live
            # connections while the map showed everyone; now both paint the whole network the node is aware of.
            known = {_host(ip) for ip in _known_snap}
            banned = {_host(ip) for ip in _ban_snap}
            tip = int(getattr(node, "hdd_block", 0) or 0)
            out = []
            counts = {"connected": 0, "known": 0, "banned": 0}
            for ip in (set(opinions) | set(versions) | connected | known | banned):
                if not ip:
                    continue
                h = opinions.get(ip)
                is_banned = (ip in banned) or (p.is_banned(ip) if hasattr(p, "is_banned") else False)
                is_conn = ip in connected
                # precedence matches _peer_status: banned > connected > merely known/seen
                status = "banned" if is_banned else ("connected" if is_conn else "known")
                counts[status] += 1
                out.append({
                    "ip": ip,
                    "height": h,
                    "behind": (tip - h) if isinstance(h, int) else None,
                    "version": versions.get(ip),
                    "reputation": p.reputation(ip) if hasattr(p, "reputation") else 0,
                    "connected": is_conn,
                    "banned": is_banned,
                    "whitelisted": p.is_whitelisted(ip) if hasattr(p, "is_whitelisted") else False,
                    "status": status,
                })
            # connected first, then known (by reputation/height), banned last
            _rank = {"connected": 2, "known": 1, "banned": 0}
            out.sort(key=lambda n: (_rank[n["status"]], n["reputation"], n["height"] or 0), reverse=True)
            return {"count": len(out), "tip": tip,
                    "consensus": getattr(p, "consensus", None),
                    "consensus_percentage": getattr(p, "consensus_percentage", None),
                    "status_counts": counts,
                    "nodes": out}

        def _fee(self):
            """Current fee parameters. Post-fork the base fee is CONGESTION-responsive (fee_dynamics):
            it scales with recent block WEIGHT (tx count + operation and openfield bytes // w_unit) over a
            window, clamped — wallets should read `base_fee` here for the live minimum. A tx pays that plus
            size / `size_divisor`; for a block at/after `fork_height` size = openfield UTF-8 bytes + the
            operation bytes above `free_operation_bytes` + the signature and public key characters above
            `free_witness_bytes`, before it openfield characters. `size_unit` is the
            rule of the next block. Post-fork a tx above `max_tx_bytes` fits no block."""
            import fee_dynamics
            bf = getattr(node, "base_fee", None)
            next_post_fork = api_common.next_block_post_fork(node)
            return {"base_fee": str(bf) if bf is not None else str(essentials.BASE_FEE),
                    "static_base_fee": str(essentials.BASE_FEE),
                    "post_fork": bool(getattr(node, "fee_post_fork", False)),
                    "congestion": "weight", "target_weight": fee_dynamics.TARGET_WEIGHT,
                    "weight_unit_bytes": fee_dynamics.W_UNIT, "window": fee_dynamics.WINDOW,
                    "min_mult": str(fee_dynamics.MIN_MULT), "max_mult": str(fee_dynamics.MAX_MULT),
                    "target_txs": fee_dynamics.TARGET_TXS,
                    "next_height": int(getattr(node, "last_block", 0) or 0) + 1,
                    "fork_height": getattr(node, "fork_height", None),
                    "size_unit": "bytes" if next_post_fork else "chars",
                    "size_divisor": int(essentials.DECIMAL_HUNDRED_THOUSAND),
                    "free_operation_bytes": essentials.FREE_OPERATION_BYTES,
                    "free_witness_bytes": essentials.FREE_WITNESS_BYTES,
                    "max_tx_bytes": block_limits.MAX_TX_BYTES if next_post_fork else None}

        def _stats(self, db, which, query=None):
            """Explorer statistics (doc/15). Heavy aggregates (tx-per-month, new-addresses, rich-list) are
            background-cached on the node and topped up incrementally; difficulty is sampled from the ledger's
            difficulty index; geo is best-effort + cached. All read-only / consensus-neutral."""
            import rest_stats
            query = query or {}
            def _top(default):
                try:
                    return int((query.get("top") or [str(default)])[0])
                except (TypeError, ValueError):
                    return default
            if which == "summary":
                return rest_stats.network_summary(node, db)
            if which == "monthly":
                return rest_stats.monthly(node, db)
            if which in ("tx_per_month", "txmonth"):
                return rest_stats.tx_per_month(node, db)
            if which in ("new_addresses", "newaddr"):
                return rest_stats.new_addresses(node, db)
            if which in ("rich_list", "richlist", "rich"):
                return rest_stats.rich_list(node, db, top=_top(100))
            if which in ("top_miners", "miners"):
                return rest_stats.top_miners(node, db, top=_top(50))
            if which in ("largest_txs", "largest", "bigtx"):
                return rest_stats.largest_txs(node, db, top=_top(25))
            if which == "market":
                return rest_stats.market(node)
            if which == "difficulty":
                tip = int(getattr(node, "hdd_block", 0) or 0)
                return {"tip": tip, "series": rest_stats.difficulty_series(db, tip)}
            if which == "geo":
                return rest_stats.geo_nodes(node)
            raise _NotFound("unknown stats endpoint (summary|monthly|tx_per_month|new_addresses|"
                            "rich_list|top_miners|largest_txs|market|difficulty|geo)")

        def _supply(self, db):
            """Circulating supply = mining emission minus burned fees (sum(reward)-sum(fee) over the whole
            chain). Cached on the node and kept up to date INCREMENTALLY as the tip advances. The cold figure
            is computed in a BACKGROUND thread so it never blocks the request; the first call returns status
            "computing", later calls return the value."""
            height = int(getattr(node, "hdd_block", 0) or 0)
            intmode = bool(getattr(node, "ledger_integer_amounts", False))
            cache = getattr(node, "_supply_cache", None)
            if cache is None:  # cold start (e.g. just restarted): try the on-disk cache before computing
                cache = load_supply_cache(node, intmode)
            if cache is not None and cache.get("intmode") == intmode and supply_on_chain(node, cache):
                if height <= cache["height"]:
                    return {"height": cache["height"], "status": "ok",
                            "circulating": str(quantize_eight(cache["circ"]))}
                try:  # tip advanced -> cheap incremental top-up over just the new blocks
                    tip_hash = db.store.block_hash(height)
                    add = amounts.to_decimal(supply_units_range(db.store, cache["height"], height))
                    if tip_hash is None or not supply_on_chain(node, cache) \
                            or db.store.block_hash(height) != tip_hash:
                        raise ValueError("reorg during the top-up")
                    node._supply_cache = {"height": height, "hash": tip_hash, "circ": cache["circ"] + add,
                                          "intmode": intmode}
                    save_supply_cache(node, node._supply_cache)  # keep the on-disk cache at the new tip
                    return {"height": height, "status": "ok",
                            "circulating": str(quantize_eight(node._supply_cache["circ"]))}
                except Exception:
                    pass
            start_supply_compute(node, height, intmode)
            return {"height": height, "circulating": None, "status": "computing"}

        def _tokens(self, db):
            """All tokens seen on chain, ranked by transfer volume (the tokens_aliases plugin's index)."""
            if node.token_index is None:
                return {"count": 0, "tokens": []}
            rows = node.token_index.tokens_list(500)
            return {"count": len(rows), "indexed_height": node.token_index.indexed_height(),   # behind while it catches up
                    "tokens": [{"token": t, "transfers": c} for t, c in rows]}

        def _token_tx(self, db, address, query):
            """Token transfers (sent OR received) for an address, newest first, each a dict
            {token, block_height, timestamp, sender, recipient, amount, signature}, from the tokens_aliases
            plugin's index (empty when the plugin is not loaded)."""
            self._check_key(address, "address", 128)
            try:
                limit = max(1, min(int(query.get("limit", ["100"])[0]), 500))
            except ValueError:
                raise _BadRequest("limit must be an integer")
            rows = node.token_index.token_txs_for_address(address, limit) if node.token_index is not None else []
            return {"address": address, "count": len(rows), "limit": limit, "transactions": rows}

        def _alias_lookup(self, db, alias):
            """Resolve an alias to its current owner address (None if unclaimed/free or the tokens_aliases
            plugin is not loaded)."""
            self._check_key(alias, "alias", 256)
            owner = node.token_index.alias_owner(alias) if node.token_index is not None else None
            return {"alias": alias, "address": owner}

        def _aliases_for_address(self, db, address):
            """All aliases owned by an address (registration order), from the tokens_aliases plugin."""
            self._check_key(address, "address", 128)
            aliases = node.token_index.aliases_of(address) if node.token_index is not None else []
            return {"address": address, "count": len(aliases), "aliases": aliases}

        def _token(self, db, name, query):
            """A token's holders, per-address balances, and supply (credits - debits, token index).

            The `holders` array is windowed by ?limit (default 200, max 1000) and ?offset (default 0), with
            explicit `holder_count` (total), `holders_returned`, `offset`, `limit` and `truncated` fields so a
            consumer can tell when the list is partial and page through the rest. `supply`/`holder_count` are
            always the full-set aggregates regardless of the window (the plugin's token_detail applies the
            window internally). Without the tokens_aliases plugin there is no token index: 404."""
            try:
                limit = int(query.get("limit", ["200"])[0])
                offset = int(query.get("offset", ["0"])[0])
            except ValueError:
                raise _BadRequest("limit/offset must be integers")
            limit = max(1, min(limit, 1000))
            offset = max(0, offset)
            if node.token_index is None:
                raise _NotFound("unknown token")
            detail = node.token_index.token_detail(name, limit, offset)   # windows + flags internally
            if detail is None:
                raise _NotFound("unknown token")
            return detail

        def _block_rows_to_json(self, rows):
            fh = getattr(node, "fork_height", None)
            return [essentials.format_raw_tx(row, fh) for row in rows]

        def _range_rows(self, start, end):
            """(rows, last): every row of the blocks in [start, end], ascending, up to ``RANGE_BYTES`` of them.
            ``last`` is ``end``, or the last block included when the byte budget ended the answer early."""
            out, size = [], 0
            for h, rows in self._ledger().blocks_in_range(start, end):
                size += sum(ROW_BYTES + len(str(r[5])) + len(str(r[6])) + len(str(r[10])) + len(str(r[11])) for r in rows)
                if out and size > RANGE_BYTES:
                    return out, h - 1
                out.extend(rows)
            return out, end

        @staticmethod
        def _height(raw, what="height", lowest=0):
            try:
                height = int(raw)
            except ValueError:
                raise _BadRequest("%s must be an integer" % what)
            if not lowest <= height <= MAX_HEIGHT:
                raise _BadRequest("%s out of range" % what)
            return height

        def _block_by_height(self, db, raw_height):
            height = self._height(raw_height)
            rows = self._ledger().get_block(height)
            if not rows:
                raise _NotFound("no block at height {}".format(height))
            return {"block_height": height, "transactions": self._block_rows_to_json(rows)}

        def _block_by_hash(self, db, block_hash):
            store = self._ledger()
            h = store.height_by_hash(block_hash)
            rows = store.get_block(h) if h is not None else None
            if not rows:
                raise _NotFound("no block with hash {}".format(block_hash))
            return {"block_hash": block_hash, "block_height": rows[0][0],
                    "transactions": self._block_rows_to_json(rows)}

        def _grouped_blocks(self, rows):
            fh = getattr(node, "fork_height", None)
            blocks = {}
            for row in rows:
                blocks.setdefault(row[0], []).append(essentials.format_raw_tx(row, fh))
            return [{"block_height": h, "transactions": txs} for h, txs in blocks.items()]

        def _row_to_sync_tx(self, row):
            # Consensus-faithful tx tuple in the EXACT order the digester consumes
            # (timestamp, address, recipient, amount, signature, public_key, operation, openfield).
            # Unlike format_raw_tx this keeps the public key BASE64-ENCODED as stored — decoding it (as
            # the display API does) would corrupt the bytes the signature is verified against. amount uses
            # consensus_amount (EXACT, never a float) so a REST-synced node and a socket-synced node derive
            # byte-identical blocks; display_amount here was lossy above 2**53 units and would fork the two
            # transports on any >~90M BIS tx in integer-storage mode (audit H-1).
            return [row[1], row[2], row[3], amounts.consensus_amount(row[4]),
                    row[5], row[6], row[10], row[11]]

        def _grouped_sync_blocks(self, rows):
            # Group rows into blocks (txs kept in stored/consensus order), carrying the block_hash so a
            # headers-first client can verify each downloaded body against the header it already trusts.
            blocks, order = {}, []
            for row in rows:
                h = row[0]
                if h not in blocks:
                    blocks[h] = {"block_height": h, "block_hash": row[7], "transactions": []}
                    order.append(h)
                blocks[h]["transactions"].append(self._row_to_sync_tx(row))
            return [blocks[h] for h in order]

        def _headers_range(self, db, raw_start, raw_end):
            # Compact per-block headers (height, hash, timestamp, tx count) for Bitcoin-style
            # headers-first sync: a client pulls the cheap header chain, validates linkage / picks the
            # best chain, THEN fetches full bodies in parallel and checks each body re-hashes to its
            # header. block_hash chains to the previous block (consensus), so a contiguous, hash-verified
            # body sequence IS the validated chain — the header pass makes catch-up bandwidth-cheap first.
            start, end = self._height(raw_start, "start"), self._height(raw_end, "end")
            if end < start:
                raise _BadRequest("end must be >= start")
            end = min(end, start + 5000)  # headers are tiny; allow a much wider span than full blocks
            headers = []
            for h, rows in self._ledger().blocks_in_range(start, end):
                if not rows:
                    continue
                headers.append({"block_height": h, "block_hash": rows[0][7],
                                "timestamp": min(r[1] for r in rows), "txs": len(rows)})
            return {"start": start, "end": end, "count": len(headers), "headers": headers}

        def _blocks_since(self, db, raw_since, query):
            # Blocks after `since`. Designed for parallel range fetching by new sync clients.
            since = self._height(raw_since, lowest=-1)      # -1: from genesis
            try:
                limit = int(query.get("limit", ["100"])[0])
            except ValueError:
                raise _BadRequest("limit must be an integer")
            limit = max(1, min(limit, 1000))
            # > since AND <= since+limit  ==  the inclusive range [since+1, since+limit]
            rows, _last = self._range_rows(since + 1, since + limit)
            return {"since": since, "limit": limit, "blocks": self._grouped_blocks(rows)}

        def _blocks_range(self, db, raw_start, raw_end, query=None):
            start, end = self._height(raw_start, "start"), self._height(raw_end, "end")
            if end < start:
                raise _BadRequest("end must be >= start")
            end = min(end, start + 1000)  # cap the span
            rows, end = self._range_rows(start, end)
            fmt = (query or {}).get("format", ["json"])[0]
            if fmt == "binary":
                # compact TRUE-BYTES sync payload (sync_codec): raw hashes, varint amounts, raw sig/pubkey
                # bytes — ~30-40% of the JSON size. Pure transport encoding: decode_blocks reconstructs the
                # byte-identical sync tuples, so the digester sees the same input as the JSON path.
                import sync_codec
                return sync_codec.encode_blocks(self._grouped_sync_blocks(rows))
            if fmt == "sync":
                # consensus-faithful tuples a syncing peer can feed straight to its digester
                return {"start": start, "end": end, "format": "sync",
                        "blocks": self._grouped_sync_blocks(rows)}
            return {"start": start, "end": end, "blocks": self._grouped_blocks(rows)}

        def _balance(self, db, address):
            if not essentials.address_validate(address):
                raise _BadRequest("invalid address")
            # O(1) read of the ledger's maintained balance parts (credited amount + rewards - debited
            # amount - fees, integer units) — the same figure consensus spends against.
            credit, rewards, debit, fees = db.store.balance_parts(address)
            balance = amounts.from_units(credit + rewards - debit - fees)      # never "0E-8"
            return {"address": address, "balance": balance}

        def _transaction(self, db, txid, query=None):
            # a post-hf2 content txid resolves O(1) through the ledger's txid index; anything else is the
            # legacy id (a signature prefix) -> signature-prefix index seek (api_common.find_tx_row)
            fh = getattr(node, "fork_height", None)
            row = api_common.find_tx_row(self._ledger(), txid, fh)
            if row is None and txid.endswith("/"):       # a trailing slash of the URL, not of the id
                row = api_common.find_tx_row(self._ledger(), txid.rstrip("/"), fh)
            if row is None:
                raise _NotFound("no transaction matching {}".format(txid))
            return essentials.format_raw_tx(row, fh)

        def _address_txs(self, db, address, query):
            if not essentials.address_validate(address):
                raise _BadRequest("invalid address")
            try:
                limit = int(query.get("limit", ["50"])[0])
            except ValueError:
                raise _BadRequest("limit must be an integer")
            try:
                offset = int(query.get("offset", ["0"])[0])
            except ValueError:
                raise _BadRequest("offset must be an integer")
            if not 0 <= offset <= MAX_TX_OFFSET:
                raise _BadRequest("offset must be between 0 and {}".format(MAX_TX_OFFSET))
            limit = max(1, min(limit, 500))
            # Newest N (after skipping ``offset``) where the address is sender OR recipient: an ordered walk of the ledger's address
            # index (self-sends de-duplicated), stopping at the limit.
            rows = self._ledger().address_rows(address, role="any", reverse=True, skip=offset, limit=limit)
            return {"address": address, "limit": limit, "offset": offset,
                    "transactions": self._block_rows_to_json(rows or [])}

        def _mempool(self):
            rows = mp.MEMPOOL.transactions() if mp.MEMPOOL else []
            return {"count": len(rows),
                    "transactions": [dict(zip(MEMPOOL_FIELDS, row[:8])) for row in rows]}

    return Handler


class BismuthRESTServer(threading.Thread):
    """Daemon thread hosting the REST API (reads always; writes when rest_api_write is set)."""

    def __init__(self, node, host="0.0.0.0", port=5659):
        threading.Thread.__init__(self, name="RESTAPIThread")
        self.daemon = True
        self.node = node
        self.host = host
        self.port = int(port)
        self.httpd = None

    def run(self):
        try:
            # bounded concurrency (total + per client IP) so a connection flood can't exhaust threads
            self.httpd = api_common.make_server(self.node, (self.host, self.port), _make_handler(self.node))
            self.node.logger.app_log.warning(f"REST API listening on {self.host}:{self.port}")
            self._warm_supply_cache()
            self.httpd.serve_forever()
        except Exception as e:
            self.node.logger.app_log.warning(f"REST API failed to start: {e}")

    def _warm_supply_cache(self):
        """Preload the persisted circulating-supply cache so the first /api/supply after a restart is
        instant (only the cheap incremental top-up runs). If there's no cache file yet (first-ever run),
        proactively kick the background full scan so it completes ahead of demand instead of on the
        first request. Best-effort: never blocks startup or raises."""
        try:
            intmode = bool(getattr(self.node, "ledger_integer_amounts", False))
            if load_supply_cache(self.node, intmode) is None:
                start_supply_compute(self.node)
        except Exception as e:
            try:
                self.node.logger.app_log.warning("supply cache warm-up skipped: {}".format(e))
            except Exception:
                pass

    def stop(self):
        if self.httpd:
            try:
                self.httpd.shutdown()
            except Exception:
                pass
