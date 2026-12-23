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
to its height, and exactly that much of a snapshot is kept. The blocks above it are dropped and come through the
ordinary sync, so there is one validator and no second, weaker proof for recent blocks. ``_download`` bounds size, disk
and time. The rest runs in a child process, because a malformed env may crash liblmdb:
  * ``prove`` compares the digest and what it does not cover (block format, hash and public-key indexes, the
    difficulty the next block builds on),
  * ``rebuild`` drops the blocks above and derives every other index, balances included, from the proven rows.
"""
import hashlib
import json
import os
import random
import shutil
import time
import urllib.request

import fork
import ledger_checkpoint
import ledger_genesis
from block_store import HASH, SCHEMA, BlockStore, _hk, _uh, _unpack, typed_row

MAX_SNAPSHOT_BYTES = 64 * 1024 ** 3   # hard cap on a streamed env (``node.snapshot_max_bytes`` overrides)
DISK_RESERVE = 2 * 1024 ** 3          # free space a download must always leave
MIN_RATE = 256 * 1024                 # bytes/s a snapshot stream must average once RATE_GRACE_S has passed
RATE_GRACE_S = 120
MAX_ATTEMPTS = 3                      # snapshot sources tried before giving up


class SnapshotRefused(ValueError):
    pass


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


def _download(url, dest, timeout, max_bytes=MAX_SNAPSHOT_BYTES, size=None, sha256=None):
    """Stream ``url`` into the NEW file ``dest``, bounded in size, disk use and time. The declared size
    (manifest ``size`` / Content-Length) and ``sha256`` (manifest) are enforced when the peer states them;
    the current DB-direct stream states neither, so its integrity rests on ``prove``."""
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


def _check_public_keys(store, txn):
    """The two halves of the public-key dictionary must agree: later blocks are stored through it."""
    n = -1
    for n, (k, pub) in enumerate(txn.iterate(store.pkr)):
        at = txn.get(store.pk, hashlib.blake2b(bytes(pub), digest_size=32).digest())
        if _uh(k) != n or at is None or _uh(at) != n:
            raise SnapshotRefused(f"public-key index entry {n} is wrong")
    if txn.count(store.pk) != n + 1:
        raise SnapshotRefused("the public-key index has stray entries")


def prove(store, checkpoint, progress=None):
    """Raise ``SnapshotRefused`` unless blocks 1..checkpoint.height of ``store`` are exactly the committed history."""
    top = checkpoint.height
    if store.schema() != SCHEMA:
        raise SnapshotRefused(f"store schema {store.schema()}, need {SCHEMA}")
    if store.block_hash(top) != checkpoint.block_hash:
        raise SnapshotRefused(f"block {top} is not the checkpoint block")
    if store.difficulty(top) != checkpoint.difficulty:
        raise SnapshotRefused(f"difficulty {store.difficulty(top)} at block {top}, must be {checkpoint.difficulty}")

    state, want = ledger_checkpoint.EMPTY, 1
    for lo in range(1, top + 1, ledger_checkpoint.BATCH):
        hi = min(top, lo + ledger_checkpoint.BATCH - 1)
        with store.store.txn() as txn:
            for k, v in txn.range(store.blocks, start=_hk(lo), end=_hk(hi + 1)):
                height, record = _uh(k), _unpack(v)
                rows = store._expand(txn, height, record)
                if height != want or not rows:
                    raise SnapshotRefused(f"block {want} is missing or empty")
                if any(isinstance(t, (bytes, bytearray, memoryview)) != fork.is_post_fork(checkpoint.fork_height, height)
                       for t in record["t"]):
                    raise SnapshotRefused(f"block {height}: stored in the wrong fork's format")
                at = txn.get(store.hashes, store._bh(rows[0][HASH]))
                if at is None or _uh(at) != height:
                    raise SnapshotRefused(f"block {height} is wrongly indexed by its hash")
                state = ledger_checkpoint.extend(
                    state, ledger_checkpoint.block_digest(height, [typed_row(r) for r in rows]))
                want += 1
        if want != hi + 1:
            raise SnapshotRefused(f"block {want} is missing or empty")
        if progress:
            progress(hi, top)
    if state.hex() != checkpoint.digest:
        raise SnapshotRefused(f"the history up to block {top} is not the committed one")
    with store.store.txn() as txn:
        _check_public_keys(store, txn)


def rebuild(node, store, checkpoint, progress=None):
    """Reduce a proven ``store`` to the committed history and build every derived index from its rows."""
    store.truncate(checkpoint.height)
    with store.store.txn() as txn:
        if txn.count(store.hashes) != checkpoint.height:
            raise SnapshotRefused("the block-hash index has stray entries")
    store.set_allocations(ledger_genesis.allocations(node))
    store.reindex(fork_height=checkpoint.fork_height, progress=progress)
    store.sync()


def _prove_and_rebuild(node, dest_dir, checkpoint, log=None):
    """The child-process half of ``fetch_db_from_peers``."""
    last = [time.monotonic()]

    def progress(what):
        def report(h, top):
            if log and time.monotonic() - last[0] >= 60:
                last[0] = time.monotonic()
                log.warning(f"Status: snapshot: {what} block {h} of {top}")
        return report

    _check_complete(dest_dir)
    store = BlockStore(dest_dir, readonly=True, sync=False)
    try:
        prove(store, checkpoint, progress("proving"))
    finally:
        store.close()
    store = BlockStore(dest_dir, sync=False)
    try:
        rebuild(node, store, checkpoint, progress("indexing"))
    finally:
        store.close()


def _isolated(fn, *args):
    """Run ``fn(*args)`` in a forked child and return its result; an exception or a crash there raises
    ``SnapshotRefused`` here."""
    import multiprocessing
    ctx = multiprocessing.get_context("fork")
    rx, tx = ctx.Pipe(duplex=False)

    def child():
        try:
            tx.send((True, fn(*args)))
        except BaseException as e:
            tx.send((False, f"{type(e).__name__}: {e}"))
        finally:
            tx.close()
            os._exit(0)                          # no inherited atexit handlers

    proc = ctx.Process(target=child, daemon=True)
    proc.start()
    tx.close()
    try:
        ok, result = rx.recv()
    except EOFError:
        proc.join()
        raise SnapshotRefused(f"the verifier died (exit code {proc.exitcode}): malformed env")
    finally:
        rx.close()
    proc.join()
    if not ok:
        raise SnapshotRefused(result)
    return result


def fetch_db_from_peers(node, cands, dest_dir, timeout=300, info_timeout=8):
    """Stream a snapshot that reaches the network's checkpoint from one of ``cands`` into ``dest_dir`` and prove it
    (module docstring). A refused source is dropped and the next one tried, up to MAX_ATTEMPTS. Returns ``dest_dir``,
    now holding exactly the committed history, or None with nothing left there. Never raises."""
    log = node.logger.app_log
    checkpoint = ledger_checkpoint.of(node)
    if checkpoint is None:
        return None
    offers = []
    for host, port in cands:
        try:
            info = _get_json(f"http://{host}:{port}/api/snapshot/info", info_timeout)
            if info.get("available") and info.get("db_direct") and int(info["height"]) >= checkpoint.height:
                offers.append((host, port, info))
        except Exception:
            continue
    random.shuffle(offers)                       # any of them will do: spread the load
    for host, port, info in offers[:MAX_ATTEMPTS]:
        _discard_dir(dest_dir)
        try:
            log.warning(f"Status: ledger snapshot from {host}:{port}: downloading")
            os.makedirs(dest_dir)
            _download(f"http://{host}:{port}/api/snapshot", os.path.join(dest_dir, "data.mdb"), timeout,
                      max_bytes=int(getattr(node, "snapshot_max_bytes", None) or MAX_SNAPSHOT_BYTES),
                      size=info.get("size"), sha256=info.get("sha256"))
            log.warning(f"Status: ledger snapshot: proving every block up to {checkpoint.height} and building the "
                        f"indexes (this takes a while)")
            _isolated(_prove_and_rebuild, node, dest_dir, checkpoint, log)
            try:                                 # reader slots of this process, not part of the ledger
                os.unlink(os.path.join(dest_dir, "lock.mdb"))
            except OSError:
                pass
            return dest_dir
        except Exception as e:
            _discard_dir(dest_dir)
            log.warning(f"Status: ledger snapshot from {host}:{port} refused: {e}")
    return None
