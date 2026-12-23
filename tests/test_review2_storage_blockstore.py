"""
Review pass 2 (storage): ledger-store regressions found after 68e109b7. Pure unit, temp LMDB dirs only.

  * a reindex that dies part-way must not leave a store the node accepts (schema still current, balances
    empty): the schema mark is withheld until the rebuild completes;
  * a DbHandler's pubkey cache must not survive a rollback made through ANOTHER handler on the shared store.
"""
import pytest

pytest.importorskip("lmdb")

import block_store
import dbhandler
from block_store import BlockStore

SMALL = 64 * 1024 * 1024


def _row(h, i, bh, addr="addr", pub="pubkey", reward=0):
    return [h, "%.2f" % (1600000000 + h), "%s%d" % (addr, i), "recip%d" % i, "0.50000000",
            "sig_%d_%d" % (h, i), pub, bh, "0.01000000", reward, "", ""]


def _commit(s, h, rows):
    s.commit_block(h, "hash%08d" % h, rows)


def test_interrupted_reindex_leaves_the_store_unaccepted(tmp_path, monkeypatch):
    s = BlockStore(str(tmp_path / "bs"), map_size=SMALL)
    try:
        for h in range(1, 7):
            _commit(s, h, [_row(h, 0, "hash%08d" % h)])
        assert s.schema() == block_store.SCHEMA
        assert s.balance_parts("recip0") != (0, 0, 0, 0)

        real = BlockStore._index_rows
        calls = {"n": 0}

        def boom(self, txn, height, rows, acc, fork_height, delete=False):
            calls["n"] += 1
            if height >= 4:
                raise RuntimeError("crash mid-reindex")
            return real(self, txn, height, rows, acc, fork_height, delete=delete)

        monkeypatch.setattr(BlockStore, "_index_rows", boom)
        with pytest.raises(RuntimeError):
            s.reindex(batch=2)
        monkeypatch.setattr(BlockStore, "_index_rows", real)
        # the derived indexes are half-built and the balances empty: the node must refuse this store
        # (node_init refuses a non-empty ledger whose schema is not block_store.SCHEMA)
        assert s.schema() != block_store.SCHEMA

        s.reindex(batch=2)                       # rerun scripts/upgrade_ledger.py: reindex, then set_schema
        assert s.schema() is None
        s.set_schema()
        assert s.schema() == block_store.SCHEMA
        assert s.balance_parts("recip0")[0] == 6 * 50000000
    finally:
        s.close()


def test_reindex_keeps_an_older_schema_mark(tmp_path):
    s = BlockStore(str(tmp_path / "bs"), map_size=SMALL)
    try:
        _commit(s, 1, [_row(1, 0, "hash%08d" % 1)])
        s.set_schema(1)
        s.reindex()
        assert s.schema() == 1                   # upgrade_ledger sets the new schema itself afterwards
    finally:
        s.close()


def test_pubkey_cache_dropped_after_a_rollback_by_another_handler(tmp_path):
    s = BlockStore(str(tmp_path / "bs"), map_size=SMALL)
    try:
        _commit(s, 1, [_row(1, 0, "hash%08d" % 1, addr="other")])
        _commit(s, 2, [_row(2, 0, "hash%08d" % 2, pub="PUB_OLD")])
        serving = dbhandler.DbHandler(s)         # e.g. a peer connection's handler
        reorging = dbhandler.DbHandler(s)        # the thread that reorgs
        assert serving.pubkeyget("addr0") == "PUB_OLD"
        reorging.rollback_under(2)               # the block with addr0's first tx is gone
        _commit(s, 2, [_row(2, 0, "hash%08d" % 2, pub="PUB_NEW")])
        assert serving.pubkeyget("addr0") == "PUB_NEW"
    finally:
        s.close()


def test_upgrade_cli_rebuilds_the_post_fork_indexes_from_the_lockin_sidecar(tmp_path):
    # a recovery run of scripts/upgrade_ledger.py on a post-hf2 ledger without --fork-height must not
    # rebuild it as pre-fork: the txid index (post-fork replay protection) would come back empty
    import base64
    import json
    import os
    import subprocess
    import sys
    import fork
    import kvstore
    from test_block_store import _row_real, _rsa_addr

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    ledger_path = str(tmp_path / "ledger.db")
    path = kvstore.store_path(ledger_path, "blockstore")
    with open(fork.lockin_path(ledger_path), "w") as fh:
        json.dump({"hf2": 40}, fh)
    s = BlockStore(path, map_size=SMALL)
    a, c = _rsa_addr(0x1), _rsa_addr(0x3)
    sig = base64.b64encode(b"\x07" * 64).decode()
    rows = [_row_real(50, 0, "%064x" % 50, a, c, sig)]
    s.commit_block(50, "%064x" % 50, rows, fork_height=40)
    txid = block_store.txid_of(rows[0], 40)
    assert s.txid_height(txid) == 50
    s.close()
    env = dict(os.environ)
    env.pop("BISMUTH_HF2_FORK_HEIGHT", None)
    out = subprocess.run([sys.executable, os.path.join(root, "scripts", "upgrade_ledger.py"), path,
                          "--skip-difficulty"], capture_output=True, text=True, timeout=120, cwd=root, env=env)
    assert out.returncode == 0, out.stderr
    s = BlockStore(path, map_size=SMALL)
    try:
        assert s.txid_height(txid) == 50
        assert s.pkref_first_seen(a) == 50
    finally:
        s.close()


def test_dbhandler_row_limits_zero_or_negative_mean_no_rows(tmp_path):
    # a zero/negative limit used to mean "unlimited" (address_rows) or "all but the last row" (latest_rows)
    s = BlockStore(str(tmp_path / "bs"), map_size=SMALL)
    try:
        for h in range(1, 4):
            _commit(s, h, [_row(h, 0, "hash%08d" % h)])
        db = dbhandler.DbHandler(s)
        for bad in (0, -1, "0"):
            assert db.address_rows("addr0", bad) == []
            assert db.latest_rows(bad) == []
        assert len(db.address_rows("addr0")) == 3          # no limit given: the full history (addlist)
        assert len(db.address_rows("addr0", 2)) == 2
        assert len(db.latest_rows(2)) == 2
    finally:
        s.close()
