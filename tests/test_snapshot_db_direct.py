"""doc/43 stage 2 — DB-DIRECT snapshot serving (on-demand, no pre-built file, no doubled ledger copy).

Proves the automated/no-double-files path end to end WITHOUT a real node:
  * BlockStore.stream_snapshot streams a consistent, compacted MVCC env image (env.copyfd) that reopens
    block-for-block identical — no tarball, no intermediate file built by an operator.
  * The stream is a point-in-time snapshot: mutating the source AFTER streaming does not change the copy.
  * snapshot_p2p.db_snapshot_info reports the live tip + tip_hash O(1).
Fetching and proving a snapshot is covered by tests/test_snapshot_verify.py.

Run with: python3 -m pytest tests/test_snapshot_db_direct.py -v
"""

import pytest

pytest.importorskip("lmdb")  # DB-direct streaming is LMDB-only (env.copyfd)

import snapshot_p2p as sp
from block_store import BlockStore, typed_row

SMALL = 64 * 1024 * 1024  # 64 MiB map is plenty for tests


def _row(h, i, bh):
    return [h, "%.2f" % (1600000000 + h), "addr%d" % i, "recip%d" % i, 0.5 + i,
            "sig_%d_%d" % (h, i), "pubkey%d" % i, bh, 0.01, 1.0 if i == 0 else 0,
            "op%d" % i, "openfield_%d_%d" % (h, i)]


def _block(h, ntx=2):
    bh = "hash%08d" % h
    return h, bh, [_row(h, i, bh) for i in range(ntx)]


def _typed(h):
    return [typed_row(r) for r in _block(h)[2]]


def _populate(path, heights):
    s = BlockStore(path, map_size=SMALL)
    for h in range(min(heights), max(heights) + 1):     # commit_block appends contiguously (tip+1)
        s.commit_block(*_block(h))
    return s


class _Node:
    """Minimal stand-in for the parts of node snapshot_p2p touches."""
    logger = None

    def __init__(self, block_store=None):
        self.block_store = block_store


def test_stream_snapshot_reopens_identical(tmp_path):
    src = _populate(str(tmp_path / "src"), [1, 2, 3, 7, 8])
    try:
        dest = tmp_path / "dst"
        dest.mkdir()
        with open(dest / "data.mdb", "wb") as f:
            src.stream_snapshot(f)            # env.copyfd straight to the file — no tarball
    finally:
        src.close()
    copy = BlockStore(str(dest), map_size=SMALL, readonly=True, sync=False)
    try:
        assert copy.tip() == 8
        assert copy.count() == 8
        assert [h for h, _ in copy.blocks_in_range(1, 8)] == list(range(1, 9))
        assert copy.get_block(7) == _typed(7)             # block-for-block identical
        assert copy.block_hash(8) == "hash00000008"
    finally:
        copy.close()


def test_stream_is_point_in_time(tmp_path):
    """Mutating the source after streaming must not change the already-streamed copy (no doubling, no
    leak of later writes) — the consistency guarantee env.copyfd provides while the node keeps writing."""
    src = _populate(str(tmp_path / "src"), [1, 2, 3])
    dest = tmp_path / "dst"
    dest.mkdir()
    try:
        with open(dest / "data.mdb", "wb") as f:
            src.stream_snapshot(f)
        for h in (4, 5, 6):                               # writer races on after the snapshot
            src.commit_block(*_block(h))
        assert src.tip() == 6
    finally:
        src.close()
    copy = BlockStore(str(dest), map_size=SMALL, readonly=True, sync=False)
    try:
        assert copy.tip() == 3, "streamed copy must be the point-in-time view, not see later writes"
    finally:
        copy.close()


def test_db_snapshot_info(tmp_path):
    src = _populate(str(tmp_path / "src"), [1, 2, 3, 4, 5])
    try:
        info = sp.db_snapshot_info(_Node(src))
        assert info == {"available": True, "db_direct": True, "format": "lmdb",
                        "height": 5, "tip_hash": "hash00000005"}
    finally:
        src.close()
    assert sp.db_snapshot_info(_Node(None)) is None      # no ledger -> nothing to serve
