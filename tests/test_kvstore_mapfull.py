"""The LMDB map grows before and when it is full, never under a live txn, and never deadlocks doing so."""
import os
import subprocess
import sys
import threading
import time
from collections import namedtuple

import lmdb
import pytest

import kvstore
from block_store import BlockStore
from kvstore import LmdbKVStore, StoreFullError, open_store

MIB = 1024 * 1024
BLOB = b"x" * 100_000


def _open(tmp_path, size=MIB, **kw):
    return open_store("lmdb", str(tmp_path / "kv"), dbs=["d"], map_size=size, sync=False, **kw)


def _fill(s, n, start=0):
    for i in range(start, start + n):
        s.write(lambda t: t.put(s.open_db("d"), b"%08d" % i, BLOB))


def test_grows_ahead_of_need_and_keeps_everything(tmp_path):
    s = _open(tmp_path)
    _fill(s, 60)
    assert s.map_size() > 6 * MIB
    assert s.stat(s.open_db("d"))["entries"] == 60
    s.close()


def test_plain_write_txns_grow_too(tmp_path):
    s = _open(tmp_path)
    db = s.open_db("d")
    for i in range(60):                      # token_index / pool style: no retry wrapper
        with s.txn(write=True) as t:
            t.put(db, b"%08d" % i, BLOB)
    assert s.stat(db)["entries"] == 60
    s.close()


def test_one_txn_larger_than_the_map_is_retried_whole(tmp_path):
    s = _open(tmp_path)
    db = s.open_db("d")
    runs = []

    def big(t):
        runs.append(1)
        for i in range(50):
            t.put(db, b"%08d" % i, BLOB)
        return "done"
    assert s.write(big) == "done"
    assert len(runs) > 1 and s.stat(db)["entries"] == 50
    s.close()


def test_plain_txn_that_overflows_makes_the_next_one_fit(tmp_path):
    s = _open(tmp_path)
    db = s.open_db("d")

    def big():
        with s.txn(write=True) as t:
            for i in range(15):
                t.put(db, b"%08d" % i, BLOB)
    with pytest.raises(lmdb.MapFullError):
        big()
    assert s.stat(db)["entries"] == 0        # aborted whole
    big()
    assert s.stat(db)["entries"] == 15
    s.close()


def test_open_sizes_the_map_from_the_data(tmp_path):
    s = _open(tmp_path)
    _fill(s, 60)
    s.close()
    used = os.path.getsize(tmp_path / "kv" / "data.mdb")
    s = _open(tmp_path)
    assert s.map_size() >= used * LmdbKVStore.MAP_HEADROOM
    s.close()


def test_full_map_with_a_running_reader_fails_clearly_then_recovers(tmp_path, monkeypatch):
    monkeypatch.setattr(LmdbKVStore, "FULL_WAIT", 0.2)
    monkeypatch.setattr(LmdbKVStore, "GROW_WAIT", 0.1)
    s = _open(tmp_path)
    db = s.open_db("d")
    s.write(lambda t: t.put(db, b"a", b"1"))
    held, release = threading.Event(), threading.Event()
    seen = []

    def reader():
        with s.txn() as t:
            held.set()
            release.wait(30)
            seen.append(t.get(db, b"a"))     # its mapping was never pulled away
    th = threading.Thread(target=reader)
    th.start()
    held.wait(5)
    with pytest.raises(StoreFullError, match="full"):
        _fill(s, 20)
    release.set()
    th.join()
    assert seen == [b"1"]
    s._no_grow_until = 0
    _fill(s, 20)
    assert s.stat(db)["entries"] == 21
    s.close()


def test_nested_txn_does_not_deadlock_a_pending_resize(tmp_path):
    s = _open(tmp_path)
    db = s.open_db("d")
    s.write(lambda t: t.put(db, b"a", b"1"))
    held, waiting = threading.Event(), threading.Event()
    out = []

    def outer():
        with s.txn():
            held.set()
            waiting.wait(5)
            time.sleep(0.2)                  # the resize is now waiting for us
            with s.txn() as inner:
                out.append(inner.get(db, b"a"))
    th = threading.Thread(target=outer)
    th.start()
    held.wait(5)
    waiting.set()
    assert s._grow(5) is True
    th.join(5)
    assert out == [b"1"] and s.map_size() == 2 * MIB
    s.close()


def test_generator_finished_on_another_thread_releases_the_gate(tmp_path):
    s = _open(tmp_path)
    db = s.open_db("d")
    s.write(lambda t: [t.put(db, b"%d" % i, b"v") for i in range(5)])

    def scan():
        with s.txn() as t:
            yield from t.range(db)
    g = scan()
    th = threading.Thread(target=lambda: next(g))
    th.start()
    th.join()
    assert s._grow(0.05) is False            # still open
    g.close()
    assert not s._gate._depth and s._grow(1) is True
    s.close()


def test_growth_under_concurrent_readers(tmp_path):
    s = _open(tmp_path)
    db = s.open_db("d")
    s.write(lambda t: t.put(db, b"a", BLOB))
    stop, errors = threading.Event(), []

    def read():
        while not stop.is_set():
            try:
                with s.txn() as t:
                    assert t.get(db, b"a") == BLOB
                    assert all(v == BLOB for _k, v in t.range(db))
            except Exception as e:
                errors.append(e)
                return
    ths = [threading.Thread(target=read) for _ in range(6)]
    for t in ths:
        t.start()
    _fill(s, 80)
    stop.set()
    for t in ths:
        t.join()
    assert not errors and s.stat(db)["entries"] == 81
    s.close()


def test_reader_adopts_a_map_grown_by_another_process(tmp_path):
    s = _open(tmp_path, lock=True)
    db = s.open_db("d")
    s.write(lambda t: t.put(db, b"a", b"1"))
    code = ("import sys; from kvstore import open_store\n"
            "s = open_store('lmdb', sys.argv[1], dbs=['d'], map_size=64 << 20, sync=False)\n"
            "s.write(lambda t: [t.put(s.open_db('d'), b'%04d' % i, b'x' * 100000) for i in range(50)])\n"
            "s.close()\n")
    root = os.path.dirname(os.path.abspath(kvstore.__file__))
    subprocess.run([sys.executable, "-c", code, str(tmp_path / "kv")], check=True, cwd=root)
    with s.txn() as t:
        assert t.count(db) == 51
    _fill(s, 3, start=1000)
    assert s.stat(db)["entries"] == 54
    s.close()


def test_low_disk_refuses_the_write_with_a_clear_error(tmp_path, monkeypatch):
    s = _open(tmp_path)
    db = s.open_db("d")
    s.write(lambda t: t.put(db, b"a", b"1"))
    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(kvstore.shutil, "disk_usage", lambda p: usage(1, 1, 5 * MIB))
    s._disk_checked = -1e9
    with pytest.raises(StoreFullError, match="disk"):
        s.write(lambda t: t.put(db, b"b", b"1"))
    with s.txn() as t:                       # reads go on
        assert t.get(db, b"a") == b"1" and t.get(db, b"b") is None
    s.close()


def test_block_store_survives_a_full_map_on_every_write_path(tmp_path):
    """Commit, reindex and rollback in a store whose map keeps filling end up equal to a roomy one's."""
    def rows(h):
        out = [[h, "%d.00" % h, "a%d" % (h % 7), "b", "1.00000000", "s%d-%d" % (h, i), "pk", "%056x" % h, "0.01",
                "0", "op", "o" * 20000] for i in range(5)]
        return out + [[h, "%d.00" % h, "m", "m", "0", "c%d" % h, "pk", "%056x" % h, "0", "1", "0", "0"]]

    def build(name, size):
        st = BlockStore(str(tmp_path / name), map_size=size, sync=False)
        for h in range(1, 60):
            st.commit_block(h, "%056x" % h, rows(h), difficulty="10")
        st.set_allocations({"z": 5})
        st.reindex(batch=20)
        dropped = st.rollback(40)
        res = (st.tip(), st.tx_count(), st.schema(), sorted(st.iter_balances()), dropped, st.allocations())
        st.close()
        return res
    small, roomy = build("small", MIB), build("roomy", 256 * MIB)
    assert small == roomy and small[0] == 40 and len(small[4]) == 19 * 6
