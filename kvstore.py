"""
Key/value store abstraction over LMDB (doc/36).

ONE small interface + an ``open_store`` factory, used by the ledger (``block_store``) and the
tokens/aliases plugin store (``token_index``):

    store = open_store("lmdb", path, dbs=["blocks", "diff"], map_size=64 * KVStore.GIB)
    store = open_store("mdbx", path, dbs=[...])          # the day an MDBX binding is pinned

  * ``txn(write=False)`` — a read snapshot. Many concurrent (LMDB MVCC).
  * ``txn(write=True)``  — the single writer. Short-lived, per block.
  * ``write(fn)``        — run ``fn(txn)`` in a write txn, retried whole if the map was full and could grow.
  * ``range`` / ``iterate`` — ordered cursor scans (``set_range``).

The LMDB wrapper is a THIN passthrough: ``KVTxn`` holds the raw ``lmdb.Transaction`` and forwards
``get``/``put``/``delete`` straight to it with no per-op allocation or copy.

Codec centralizes (de)serialization: msgpack, with a JSON fallback.

Deps: ``lmdb``, ``msgpack`` (optional — JSON fallback). ``mdbx`` imported lazily, optional.
"""
from __future__ import annotations

import errno
import os
import shutil
import socket
import struct
import threading
import time


# --------------------------------------------------------------------------- store paths
def store_path(ledger_path, name):
    """Path of a derived LMDB store, NAMESPACED BY LEDGER FILENAME — ``<name>-<ledger>``.

    Every store is namespaced per ledger name, so mainnet (``static/ledger.db`` -> ``blockstore-ledger.db``),
    testnet and regnet (``static/regmode.db`` -> ``blockstore-regmode.db``) never share a directory — a
    regnet run can never hand its blocks to a mainnet node, nor wipe a mainnet store (the doc/18
    pollution class).
    """
    base = os.path.basename(str(ledger_path)) or "ledger.db"
    return os.path.join(os.path.dirname(str(ledger_path)) or ".", "%s-%s" % (name, base))


# --------------------------------------------------------------------------- Codec
class Codec:
    """Centralized key/value (de)serialization. Default value codec is msgpack with the SAME
    JSON-fallback the existing stores use (so on-disk bytes are identical). Keys are passed through
    as raw bytes — stores own their own key encoding (big-endian height, txid bytes, ...) and the KV
    layer never reinterprets them, which keeps ordered range scans engine-independent.

    NOTE: unpack uses ``strict_map_key=False`` INTENTIONALLY and uniformly for every migrated store — it
    only relaxes msgpack's rejection of non-str/bytes map keys, has no effect on the list/scalar values the
    current stores hold, and keeps the codec tolerant for stores whose
    values may use integer-keyed maps. It does not change packed bytes, so on-disk parity is unaffected. [review]"""

    try:
        import msgpack as _msgpack  # noqa: N801

        @staticmethod
        def pack(obj):
            return Codec._msgpack.packb(obj, use_bin_type=True)

        @staticmethod
        def unpack(buf):
            return Codec._msgpack.unpackb(buf, raw=False, strict_map_key=False)

        backend = "msgpack"
    except ImportError:  # pragma: no cover - JSON fallback when msgpack is missing
        import json as _json

        @staticmethod
        def pack(obj):
            return Codec._json.dumps(obj, separators=(",", ":")).encode()

        @staticmethod
        def unpack(buf):
            return Codec._json.loads(buf)

        backend = "json"

    # height key helpers — the convention shared by every height-keyed projection
    @staticmethod
    def hkey(height):
        return struct.pack(">Q", int(height))

    @staticmethod
    def unhkey(key):
        return struct.unpack(">Q", bytes(key))[0]


# --------------------------------------------------------------------------- interface
class KVTxn:
    """Transaction handle. Subclassed thinly per backend. The method shape is the audit's:

        get(db, key) -> bytes | None
        put(db, key, val)
        delete(db, key) -> bool
        range(db, start, end, reverse=False) -> iter of (key, val), key-ordered
        iterate(db, prefix=b"") -> iter of (key, val)
    """

    def get(self, db, key):  # pragma: no cover - abstract
        raise NotImplementedError

    def put(self, db, key, val):  # pragma: no cover
        raise NotImplementedError

    def delete(self, db, key):  # pragma: no cover
        raise NotImplementedError

    def range(self, db, start=None, end=None, reverse=False):  # pragma: no cover
        raise NotImplementedError

    def iterate(self, db, prefix=b""):  # pragma: no cover
        raise NotImplementedError

    def count(self, db):  # pragma: no cover
        """Entry count of `db` AS SEEN INSIDE THIS txn (reflects uncommitted puts in the current write
        txn — unlike KVStore.stat which opens a separate read snapshot). Used by stores that assign a
        monotonic id = current entry count within the same write txn (block_store's pubkey dedup)."""
        raise NotImplementedError

    def drop(self, db):  # pragma: no cover
        """Clear ALL entries in `db` (keep the empty sub-db). The drop+re-index rebuild primitive."""
        raise NotImplementedError


class KVStore:
    """Engine-agnostic store. ``open_db(name)`` returns an opaque db-handle; ``txn(write=...)`` is a
    context manager yielding a KVTxn; ``stat`` / ``sync`` / ``close`` round it out."""

    GIB = 1024 ** 3
    Codec = Codec

    def open_db(self, name):  # pragma: no cover - abstract
        raise NotImplementedError

    def txn(self, write=False):  # pragma: no cover
        raise NotImplementedError

    def write(self, fn):
        """Run ``fn(txn)`` in one write txn and return its result. The engine may abort and re-run it, so
        ``fn`` must not leave side effects outside the txn."""
        with self.txn(write=True) as txn:
            return fn(txn)

    def stat(self, db=None):  # pragma: no cover
        raise NotImplementedError

    def sync(self):  # pragma: no cover
        raise NotImplementedError

    def copy_to(self, dst_path, compact=True):  # pragma: no cover
        """Consistent ONLINE copy of the whole store into ``dst_path`` (created/cleared by the backend),
        usable WHILE a writer is active (LMDB ``env.copy`` — MVCC-consistent). ``compact`` drops free
        pages. The copy is an LMDB subdir with data.mdb, readable by reopening at ``dst_path``."""
        raise NotImplementedError

    def copy_to_fileobj(self, fileobj, compact=True):  # pragma: no cover
        """Stream a consistent ONLINE copy of the whole store straight to a writable binary file object
        (an HTTP socket, a pipe) WITHOUT materializing an intermediate file on disk — the on-demand,
        no-doubled-file variant of ``copy_to`` (doc/43 DB-direct snapshot serving). MVCC-consistent while
        a writer is active, exactly like ``copy_to``. The streamed bytes are the backend's native env
        image: re-openable by writing them to the backend's on-disk file (LMDB: ``<dir>/data.mdb``) and
        reopening the same backend there. The caller MUST flush any buffered writes on ``fileobj`` first
        (the copy bypasses Python-level buffering by writing to the raw fd). Only the LMDB backend
        implements it (``env.copyfd``); other backends raise NotImplementedError so the caller falls back."""
        raise NotImplementedError

    def close(self):  # pragma: no cover
        raise NotImplementedError

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


# --------------------------------------------------------------------------- LMDB backend
class _LmdbDb:
    """A named sub-db. py-lmdb invalidates its handles whenever the map is resized, so callers hold this and the
    store swaps ``raw`` underneath. ``raw`` is None for a sub-db absent from a read-only store."""

    __slots__ = ("raw",)

    def __init__(self, raw=None):
        self.raw = raw


class _LmdbTxn(KVTxn):
    """THIN passthrough over a live ``lmdb.Transaction``. No per-op allocation or copying — get/put/
    delete forward directly to the raw txn; the only object created is the cursor for range/iterate
    (lazily, only when a scan is requested)."""

    __slots__ = ("_t",)

    def __init__(self, raw_txn):
        self._t = raw_txn

    def get(self, db, key):
        return self._t.get(key, db=db.raw)

    def put(self, db, key, val):
        self._t.put(key, val, db=db.raw)

    def delete(self, db, key):
        return self._t.delete(key, db=db.raw)

    def range(self, db, start=None, end=None, reverse=False):
        # py-lmdb (no buffers) already returns real `bytes` for key/value, so we forward the native
        # cursor iterator directly — NO per-item copy/allocation. Bound checks reuse those same bytes.
        cur = self._t.cursor(db=db.raw)
        if not reverse:
            if start is not None:
                if not cur.set_range(start):
                    return
            elif not cur.first():
                return
            if end is None:
                for kv in cur.iternext(keys=True, values=True):
                    yield kv
            else:
                for k, v in cur.iternext(keys=True, values=True):
                    if k >= end:
                        return
                    yield k, v
        else:
            # reverse: walk from the last key < end down to >= start
            if end is not None:
                if cur.set_range(end):
                    if not cur.prev():     # set_range lands on >= end; step back to < end
                        return
                elif not cur.last():       # everything is < end
                    return
            elif not cur.last():
                return
            it = cur.iterprev(keys=True, values=True)
            if start is None:
                for kv in it:
                    yield kv
            else:
                for k, v in it:
                    if k < start:
                        return
                    yield k, v

    def iterate(self, db, prefix=b""):
        cur = self._t.cursor(db=db.raw)
        if not prefix:
            if not cur.first():
                return
            for kv in cur.iternext(keys=True, values=True):
                yield kv
            return
        if not cur.set_range(prefix):
            return
        for k, v in cur.iternext(keys=True, values=True):
            if not k.startswith(prefix):
                return
            yield k, v

    def count(self, db):
        return self._t.stat(db.raw)["entries"]   # reflects uncommitted puts in this write txn

    def drop(self, db):
        self._t.drop(db.raw, delete=False)   # clear all entries, keep the (empty) sub-db


class StoreFullError(OSError):
    """The store cannot take a write for a LOCAL reason (disk space, or a map that could not be grown)."""

    def __init__(self, message):
        super().__init__(errno.ENOSPC, message)


class _MapGate:
    """Counts the live txns of one env, because LMDB may only resize its map while there are none.

    ``enter``/``leave`` bracket every txn (one uncontended lock each). ``exclusive`` holds NEW outer txns back
    until the live ones drain, for a bounded time. A thread that already has a txn open is never held back, so a
    nested txn cannot deadlock against the resize waiting for its outer one."""

    __slots__ = ("_cond", "_active", "_depth", "_resizing")

    def __init__(self):
        self._cond = threading.Condition(threading.Lock())
        self._active = 0
        self._depth = {}          # thread id -> live txns it opened
        self._resizing = False

    def nested(self):
        return threading.get_ident() in self._depth

    def enter(self):
        """Returns the token ``leave`` needs: a generator's txn may end on another thread than it began on."""
        me = threading.get_ident()
        with self._cond:
            while self._resizing and me not in self._depth:
                self._cond.wait()
            self._active += 1
            self._depth[me] = self._depth.get(me, 0) + 1
        return me

    def leave(self, token):
        with self._cond:
            self._active -= 1
            if self._depth[token] == 1:
                del self._depth[token]
            else:
                self._depth[token] -= 1
            if self._resizing and not self._active:
                self._cond.notify_all()

    def exclusive(self, fn, timeout):
        """Run ``fn`` with no txn alive. False when they did not drain in ``timeout`` (or the caller holds one)."""
        deadline = time.monotonic() + timeout
        with self._cond:
            if threading.get_ident() in self._depth:
                return False
            if not self._cond.wait_for(lambda: not self._resizing, timeout):
                return False
            self._resizing = True
            try:
                if not self._cond.wait_for(lambda: not self._active, max(0, deadline - time.monotonic())):
                    return False
                fn()
                return True
            finally:
                self._resizing = False
                self._cond.notify_all()


class _LmdbTxnCtx:
    """Context manager wrapping ``env.begin`` so the same shape works for read and write txns."""

    __slots__ = ("_store", "_write", "_cm", "_token")

    def __init__(self, store, write):
        self._store = store
        self._write = write

    def __enter__(self):
        store = self._store
        if self._write:
            store._before_write()
        self._token = store._gate.enter()
        try:
            try:
                self._cm = store.env.begin(write=self._write)
            except store._MapResizedError:
                # another process grew the map: adopt its size, then begin again
                store._gate.leave(self._token)
                self._token = None
                store._adopt_map_size()
                self._token = store._gate.enter()
                self._cm = store.env.begin(write=self._write)
            return _LmdbTxn(self._cm.__enter__())
        except BaseException:
            if self._token is not None:
                store._gate.leave(self._token)
            raise

    def __exit__(self, *exc):
        if self._write and exc[0] is not None:
            self._store.cut_streams()            # LMDB cannot abort a write while a copy is being streamed
        try:
            return self._cm.__exit__(*exc)
        finally:
            self._store._gate.leave(self._token)
            if self._write and exc[0] is not None and issubclass(exc[0], self._store._MapFullError):
                self._store._grow_due = True     # the next write txn grows the map first


class LmdbKVStore(KVStore):
    """The map (the env's maximum size, address space only) is opened at a multiple of the data and grown at run
    time before it fills up, so a store never hits a hard limit while the disk has room."""

    MAP_HEADROOM = 4               # map size at open, as a multiple of the data file
    GROW_AT = 0.85                 # used share of the map that triggers growth
    GROW_WAIT = 2                  # seconds a precautionary growth may wait for running txns
    GROW_RETRY = 60                # and how long it then backs off (a snapshot stream runs for minutes)
    FULL_WAIT = 30                 # seconds to wait when the map IS full
    MIN_FREE_DISK = 128 * 1024 ** 2
    DISK_CHECK_SECONDS = 10
    SOCKET_IS_FD = os.name != "nt"

    def __init__(self, path, *, dbs, map_size, readonly=False, sync=True, lock=None):
        import lmdb
        names = list(dbs) if dbs else []
        # lock defaults to (not readonly). A store may force lock=True even when readonly so a separate
        # READER process registers in LMDB's reader table and can read consistently WHILE the node
        # writes (block_store's concurrent-reader integration test relies on exactly this).
        use_lock = (not readonly) if lock is None else bool(lock)
        self.path = path
        self._gate = _MapGate()
        self._streams, self._streams_lock = set(), threading.Lock()   # sockets copy_to_fileobj writes to
        self._MapFullError, self._MapResizedError = lmdb.MapFullError, lmdb.MapResizedError
        self._ReadonlyError = lmdb.ReadonlyError
        self._grow_due = False
        self._no_grow_until = self._disk_checked = 0.0
        self.env = lmdb.open(
            path, subdir=True, max_dbs=max(1, len(names)), map_size=self._round(map_size),
            readonly=readonly, lock=use_lock, sync=sync, metasync=sync, max_readers=2048,
        )
        self._psize = self.env.stat()["psize"]
        roomy = self._round(self.used_size() * self.MAP_HEADROOM)     # not the file size: on Windows that is the map's
        if roomy > self.map_size():
            self.env.set_mapsize(roomy)
        self._dbs = {name: _LmdbDb() for name in names}
        self._bind()

    def _bind(self):
        """(Re)open every sub-db handle."""
        for name, db in self._dbs.items():
            try:
                db.raw = self.env.open_db(name.encode())
            except self._ReadonlyError:
                # a read-only open of a store written before this sub-db existed: it is simply absent
                db.raw = None

    def _set_mapsize(self, size):
        """Only from inside the gate: no txn is alive, and none starts before the handles are bound again."""
        self.env.set_mapsize(size)
        self._bind()

    def open_db(self, name):
        if name not in self._dbs:
            token = self._gate.enter()
            try:
                self._dbs[name] = _LmdbDb(self.env.open_db(name.encode()))
            finally:
                self._gate.leave(token)
        return self._dbs[name]

    def txn(self, write=False):
        return _LmdbTxnCtx(self, write)

    def write(self, fn):
        for _ in range(8):                    # each round at least doubles the map
            try:
                with self.txn(write=True) as txn:
                    return fn(txn)
            except self._MapFullError as e:   # the txn was aborted whole: nothing was written
                self.cut_streams()
                if not self._grow(self.FULL_WAIT):
                    raise StoreFullError("%s: the map (%d MiB) is full and running reads kept it from growing"
                                         % (self.path, self.map_size() >> 20)) from e
        raise StoreFullError("%s: one transaction does not fit a %d MiB map" % (self.path, self.map_size() >> 20))

    # ------------------------------------------------------------------ map size
    @staticmethod
    def _round(size, unit=1 << 20):
        return -(-int(size) // unit) * unit

    def map_size(self):
        return self.env.info()["map_size"]

    def used_size(self):
        """Bytes of the map in use (high-water mark, freed pages included)."""
        return (self.env.info()["last_pgno"] + 1) * self._psize

    def _before_write(self):
        """Refuse a write the disk cannot take, and grow the map ahead of need."""
        now = time.monotonic()
        if now - self._disk_checked > self.DISK_CHECK_SECONDS:
            free = shutil.disk_usage(self.path).free
            if free < self.MIN_FREE_DISK:
                raise StoreFullError("%s: only %d MiB of disk left, not writing (need %d MiB)"
                                     % (self.path, free >> 20, self.MIN_FREE_DISK >> 20))
            self._disk_checked = now
        if (self._grow_due or self.used_size() > self.GROW_AT * self.map_size()) \
                and now >= self._no_grow_until and not self._gate.nested():
            if not self._grow(self.GROW_WAIT):
                self._no_grow_until = time.monotonic() + self.GROW_RETRY

    def _grow(self, timeout):
        size = self.map_size()
        target = self._round(max(size * 2, self.used_size() * 2))

        def resize():
            if self.map_size() <= size:       # else another thread grew it while we waited
                self._set_mapsize(target)
            self._grow_due = False
        return self._gate.exclusive(resize, timeout)

    def _adopt_map_size(self):
        self.cut_streams()
        if not self._gate.exclusive(lambda: self._set_mapsize(0), self.FULL_WAIT):
            raise self._MapResizedError("%s: another process grew the map while reads are running here" % self.path)

    def stat(self, db=None):
        with self.txn() as t:
            return dict(t._t.stat(db=db.raw)) if db is not None else dict(self.env.stat())

    def sync(self):
        self.env.sync(True)

    def copy_to(self, dst_path, compact=True):
        # LMDB's env.copy takes an MVCC snapshot, so it is consistent even while the node writes; a raw cp
        # would capture a mid-write mmap. compact=True drops free pages so the bootstrap is small. The dst
        # must be a fresh empty directory (LMDB subdir convention) — same precondition the snapshot tool had.
        import os
        if os.path.exists(dst_path):
            import shutil
            shutil.rmtree(dst_path)
        os.makedirs(dst_path)
        token = self._gate.enter()
        try:
            self.env.copy(dst_path, compact=compact)
        finally:
            self._gate.leave(token)

    def copy_to_fileobj(self, fileobj, compact=True):
        # LMDB's env.copyfd writes an MVCC-consistent image straight to a file descriptor, so the snapshot
        # streams directly to an HTTP socket with NO intermediate file on disk and NO doubled ledger copy
        # (doc/43 DB-direct serve). It is consistent even while the node keeps writing. The caller must have
        # flushed `fileobj` first — copyfd bypasses Python buffering by writing to the raw fd, so any
        # still-buffered bytes (e.g. HTTP headers) would otherwise land AFTER the env image. compact=True
        # drops free pages so the streamed snapshot is as small as a freshly built one.
        sock = self._stream_socket(fileobj)
        token = self._gate.enter()
        try:
            if sock is None:                     # a plain file or a pipe: it does not stall like a slow client
                self.env.copyfd(fileobj.fileno(), compact=compact)
                return
            with self._streams_lock:
                self._streams.add(sock)
            if self.SOCKET_IS_FD:
                self.env.copyfd(fileobj.fileno(), compact=compact)
            else:
                self._copy_through_pipe(fileobj, compact)
        finally:
            self._gate.leave(token)
            if sock is not None:
                with self._streams_lock:
                    self._streams.discard(sock)
                    if self.SOCKET_IS_FD:
                        sock.close()
                    else:
                        sock.detach()            # the caller's own handle, not a duplicate

    @classmethod
    def _stream_socket(cls, fileobj):
        """A second socket object for the client behind ``fileobj``, to disconnect it with; None if it is no socket."""
        fd = os.dup(fileobj.fileno()) if cls.SOCKET_IS_FD else fileobj.fileno()
        try:
            return socket.socket(fileno=fd)
        except OSError:
            if cls.SOCKET_IS_FD:
                os.close(fd)
            return None

    def _copy_through_pipe(self, fileobj, compact):
        """The image in ``fileobj`` where a socket is no file descriptor copyfd could write to. A client that fails
        closes the pipe, which fails the copy."""
        rfd, wfd = os.pipe()
        failed = []

        def pump():
            with open(rfd, "rb", buffering=0) as r:
                try:
                    while chunk := r.read(1 << 16):
                        view = memoryview(chunk)
                        while view:
                            view = view[fileobj.write(view):]
                except Exception as e:
                    failed.append(e)
        pumping = threading.Thread(target=pump, name="snapshot-pump", daemon=True)
        pumping.start()
        try:
            self.env.copyfd(wfd, compact=compact)
        except Exception as e:
            raise (failed[0] if failed else e)
        finally:
            os.close(wfd)
            pumping.join()
        if failed:
            raise failed[0]

    def cut_streams(self):
        """Disconnect every client a copy is being streamed to. LMDB holds its writer mutex while a copy waits for a
        slow client, so aborting a write, growing the map or closing would wait for that client too."""
        with self._streams_lock:
            for sock in self._streams:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def close(self):
        self.cut_streams()
        self.env.close()


# --------------------------------------------------------------------------- MDBX backend (lazy/optional)
class MdbxKVStore(KVStore):
    """Adapter behind the same factory. The mdbx binding is imported LAZILY so MDBX is a one-arg
    factory choice the day a binding is added — and a clean, actionable error (not an import crash at
    module load) if it isn't installed yet. MDBX is API-compatible with LMDB's cursor model, so once
    a binding exists this reuses the LMDB txn shape almost verbatim; until then it raises on
    construction only."""

    def __init__(self, path, *, dbs, map_size, readonly=False, sync=True, lock=None):
        try:
            import mdbx  # noqa: F401  (libmdbx python binding; optional)
        except ImportError as e:  # pragma: no cover - exercised only without a binding
            raise RuntimeError(
                "mdbx backend requested but no 'mdbx' python binding is installed. "
                "Install one (e.g. libmdbx's python binding) or use backend='lmdb'."
            ) from e
        # When a binding is present, wire it here against the SAME KVTxn shape as LMDB.
        raise NotImplementedError(  # pragma: no cover
            "mdbx binding detected but the adapter wiring is intentionally deferred to the day a "
            "binding is pinned (the seam + factory choice exist now)."
        )


# --------------------------------------------------------------------------- factory
_BACKENDS = {
    "lmdb": LmdbKVStore,
    "mdbx": MdbxKVStore,
}


def open_store(backend, path, *, dbs, map_size=2 * KVStore.GIB, readonly=False, sync=True, lock=None):
    """Open a KVStore on ``backend`` in {lmdb, mdbx}. ``dbs`` is the list of named sub-dbs; ``map_size``
    is the smallest map size (it grows with the data). ``lock`` overrides the default LMDB locking (None => not readonly); set lock=True to
    keep a readonly reader in the reader table while a writer is active. This is the single seam the node's stores construct through,
    so swapping the engine is a one-arg change."""
    try:
        cls = _BACKENDS[backend]
    except KeyError:
        raise ValueError(
            "unknown KV backend %r (choose from %s)" % (backend, ", ".join(sorted(_BACKENDS)))
        )
    return cls(path, dbs=dbs, map_size=map_size, readonly=readonly, sync=sync, lock=lock)
