"""doc/43 — peer-to-peer ledger snapshot (decentralized rapid bootstrap), DB-DIRECT from the LMDB ledger.

The ledger is ONE LMDB environment (``block_store.BlockStore``); a snapshot is that whole env. It is
generated ON DEMAND straight from the live database and streamed to the requester — no pre-built file, no
operator cron, and no doubled copy of the ledger on disk. LMDB's ``env.copyfd`` writes an MVCC-consistent,
compacted image directly to the response socket, consistent even while the node keeps writing. Both halves
are ON by default:

  * SERVE  (``node.snapshot_serve``): ``GET /api/snapshot/info`` reports ``{db_direct, height, tip_hash}``
    read O(1) from the live ledger's tip; ``GET /api/snapshot`` streams the env image via copyfd.
  * FETCH  (``node.bootstrap_p2p``): a fresh node streams a peer's env into a temporary dir next to its ledger,
    proves it, and only then does ``chain_ops.bootstrap`` install it.

Trust model: nothing in the stream is believed. The ledger checkpoint (``ledger_checkpoint``) commits to every row up
to its height, and exactly that much of a snapshot is taken: ``build`` reads those rows, puts each in its one canonical
form, digests that form and writes the same rows into a NEW ledger, which derives every index itself. Nothing else of
the peer's env is ever used, so there is nothing else to check. The result counts only if the digest is the committed
one. The blocks above the checkpoint come through the ordinary sync, so there is one validator and no second, weaker
proof for recent blocks. ``_download`` bounds size, disk and time. ``build`` runs in a child process, because a
malformed env may crash liblmdb.
"""
import hashlib
import json
import multiprocessing
import os
import random
import shutil
import time
import urllib.request

import amounts
import fork
import ledger_checkpoint
import ledger_genesis
from block_store import AMOUNT, FEE, HASH, REWARD, SCHEMA, TS, BlockStore, _hk, _uh, _unpack, numeric, text, units

MAX_SNAPSHOT_BYTES = 64 * 1024 ** 3   # hard cap on a streamed env (``node.snapshot_max_bytes`` overrides)
DISK_RESERVE = 2 * 1024 ** 3          # free space a download must always leave
MIN_RATE = 256 * 1024                 # bytes/s a snapshot stream must average, on both ends of it
RATE_GRACE_S = 120                    # ... once this much time has passed
MAX_ATTEMPTS = 3                      # snapshot sources tried before giving up
BUILD_SILENCE_S = 3600                # a build that reports nothing for this long is stuck


class SnapshotRefused(ValueError):
    pass


class Stopped(Exception):
    """The node is shutting down."""


def _ledger(node):
    """The node's ledger ``BlockStore`` (``node.ledger``; ``node.block_store`` is the same object)."""
    return getattr(node, "ledger", None) or getattr(node, "block_store", None)


# --- DB-direct serve (doc/43 stage 2: on-demand, no pre-built file) --------------------------------
def db_snapshot_info(node):
    """The manifest for a DB-DIRECT snapshot served straight from this node's live LMDB ledger, or ``None``
    if the node has no ledger open yet (or it is empty) — then there is nothing to serve. Reads only the
    store's tip — O(1), no scan, no file. The tip block_hash lets a fetcher fast-reject a truncated/forged
    stream (the history is proven separately: see the module docstring)."""
    bs = _ledger(node)
    if bs is None:
        return None
    try:
        tip = bs.tip()
        if tip is None:
            return None
        tip_hash = bs.block_hash(tip)
    except Exception:
        return None
    if tip_hash is None:
        return None
    return {"available": True, "db_direct": True, "format": "lmdb",
            "height": int(tip), "tip_hash": tip_hash}


def stream_db_snapshot(node, fileobj):
    """Stream the live ledger env as a consistent, compacted MVCC image to ``fileobj`` (the response
    socket) — no pre-built file, no doubled copy on disk. The caller MUST have flushed any buffered
    bytes (HTTP headers) on ``fileobj`` first; copyfd writes the raw fd."""
    _ledger(node).stream_snapshot(fileobj)


# --- fetch side (a bootstrapping node pulling from peers) ------------------------------------------
def _get_json(url, timeout, max_bytes=64 * 1024):
    req = urllib.request.Request(url, headers={"Accept": "application/json", "Accept-Encoding": "identity"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise SnapshotRefused(f"manifest exceeds {max_bytes} bytes")
    return json.loads(raw.decode("utf-8"))


def _download(url, dest, timeout, max_bytes=MAX_SNAPSHOT_BYTES, size=None, sha256=None, stopping=lambda: False):
    """Stream ``url`` into the NEW file ``dest``, bounded in size, disk use and time. The declared size
    (manifest ``size`` / Content-Length) and ``sha256`` (manifest) are enforced when the peer states them;
    the current DB-direct stream states neither, so its integrity rests on ``build``."""
    req = urllib.request.Request(url, headers={"Accept-Encoding": "identity"})
    tmp = dest + ".part"
    digest, got, t0 = hashlib.sha256(), 0, time.monotonic()

    def free():
        return shutil.disk_usage(os.path.dirname(dest)).free - DISK_RESERVE

    with urllib.request.urlopen(req, timeout=timeout) as r:
        declared = r.headers.get("Content-Length")
        sizes = {int(v) for v in (declared, size) if v is not None}
        if len(sizes) > 1:
            raise SnapshotRefused(f"contradicting snapshot sizes {sorted(sizes)}")
        want = sizes.pop() if sizes else None
        if want is not None and (want <= 0 or want > max_bytes or want > free()):
            raise SnapshotRefused(f"declared size {want} exceeds the cap ({max_bytes}) or the free disk space")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "wb") as f:
            checked = 0
            while True:
                if stopping():
                    raise Stopped
                b = r.read(1 << 20)
                if not b:
                    break
                got += len(b)
                if got > (max_bytes if want is None else want):
                    raise SnapshotRefused(f"stream exceeds {max_bytes if want is None else want} bytes")
                if got - checked >= (64 << 20) or not checked:
                    checked = got
                    if free() < len(b):
                        raise SnapshotRefused("not enough free disk space for the snapshot")
                late = time.monotonic() - t0 - RATE_GRACE_S
                if late > 0 and got < late * MIN_RATE:
                    raise SnapshotRefused(f"peer too slow ({got} bytes in {int(late + RATE_GRACE_S)} s)")
                digest.update(b)
                f.write(b)
            f.flush()
            os.fsync(f.fileno())
    if want is not None and got != want:
        raise SnapshotRefused(f"truncated snapshot: {got} of {want} bytes")
    if sha256 and digest.hexdigest() != str(sha256).lower():
        raise SnapshotRefused("snapshot sha256 mismatch")
    os.replace(tmp, dest)
    return dest


def candidates(node):
    """(host, rest_port) peers to try. Explicit ``bootstrap_p2p_peers`` (["host:port", ...]) wins; otherwise
    best-effort from the known peers paired with this node's REST port (a homogeneous fleet)."""
    out = []
    for e in (getattr(node, "bootstrap_p2p_peers", None) or []):
        s = str(e)
        if ":" in s:
            h, p = s.rsplit(":", 1)
            try:
                out.append((h, int(p)))
            except ValueError:
                pass
    if out:
        return out
    port = int(getattr(node, "rest_api_port", 0) or 0)
    if port:
        peers = getattr(node, "peers", None)
        try:
            ips = list(getattr(peers, "peer_dict", {}).keys()) if peers else []
            if not ips and peers:                # at first boot only the peer file knows any peers
                ips = list(peers.peers_get(peers.peerfile).keys())
        except Exception:
            ips = []
        out = [(ip, port) for ip in ips[:20]]
    return out


def _discard_dir(dest_dir):
    try:
        if os.path.islink(dest_dir):
            os.unlink(dest_dir)
        else:
            shutil.rmtree(dest_dir)
    except OSError:
        pass


def _check_complete(dest_dir):
    """Every page the env's meta page refers to must be in the file: touching a missing one through the map
    is a SIGBUS, not an error."""
    import lmdb
    env = lmdb.open(dest_dir, readonly=True, lock=False, max_dbs=0)
    try:
        need = (env.info()["last_pgno"] + 1) * env.stat()["psize"]
    finally:
        env.close()
    have = os.path.getsize(os.path.join(dest_dir, "data.mdb"))
    if have < need:
        raise SnapshotRefused(f"truncated env: {have} of {need} bytes")


def _canonical(row):
    """The one form a ledger row has in this node's ledger, whatever the peer stored (``block_digest`` commits to its
    fields only as text and units)."""
    def money(v):
        u = units(v)
        return u if amounts.LEDGER_INTEGER else numeric(amounts.from_units(u))
    row = [text(v) for v in row]
    row[TS] = numeric("%.2f" % float(row[TS]))
    for i in (AMOUNT, FEE, REWARD):
        row[i] = money(numeric(row[i]))
    return row


def committed_blocks(store, checkpoint, progress=None):
    """Yield ``(height, block_hash, rows)`` for blocks 1..checkpoint.height of the untrusted ``store``, the rows in their
    canonical form. Raises ``SnapshotRefused``, after the last one at the latest, unless they are the committed
    history."""
    top = checkpoint.height
    if store.schema() != SCHEMA:
        raise SnapshotRefused(f"store schema {store.schema()}, need {SCHEMA}")
    if store.block_hash(top) != checkpoint.block_hash:
        raise SnapshotRefused(f"block {top} is not the checkpoint block")
    state, want = ledger_checkpoint.EMPTY, 1
    with store.store.txn() as txn:
        for k, v in txn.range(store.blocks, start=_hk(1), end=_hk(top + 1)):
            height, record = _uh(k), _unpack(v)
            rows = store._expand(txn, height, record)
            if height != want or not rows:
                break
            if any(isinstance(t, (bytes, bytearray, memoryview)) != fork.is_post_fork(checkpoint.fork_height, height)
                   for t in record["t"]):
                raise SnapshotRefused(f"block {height}: stored in the wrong fork's format")
            rows = [[height] + _canonical(r)[1:] for r in rows]
            state = ledger_checkpoint.extend(state, ledger_checkpoint.block_digest(height, rows))
            yield height, rows[0][HASH], rows
            want += 1
            if progress and height % ledger_checkpoint.BATCH == 0:
                progress(f"{height} of {top} blocks")
    if want != top + 1:
        raise SnapshotRefused(f"block {want} is missing or empty")
    if state.hex() != checkpoint.digest:
        raise SnapshotRefused(f"the history up to block {top} is not the committed one")


def build(src_dir, dest_dir, checkpoint, allocations, integer_amounts, progress=None):
    """Write the committed history found in the env ``src_dir`` into a new ledger at ``dest_dir``. If this raises,
    ``dest_dir`` holds no ledger a node would open."""
    amounts.LEDGER_INTEGER = integer_amounts          # a spawned process starts with the default
    _check_complete(src_dir)
    src = BlockStore(src_dir, readonly=True, sync=False)
    try:
        dest = BlockStore(dest_dir, sync=False)
        try:
            dest.import_chain(committed_blocks(src, checkpoint, progress), checkpoint.difficulty, allocations,
                              fork_height=checkpoint.fork_height, batch=ledger_checkpoint.BATCH)
            if progress:
                progress("writing it to disk")
            dest.sync()
        finally:
            dest.close()
    finally:
        src.close()


def _child(tx, fn, args):
    try:
        result = ("done", fn(*args, progress=lambda what: tx.send(("progress", what))))
    except BaseException as e:
        result = ("failed", f"{type(e).__name__}: {e}")
    tx.send(result)
    tx.close()


def _isolated(fn, *args, log=None, stopping=lambda: False):
    """Run ``fn(*args, progress=...)`` in a process of its own; ``fn`` is a module-level function. An exception, a crash
    or a long silence there raises ``SnapshotRefused`` here."""
    ctx = multiprocessing.get_context("spawn")        # the one start method every platform has
    rx, tx = ctx.Pipe(duplex=False)
    proc = ctx.Process(target=_child, args=(tx, fn, args), daemon=True)
    proc.start()
    tx.close()
    heard = logged = time.monotonic()
    try:
        while True:
            if stopping():
                raise Stopped
            if not rx.poll(1.0):
                if time.monotonic() - heard > BUILD_SILENCE_S:
                    raise SnapshotRefused("building the ledger got stuck")
                continue
            try:
                kind, what = rx.recv()
            except EOFError:
                proc.join()
                raise SnapshotRefused(f"the build process died (exit code {proc.exitcode}): malformed env")
            heard = time.monotonic()
            if kind == "failed":
                raise SnapshotRefused(what)
            if kind == "done":
                return what
            if log and heard - logged >= 60:
                logged = heard
                log.warning(f"Status: ledger snapshot: {what}")
    finally:
        if proc.is_alive():
            proc.join(5)
        if proc.is_alive():
            proc.kill()
            proc.join()
        rx.close()


def fetch_db_from_peers(node, cands, dest_dir, timeout=300, info_timeout=8):
    """Stream a snapshot that reaches the network's checkpoint from one of ``cands`` and build a ledger from it in
    ``dest_dir`` (module docstring). A refused source is dropped and the next one tried, up to MAX_ATTEMPTS. Returns
    ``dest_dir``, now holding exactly the committed history, or None with nothing left there. Never raises."""
    log = node.logger.app_log
    peer_dir = dest_dir + ".peer"
    for d in (dest_dir, peer_dir):               # left by a killed attempt
        _discard_dir(d)
    checkpoint = ledger_checkpoint.of(node)
    if checkpoint is None:
        return None

    def stopping():
        return getattr(node, "IS_STOPPING", False)
    offers = []
    for host, port in cands:
        if stopping():
            return None
        try:
            info = _get_json(f"http://{host}:{port}/api/snapshot/info", info_timeout)
            if info.get("available") and info.get("db_direct") and int(info["height"]) >= checkpoint.height:
                offers.append((host, port, info))
        except Exception:
            continue
    random.shuffle(offers)                       # any of them will do: spread the load
    for host, port, info in offers[:MAX_ATTEMPTS]:
        built = False
        try:
            log.warning(f"Status: ledger snapshot from {host}:{port}: downloading")
            os.makedirs(peer_dir)
            env = _download(f"http://{host}:{port}/api/snapshot", os.path.join(peer_dir, "data.mdb"), timeout,
                            max_bytes=int(getattr(node, "snapshot_max_bytes", None) or MAX_SNAPSHOT_BYTES),
                            size=info.get("size"), sha256=info.get("sha256"), stopping=stopping)
            if shutil.disk_usage(peer_dir).free - DISK_RESERVE < os.path.getsize(env):
                raise SnapshotRefused("not enough free disk space to build the ledger from the snapshot")
            log.warning(f"Status: ledger snapshot: proving every block up to {checkpoint.height} and building the "
                        f"ledger from them (this takes a while)")
            _isolated(build, peer_dir, dest_dir, checkpoint, ledger_genesis.allocations(node), amounts.LEDGER_INTEGER,
                      log=log, stopping=stopping)
            try:                                 # reader slots of that process, not part of the ledger
                os.unlink(os.path.join(dest_dir, "lock.mdb"))
            except OSError:
                pass
            built = True
            return dest_dir
        except Stopped:
            return None
        except Exception as e:
            log.warning(f"Status: ledger snapshot from {host}:{port} refused: {e}")
        finally:
            _discard_dir(peer_dir)
            if not built:
                _discard_dir(dest_dir)
    return None
