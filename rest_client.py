"""
REST client for peer-to-peer block fetching over HTTP — the modern, parallel alternative to the
serial, blocking socket sync in ``connections.py``.

Two things a node does with a peer's REST API:

  1. **Capability discovery.** Fetch ``GET /api/capabilities``. If it answers, the peer is
     REST-capable and we learn its real REST port + negotiable codecs; if it's unreachable the peer
     simply isn't REST-capable ("if the API is inaccessible, it doesn't exist") and we fall back to
     the socket protocol.
  2. **Parallel block fetch.** Pull ``GET /api/blocks/range/{start}/{end}`` in concurrent chunks with
     gzip transport compression, so catch-up latency is the slowest chunk rather than the sum of a
     serial walk. This is the performance fix for block getting.

Stdlib only (``urllib`` + ``ThreadPoolExecutor``) — no aiohttp/requests dependency. Fails soft: any
HTTP/parse error returns ``None`` (discovery) or raises a clear error (fetch) so the caller can fall
back to socket sync rather than stalling.
"""
import concurrent.futures
import json
import urllib.request
import zlib

DEFAULT_TIMEOUT = 10
DEFAULT_CHUNK = 100      # blocks per HTTP request
DEFAULT_WORKERS = 8      # concurrent requests
# Peer responses are untrusted: cap the raw body AND the gzip-decompressed body (a tiny gzip bomb otherwise
# inflates to gigabytes). Matches the socket protocol's framing cap (connections.MAX_PAYLOAD).
MAX_RESPONSE_BYTES = 100 * 1024 * 1024
MAX_DECOMPRESSED_BYTES = 100 * 1024 * 1024


class ResponseTooLarge(ValueError):
    pass


def _read_body(r, max_bytes=MAX_RESPONSE_BYTES, max_decompressed=MAX_DECOMPRESSED_BYTES):
    """Read an HTTP response body with hard caps on the wire size and on the gzip-inflated size."""
    raw = r.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise ResponseTooLarge("peer response exceeds %d bytes" % max_bytes)
    if r.headers.get("Content-Encoding") == "gzip":
        raw = gunzip_capped(raw, max_decompressed)
    return raw


def gunzip_capped(data, max_len=MAX_DECOMPRESSED_BYTES):
    """gzip-decompress ``data`` producing at most ``max_len`` bytes; raise if the stream would inflate
    beyond that (bomb) or is truncated/corrupt."""
    d = zlib.decompressobj(16 + zlib.MAX_WBITS)
    out = d.decompress(data, max_len)
    if d.unconsumed_tail:
        raise ResponseTooLarge("decompressed peer response exceeds %d bytes" % max_len)
    if not d.eof:
        raise ValueError("truncated gzip response")
    return out


def base_url(host, port):
    return "http://{}:{}/api".format(host, int(port))


def _get_json(url, timeout=DEFAULT_TIMEOUT):
    """GET ``url`` advertising gzip, transparently decompress, and parse JSON."""
    req = urllib.request.Request(url, headers={"Accept-Encoding": "gzip"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = _read_body(r)
    return json.loads(raw.decode("utf-8"))


def get_capabilities(host, port, timeout=DEFAULT_TIMEOUT):
    """A peer's capability dict, or ``None`` if its REST API is unreachable (=> not REST-capable)."""
    try:
        return _get_json(base_url(host, port) + "/capabilities", timeout=timeout)
    except Exception:
        return None


def is_rest_capable(host, port, timeout=DEFAULT_TIMEOUT):
    """True iff the peer serves the REST API — reachability is itself the capability test."""
    return get_capabilities(host, port, timeout=timeout) is not None


def get_height(host, port, timeout=DEFAULT_TIMEOUT):
    """The peer's current block height (from /api/status), or ``None`` if unreachable."""
    try:
        return _get_json(base_url(host, port) + "/status", timeout=timeout).get("blocks")
    except Exception:
        return None


def get_difficulty(host, port, timeout=DEFAULT_TIMEOUT):
    """A peer's current difficulty descriptor from ``GET /api/difficulty``, or ``None`` if its REST API
    is unreachable / not REST-capable (cf. ``get_height``). Returns the raw dict
    ``{"difficulty", "diff_block_previous", "block_height", ...}`` — the divergence detector reads
    ``difficulty`` (peer-derived from that peer's OWN misc history, the independent reference) and
    ``block_height`` (to keep only height-matched samples). Fail-soft: any HTTP/parse error -> None,
    so one dead/slow peer never stalls or biases the poll."""
    try:
        d = _get_json(base_url(host, port) + "/difficulty", timeout=timeout)
        if not d or d.get("difficulty") is None:
            return None
        return d
    except Exception:
        return None


def fetch_range(host, port, start, end, timeout=DEFAULT_TIMEOUT):
    """Blocks in the inclusive ``[start, end]`` height range as a list of
    ``{"block_height", "transactions"}`` dicts, ascending. Raises on HTTP/parse error."""
    blocks = []
    while start <= end:                       # a peer ends a large answer early; `end` says where
        data = _get_json("{}/blocks/range/{}/{}".format(base_url(host, port), int(start), int(end)),
                         timeout=timeout)
        blocks += data.get("blocks", [])
        if not start <= int(data.get("end", end)) < end:
            break
        start = int(data["end"]) + 1
    return blocks


def parallel_fetch(host, port, start, end, chunk=DEFAULT_CHUNK, workers=DEFAULT_WORKERS,
                   timeout=DEFAULT_TIMEOUT):
    """Fetch ``[start, end]`` as concurrent chunks and return all blocks sorted by height.

    Wall-clock is the slowest chunk, not the serial sum — the win over socket sync. A chunk that
    fails propagates its exception (the caller decides whether to retry that span or fall back)."""
    if end < start:
        return []
    spans = [(s, min(s + chunk - 1, end)) for s in range(start, end + 1, chunk)]
    blocks = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(workers, len(spans)))) as pool:
        for chunk_blocks in pool.map(lambda se: fetch_range(host, port, se[0], se[1], timeout), spans):
            blocks.extend(chunk_blocks)
    blocks.sort(key=lambda b: b["block_height"])
    return blocks


# --- headers-first quick sync ------------------------------------------------------------------
# Bitcoin-style: pull the cheap header chain first (height/hash, tiny), validate that it is
# contiguous and that each body re-hashes to its header, THEN pull full bodies in parallel. The
# header pass makes catch-up bandwidth-cheap and lets a client commit to a target chain before
# spending bandwidth on bodies.

def fetch_headers(host, port, start, end, timeout=DEFAULT_TIMEOUT):
    """Compact block headers in ``[start, end]`` (``{block_height, block_hash, timestamp, txs}``)."""
    data = _get_json("{}/headers/range/{}/{}".format(base_url(host, port), int(start), int(end)),
                     timeout=timeout)
    return data.get("headers", [])


def fetch_sync_range(host, port, start, end, timeout=DEFAULT_TIMEOUT):
    """Blocks in ``[start, end]`` as CONSENSUS-FAITHFUL digester tuples. Prefers the compact BINARY
    transport (``?format=binary`` -> sync_codec, ~30-40% of JSON); auto-falls back to ``?format=sync``
    JSON against a peer that doesn't serve binary. Either way the public key is kept base64-encoded as
    stored, so each block feeds straight to the digester / re-hash without corrupting the signed bytes.
    One request: where the blocks are large the peer ends the answer before ``end``."""
    # try the compact binary transport first
    try:
        url = "{}/blocks/range/{}/{}?format=binary".format(base_url(host, port), int(start), int(end))
        req = urllib.request.Request(url, headers={"Accept-Encoding": "gzip"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            ctype = (r.headers.get("Content-Type") or "")
            raw = _read_body(r)
        if "octet-stream" in ctype:
            import sync_codec
            return sync_codec.decode_blocks(raw)
    except Exception:
        pass  # older peer / no binary support -> JSON sync fallback below
    data = _get_json("{}/blocks/range/{}/{}?format=sync".format(base_url(host, port), int(start), int(end)),
                     timeout=timeout)
    return data.get("blocks", [])


def parallel_fetch_sync(host, port, start, end, chunk=DEFAULT_CHUNK, workers=DEFAULT_WORKERS,
                        timeout=DEFAULT_TIMEOUT):
    """Concurrent ``fetch_sync_range`` over ``[start, end]``; all blocks sorted ascending by height. There are
    gaps where a peer ended a chunk early."""
    if end < start:
        return []
    spans = [(s, min(s + chunk - 1, end)) for s in range(start, end + 1, chunk)]
    blocks = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(workers, len(spans)))) as pool:
        for chunk_blocks in pool.map(lambda se: fetch_sync_range(host, port, se[0], se[1], timeout), spans):
            blocks.extend(chunk_blocks)
    blocks.sort(key=lambda b: b["block_height"])
    return blocks


def blocks_to_digester(sync_blocks):
    """Map ``?format=sync`` blocks to ``digest_block``'s input shape: a list of blocks, each a list of
    tx tuples already in consensus field order. (The faithful tuples need no further conversion.)"""
    return [b["transactions"] for b in sync_blocks]


def headers_are_contiguous(headers, start):
    """True iff ``headers`` is exactly ``start, start+1, … `` with a hash on every entry — the cheap
    linkage pre-check before committing bandwidth to bodies."""
    want = start
    for h in headers:
        if h.get("block_height") != want or not h.get("block_hash"):
            return False
        want += 1
    return len(headers) > 0
