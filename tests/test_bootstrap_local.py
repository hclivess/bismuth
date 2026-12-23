"""
Fresh-ledger bootstrap (chain_ops.bootstrap, doc/43): a peer's proven snapshot is installed at the ledger's own store
path. A failure is logged, returns False (the node retries) and leaves no half-installed store. No node, no network.

Run with: python3 -m pytest tests/test_bootstrap_local.py -v
"""
import os
import types

import chain_ops
import kvstore
import ledger_checkpoint
import snapshot_p2p


class _Log:
    def __init__(self):
        self.lines = []

    def warning(self, m):
        self.lines.append(str(m))

    info = error = warning


def _make_node(tmp_path, **kw):
    node = types.SimpleNamespace(ledger_path=os.path.join(str(tmp_path), "ledger.db"), bootstrap_p2p=True,
                                 ledger_checkpoint=ledger_checkpoint.Checkpoint(1234, "", "", ""),
                                 logger=types.SimpleNamespace(app_log=_Log()))
    for k, v in kw.items():
        setattr(node, k, v)
    return node


def test_bootstrap_installs_a_peer_snapshot(tmp_path, monkeypatch):
    node = _make_node(tmp_path)

    def fake_fetch(n, cands, dest_dir, **k):
        os.makedirs(dest_dir)
        open(os.path.join(dest_dir, "data.mdb"), "w").write("snapshot")
        return dest_dir
    monkeypatch.setattr(snapshot_p2p, "candidates", lambda n: [("127.0.0.1", 1)])
    monkeypatch.setattr(snapshot_p2p, "fetch_db_from_peers", fake_fetch)

    assert chain_ops.bootstrap(node) is True
    dest = kvstore.store_path(node.ledger_path, "blockstore")
    assert open(os.path.join(dest, "data.mdb")).read() == "snapshot"     # installed at the ledger's store path
    assert not os.path.exists(dest + ".snapshot")                        # the temp dir was moved, not copied
    assert any("up to block 1234" in line for line in node.logger.app_log.lines)


def test_bootstrap_without_peers(tmp_path, monkeypatch):
    node = _make_node(tmp_path)
    monkeypatch.setattr(snapshot_p2p, "candidates", lambda n: [])
    assert chain_ops.bootstrap(node) is False
    assert any("no peer offers" in line for line in node.logger.app_log.lines)


def test_bootstrap_failure_is_logged_and_installs_nothing(tmp_path, monkeypatch):
    node = _make_node(tmp_path)

    def boom(*a, **k):
        raise OSError("connection refused")
    monkeypatch.setattr(snapshot_p2p, "candidates", lambda n: [("127.0.0.1", 1)])
    monkeypatch.setattr(snapshot_p2p, "fetch_db_from_peers", boom)
    assert chain_ops.bootstrap(node) is False
    assert any("snapshot bootstrap failed" in line for line in node.logger.app_log.lines)
    assert not os.path.exists(kvstore.store_path(node.ledger_path, "blockstore"))
