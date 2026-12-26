"""
Shared plumbing for the node's HTTP front-ends — the REST API (rest_api.py) and the bitcoind / eth_*
JSON-RPC adapters (rpc_bitcoin.py, rpc_ethereum.py).

One implementation each of the things those three transports used to spell out separately:

  * ``BoundedThreadingHTTPServer`` — a ``ThreadingHTTPServer`` that bounds concurrent connections (total
    and per client IP) and rejects with 503 when saturated, so a slowloris / connection flood can no
    longer exhaust threads. Pair it with ``HANDLER_TIMEOUT`` on the request handler (socket timeout).
  * ``next_block_post_fork`` / ``mempool_txid`` — a pending tx's canonical id (post-hf2 content txid,
    else the legacy signature[:56] slice), decided by the block it would land in (tip + 1).
  * ``find_tx_row`` — resolve a tx id (post-hf2 content txid via the ledger's txid index, else a
    signature prefix via the signature index) to its 12-field ledger row.
  * ``check_tx_submit`` / ``check_block_submit`` — the access + sync guards the socket ``mpinsert`` /
    ``block`` handlers in node.py apply, so every HTTP write path enforces the same policy.
  * ``probe_transactions`` — a READ-ONLY mempool admission dry run (testmempoolaccept): the REAL
    ``Mempool.merge`` validation run against a throwaway copy of the pool, never the live one.

Transport-only: nothing here is a consensus rule.
"""
import ipaddress
import os
import socket
import struct
import threading
from http.server import ThreadingHTTPServer

import block_store

# Per-recv/send socket timeout for every HTTP request handler (BaseHTTPRequestHandler.timeout). A client
# that stops sending mid-request (slowloris) or stops reading is dropped after this many idle seconds.
HANDLER_TIMEOUT = 30

# Concurrent-connection bounds for the HTTP servers. Loopback is exempt from the per-IP cap (a local
# reverse proxy such as nginx funnels many real clients through 127.0.0.1) but still counts toward the total.
MAX_CONNECTIONS = 256
MAX_CONNECTIONS_PER_IP = 32

# Request-body caps (bytes). A tx (even with a large post-fork free-form openfield) fits comfortably in
# MAX_TX_BODY; a mined block carries up to miner.MAX_TX_PER_BLOCK txs, so it gets the larger MAX_BLOCK_BODY.
# Both are transport DoS guards, NOT consensus caps (the socket path's framing cap is 100 MB).
MAX_TX_BODY = 4_000_000
MAX_BLOCK_BODY = 16_000_000

# Max calls in one JSON-RPC batch (bitcoind / eth adapters), like geth's BatchRequestLimit default. Without
# it one small body of many cheap-to-send, expensive-to-answer calls (verbose mempool dumps …) amplifies
# into an arbitrarily large in-memory response.
MAX_RPC_BATCH = 1000

_LOOPBACK = ("127.0.0.1", "::1", "localhost")


class SubmitRefused(Exception):
    """A write request refused by policy. ``forbidden`` distinguishes an access-control refusal (the peer
    is not allowed) from a transient node-state refusal (not synced, digesting, too few connections)."""

    def __init__(self, message, forbidden=False):
        super().__init__(message)
        self.forbidden = forbidden


def client_ip(handler):
    """The address a request comes from. Behind a reverse proxy on this host every connection is loopback, so
    there (and only there) the proxy's ``X-Real-IP`` — or the last ``X-Forwarded-For`` hop — names the client;
    a value that is not an IP address names nobody (0.0.0.0), never the local operator."""
    peer = handler.client_address[0] if handler.client_address else "127.0.0.1"
    headers = getattr(handler, "headers", None)
    if peer not in _LOOPBACK or headers is None:
        return peer
    named = headers.get("X-Real-IP")
    if named is None and headers.get("X-Forwarded-For") is not None:
        named = headers.get("X-Forwarded-For").split(",")[-1]
    if named is None:
        return peer
    try:
        return str(ipaddress.ip_address(named.strip()))
    except ValueError:
        return "0.0.0.0"


# ------------------------------------------------------------------------------------- HTTP server
class BoundedThreadingHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer with bounded concurrency: at most ``max_connections`` in-flight connections in
    total and ``max_per_ip`` per non-loopback client IP. An over-limit connection gets an immediate 503 and
    is closed from the accept thread (no handler thread is spawned), so a flood can't exhaust threads."""

    daemon_threads = True

    def __init__(self, server_address, handler_class, max_connections=MAX_CONNECTIONS,
                 max_per_ip=MAX_CONNECTIONS_PER_IP, bind_and_activate=True):
        self.max_connections = int(max_connections)
        self.max_per_ip = int(max_per_ip)
        self._active = 0
        self._per_ip = {}
        self._conn_lock = threading.Lock()
        super().__init__(server_address, handler_class, bind_and_activate)

    @staticmethod
    def _ip(client_address):
        try:
            return str(client_address[0])
        except Exception:
            return ""

    def _admit(self, ip):
        with self._conn_lock:
            if self._active >= self.max_connections:
                return False
            if ip not in _LOOPBACK and self._per_ip.get(ip, 0) >= self.max_per_ip:
                return False
            self._active += 1
            self._per_ip[ip] = self._per_ip.get(ip, 0) + 1
            return True

    def _release(self, ip):
        with self._conn_lock:
            self._active = max(0, self._active - 1)
            n = self._per_ip.get(ip, 0) - 1
            if n > 0:
                self._per_ip[ip] = n
            else:
                self._per_ip.pop(ip, None)

    def active_connections(self):
        with self._conn_lock:
            return self._active

    def process_request(self, request, client_address):
        ip = self._ip(client_address)
        if not self._admit(ip):
            self._reject(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._release(ip)          # the handler thread never started: give the slot back
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._release(self._ip(client_address))

    def _reject(self, request):
        try:
            request.setblocking(False)  # never let a non-reading client stall the accept loop
            request.send(b"HTTP/1.1 503 Service Unavailable\r\nContent-Type: application/json\r\n"
                         b"Content-Length: 44\r\nRetry-After: 1\r\nConnection: close\r\n\r\n"
                         b'{"error":"busy","detail":"server saturated"}')
        except Exception:
            pass
        self.shutdown_request(request)


def make_server(node, address, handler_class, prefix="rest_api"):
    """A BoundedThreadingHTTPServer whose limits may be overridden per node via
    ``<prefix>_max_connections`` / ``<prefix>_max_per_ip`` attributes (defaults above)."""
    return BoundedThreadingHTTPServer(
        address, handler_class,
        max_connections=int(getattr(node, prefix + "_max_connections", None) or MAX_CONNECTIONS),
        max_per_ip=int(getattr(node, prefix + "_max_per_ip", None) or MAX_CONNECTIONS_PER_IP))


def blocking_send_timeout(sock, seconds=HANDLER_TIMEOUT):
    """Switch a handler socket back to BLOCKING mode for a raw-fd writer (LMDB env.copyfd) while keeping a
    kernel-level send timeout (SO_SNDTIMEO), so a client that stops reading still can't pin the writer
    forever. (Python's settimeout() puts the fd in O_NONBLOCK, which a raw-fd writer can't handle.)
    Windows has no raw-fd writer to a socket (LmdbKVStore._copy_through_pipe), so Python's own timeout holds there."""
    if os.name == "nt":
        sock.settimeout(seconds)
        return
    sock.settimeout(None)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDTIMEO, struct.pack("ll", int(seconds), 0))
    except (OSError, struct.error, AttributeError):
        pass


# ------------------------------------------------------------------------------------- SSRF guard
_NAT64_WKP = ipaddress.ip_network("64:ff9b::/96")
_V6_GLOBAL_UNICAST = ipaddress.ip_network("2000::/3")   # the only IPv6 space IANA hands out publicly
# global to the stdlib, but never a public web host
_NOT_PUBLIC = tuple(ipaddress.ip_network(n) for n in (
    "192.88.99.0/24",      # 6to4 relay anycast (deprecated)
    "168.63.129.16/32",    # Azure's host-internal platform endpoint
    "3fff::/20",           # documentation
    "3ffe::/16",           # returned 6bone space
))
_ISATAP = (0x00005EFE, 0x02005EFE)   # upper half of an interface id that embeds an IPv4 address


def ip_is_public(ip) -> bool:
    """True iff ``ip`` (an ipaddress object) is a globally routable unicast address. Beyond the stdlib
    ``is_global`` (which already excludes RFC1918, CGNAT 100.64/10, loopback, link-local …) this rejects
    multicast, all IPv6 outside 2000::/3 (site-local, IPv4-compatible, local-use NAT64 …), and looks THROUGH
    IPv6 forms that embed an IPv4 target — IPv4-mapped, NAT64 64:ff9b::/96, 6to4 — validating the embedded
    address instead; Teredo and ISATAP are refused outright."""
    if ip.version == 6:
        if ip.ipv4_mapped is not None:
            return ip_is_public(ip.ipv4_mapped)
        if ip in _NAT64_WKP:
            return ip_is_public(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
        if ip.sixtofour is not None:
            return ip_is_public(ip.sixtofour)
        if ip.teredo is not None or (int(ip) >> 32) & 0xFFFFFFFF in _ISATAP or ip not in _V6_GLOBAL_UNICAST:
            return False
    if any(ip in net for net in _NOT_PUBLIC if net.version == ip.version):
        return False
    return bool(ip.is_global and not (ip.is_multicast or ip.is_private or ip.is_loopback or ip.is_link_local
                                      or ip.is_reserved or ip.is_unspecified))


# ------------------------------------------------------------------------------------- tx ids
def next_block_post_fork(node) -> bool:
    """Does the NEXT block (last_block + 1 — where a pending tx would land) sit at/after the hf2 fork?"""
    fh = getattr(node, "fork_height", None)
    if fh is None:
        return False
    return (int(getattr(node, "last_block", 0) or 0) + 1) >= int(fh)


def mempool_txid(node, row) -> str:
    """Canonical id of a pending 8-field wire tuple [ts, sender, recipient, amount, signature, public_key,
    operation, openfield]: post-hf2 the binary-pre-image content txid (tx_id_v2_s normalises the wire
    ts/amount to canonical centiseconds/units), else the legacy signature[:56] slice."""
    if next_block_post_fork(node):
        import bismuth_serialize
        return bismuth_serialize.tx_id_v2_s(row[0], row[1], row[2], row[3], row[6], row[7])
    return str(row[4])[:56]


def find_tx_row(store, txid, fork_height, recipients=None, min_prefix=1):
    """The 12-field ledger row for a tx id, or None.

    ``txid`` is either a post-hf2 content txid — resolved O(1) through the ledger's txid index (txid ->
    height), then matched within that block — or the legacy id: any signature prefix (the signature[:56]
    slice included), resolved through the signature-prefix index. The txid index is tried first (only
    when the fork height is known); the prefix seek is skipped for prefixes shorter than ``min_prefix``.
    ``recipients`` (a set) restricts the match to rows paying one of those addresses."""
    if not isinstance(txid, str) or not txid:
        return None

    def ok(r):
        return recipients is None or r[block_store.RECIP] in recipients

    if fork_height is not None:
        for coinbase in (False, True):
            try:
                h = store.txid_height(txid, coinbase)
            except Exception:
                h = None
            if h is not None:
                for r in store.get_block(h) or ():
                    if (block_store.is_coinbase_row(r) == coinbase and ok(r)
                            and block_store.txid_of(r, fork_height) == txid):
                        return r
    if len(txid) >= max(1, int(min_prefix)):
        for r in store.rows_by_sig_prefix(txid, limit=None if recipients is not None else 1):
            if ok(r):
                return r
    return None


# ------------------------------------------------------------------------------------- write guards
def check_tx_submit(node, peer_ip) -> None:
    """The socket ``mpinsert`` access gate (node.py): the submitting IP must be allowed for mpinsert."""
    peers = getattr(node, "peers", None)
    if peers is None or not peers.is_allowed(peer_ip, "mpinsert"):
        raise SubmitRefused("%s is not allowed for transaction submission (see the 'allowed' config)"
                            % peer_ip, forbidden=True)


def check_block_submit(node, peer_ip) -> None:
    """The guards node.py's socket ``block`` handler applies, shared by every HTTP block-submit path: the
    peer must be allowed for 'block', and on mainnet the node must be well connected (unless the peer is
    whitelisted), not mid-digest, and synced to within 3 blocks of consensus (else the block would orphan)."""
    peers = getattr(node, "peers", None)
    if peers is None or not peers.is_allowed(peer_ip, "block"):
        raise SubmitRefused("%s is not allowed for block submission (see the 'allowed'/whitelist config)"
                            % peer_ip, forbidden=True)
    if node.is_mainnet:
        if len(peers.connection_pool) < 5 and not peers.is_whitelisted(peer_ip):
            raise SubmitRefused("insufficient connections to the network")
        if node.db_lock.locked():
            raise SubmitRefused("node is digesting; retry shortly")
        agreed = peers.consensus_reputation_weighted      # one peer claiming a huge height must not stop mining
        if node.last_block < agreed - 3:
            raise SubmitRefused("node not synced (at %s, need >= %s); block would orphan"
                                % (node.last_block, agreed - 3))


# ------------------------------------------------------------------------------------- dry-run admission
class _NullLog:
    def warning(self, *a, **k):
        pass

    info = debug = error = warning


def probe_transactions(node, txs, peer_ip, db):
    """READ-ONLY mempool admission dry run (bitcoind ``testmempoolaccept``): runs the REAL ``Mempool.merge``
    validation — format, timestamp window, signature (same fork-aware verify_tx_signature + pubkey registry),
    ledger/mempool duplicate, balance incl. pending debits and coinbase maturity, fee — against a throwaway
    copy of the live pool, so nothing is ever inserted into (or frozen in) the real mempool. Txs are probed
    in order against the same copy, so later ones see earlier ones' pending debits (a package).

    Returns one ``(allowed, reason)`` per tx. ``txs`` are 8-field wire tuples (stringified here)."""
    import mempool as mp
    live = mp.MEMPOOL
    if live is None:
        raise RuntimeError("mempool not ready")
    probe = mp.Mempool(_NullLog(), config=live.config, db_lock=live.db_lock, testnet=live.testnet,
                       node=getattr(live, "node", None) or node)
    for attr in ("fork_height", "pk_registry", "base_fee", "fee_post_fork"):
        setattr(probe, attr, getattr(live, attr, None))
    with live.lock:
        probe.pool = live.pool.copy()
    out = []
    for tx in txs:
        result = probe.merge([[str(f) for f in tx]], peer_ip, db, False, True)
        result = [str(x) for x in (result or [])]
        if "Success" in result:
            out.append((True, ""))
        else:
            # the last message is the rejection reason (merge appends progress lines before it)
            reasons = [x for x in result if not x.startswith(("Mempool merging started", "Mempool: Received address"))]
            out.append((False, reasons[-1] if reasons else "rejected"))
    return out
