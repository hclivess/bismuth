"""P2P ledger snapshot: what the fetching side must prove before a peer's env becomes the ledger.

  * the download is bounded (declared size, actual bytes, disk, rate, sha256);
  * every block is re-hashed from genesis, checkpoints and the columns the hash does not cover are checked,
    the hf2 lock-in is derived from the chain, and the derived indexes are rebuilt;
  * the near-tip hash is cross-checked with other peers;
  * a refusal leaves nothing behind and an interrupted swap gives the old ledger back.

Hermetic: python3 -m pytest tests/test_snapshot_verify.py
"""
import http.server
import json
import os
import threading
import types

import pytest

import bismuth_serialize
import chain_ops
import fork
import kvstore
import ledger_genesis
import snapshot_p2p as sp
import validation_exceptions as ve
from block_store import BlockStore

SMALL = 64 * 1024 * 1024
MINER, ALICE = "a" * 56, "b" * 56


class _Log:
    def __init__(self):
        self.lines = []

    def warning(self, m):
        self.lines.append(str(m))

    info = error = critical = warning


def _node(**kw):
    n = types.SimpleNamespace(is_mainnet=False, is_testnet=True, is_regnet=False, fork_window=5,
                              fork_boundary=10, fork_bury=2, bootstrap_p2p_peers=["127.0.0.1:1"],
                              logger=types.SimpleNamespace(app_log=_Log()), peers=None)
    n.__dict__.update(kw)
    return n


def _chain(path, tip=30, signal_from=None, alter=None, fork_height=None):
    """A correctly hashed chain (coinbase + one payment per block). ``alter(h, rows)`` edits rows AFTER
    hashing, i.e. forges what the hash does not cover (or breaks it)."""
    s = BlockStore(path, map_size=SMALL)
    s.commit_block(1, ledger_genesis.GENESIS_BLOCK_HASH, ledger_genesis.rows(), difficulty=1)
    prev = ledger_genesis.GENESIS_BLOCK_HASH
    for h in range(2, tip + 1):
        ts = "%.2f" % (1600000000 + h)
        of = "hf2" if signal_from and h >= signal_from else "n%d" % h
        txs = [(ts, MINER, ALICE, "1.00000000", "sigA%d" % h, "pubM", "0", ""),
               (ts, MINER, MINER, "0.00000000", "sigC%d" % h, "pubM", "0", of)]
        bh = bismuth_serialize.block_hash_at(h, fork_height, txs, prev)
        rows = [[h, *t[:6], bh, "0.01" if i == 0 else "0", "0" if i == 0 else "12.01", *t[6:]]
                for i, t in enumerate(txs)]
        if alter:
            alter(h, rows)
        s.commit_block(h, bh, rows, difficulty=50, fork_height=fork_height)
        prev = bh
    return s


def _serve(store, headers=None, **info_extra):
    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _json(self, obj):
            body = json.dumps(obj).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == "/api/snapshot/info":
                self._json(dict(sp.db_snapshot_info(types.SimpleNamespace(ledger=store)), **info_extra))
            elif self.path == "/api/snapshot":
                self.send_response(200)
                self.end_headers()
                self.wfile.flush()
                store.stream_snapshot(self.wfile)
                self.close_connection = True
            elif self.path.startswith("/api/headers/range/"):
                h = int(self.path.split("?")[0].split("/")[-1])
                bh = headers(h) if headers else store.block_hash(h)
                self._json({"headers": [{"block_height": h, "block_hash": bh}] if bh else []})
            else:
                self.send_error(404)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


@pytest.fixture
def serve():
    servers = []

    def start(store, **kw):
        servers.append((_serve(store, **kw), store))
        return "127.0.0.1", servers[-1][0].server_address[1]
    yield start
    for srv, store in servers:
        srv.shutdown()
        srv.server_close()
        store.close()


def _refused(node):
    return " | ".join(line for line in node.logger.app_log.lines if "refused" in line)


def test_good_snapshot_is_proven_and_reindexed(tmp_path, serve):
    """The fork height comes from the chain, and a forged balance index does not survive."""
    src = _chain(str(tmp_path / "src"), tip=9, signal_from=3)     # window 3..7 closes at 7 -> fork at 10
    real = src.balance_units(ALICE)
    src.store.write(lambda txn: src._apply_balances(txn, {ALICE: [10 ** 15, 0, 0, 0]}))
    src.store.write(lambda txn: txn.put(src.meta, b"alloc", kvstore.Codec.pack({ALICE: 10 ** 15})))
    assert src.balance_units(ALICE) > real
    node, dest = _node(), str(tmp_path / "dst")
    got = sp.fetch_db_from_peers(node, [serve(src)], dest)
    assert got, node.logger.app_log.lines
    assert got[1]["fork_height"] == 10 and got[1]["lock_in"] == 7
    assert sorted(os.listdir(dest)) == ["data.mdb"]
    copy = BlockStore(dest, map_size=SMALL)
    try:
        assert copy.balance_units(ALICE) == real and copy.allocations() == {}
        assert copy.tip() == 9 and copy.tx_count() == src.tx_count()
    finally:
        copy.close()


def test_snapshot_across_the_fork(tmp_path, serve):
    src = _chain(str(tmp_path / "src"), tip=30, signal_from=3, fork_height=10)
    node, dest = _node(), str(tmp_path / "dst")
    got = sp.fetch_db_from_peers(node, [serve(src)], dest)
    assert got and got[1]["fork_height"] == 10, node.logger.app_log.lines
    copy = BlockStore(dest, map_size=SMALL, readonly=True)
    try:
        assert copy.txid_count() == src.txid_count() == 42 and copy.pkref_count() == src.pkref_count()
        assert copy.get_block(30) == src.get_block(30)
    finally:
        copy.close()


@pytest.mark.parametrize("what", ["body", "money", "negative", "hashes", "pubkey", "genesis"])
def test_forged_history_is_refused(tmp_path, serve, what):
    def alter(h, rows):
        if h == 5 and what == "body":
            rows[0][4] = "500.00000000"
        if h == 5 and what == "money":
            rows[1][9] = "5000"                            # inflated reward: not covered by the block hash
        if h == 5 and what == "negative":
            rows[0][8] = "-3"
    src = _chain(str(tmp_path / "src"), alter=alter)
    if what == "hashes":
        key = src._bh(src.block_hash(6))
        src.store.write(lambda txn: txn.put(src.hashes, key, kvstore.Codec.hkey(7)))
    if what == "pubkey":
        src.store.write(lambda txn: txn.put(src.pk, next(iter(txn.iterate(src.pk)))[0], kvstore.Codec.hkey(77)))
    if what == "genesis":
        rows = [list(ledger_genesis.rows()[0])]
        rows[0][3] = ALICE
        src.store.write(lambda txn: src._put_body(txn, 1, ledger_genesis.GENESIS_BLOCK_HASH, rows, None, {}))
    node, dest = _node(), str(tmp_path / "dst")
    assert sp.fetch_db_from_peers(node, [serve(src)], dest) is None
    assert not os.path.exists(dest)
    want = {"body": "does not hash", "money": "depart", "negative": "negative", "hashes": "wrongly indexed",
            "pubkey": "public-key index", "genesis": "genesis"}[what]
    assert want in _refused(node)


def test_checkpoints_are_enforced(tmp_path, serve):
    src = _chain(str(tmp_path / "src"))
    peer, dest = serve(src), str(tmp_path / "dst")
    good = {10: src.block_hash(10), 20: src.block_hash(20)}
    assert sp.fetch_db_from_peers(_node(checkpoints=good), [peer], dest)
    node = _node(checkpoints={10: "00" * 28, 20: src.block_hash(20)})
    assert sp.fetch_db_from_peers(node, [peer], dest) is None and "checkpoint 10" in _refused(node)
    node = _node(checkpoints={20: "00" * 28})              # the source itself shows another block: no download
    assert sp.fetch_db_from_peers(node, [peer], dest) is None and "another chain" in _refused(node)
    node = _node(checkpoints={40: "00" * 28})
    assert sp.fetch_db_from_peers(node, [peer], dest) is None and "below the last checkpoint" in _refused(node)


def test_a_registered_hash_quirk_admits_exactly_one_block(tmp_path, serve):
    """Some canonical blocks do not re-hash to their own hash (validation_exceptions.MAINNET_HASH_QUIRKS)."""
    def alter(h, rows):
        if h == 5:
            rows[0][4] = "2.00000000"
    src = _chain(str(tmp_path / "src"), alter=alter)
    rows = [("%.2f" % float(r[1]), *r[2:4], "%.8f" % float(r[4]), *r[5:7], *r[10:12]) for r in src.get_block(5)]
    computed = bismuth_serialize.block_hash_at(5, None, rows, src.block_hash(4))
    peer, dest = serve(src), str(tmp_path / "dst")
    node = _node(hash_quirks={5: (computed, src.block_hash(5))})
    assert sp.fetch_db_from_peers(node, [peer], dest), node.logger.app_log.lines
    node = _node(hash_quirks={5: ("00" * 28, src.block_hash(5))})      # any other content stays refused
    assert sp.fetch_db_from_peers(node, [peer], dest) is None and "does not hash" in _refused(node)


def test_hash_quirks_are_mainnet_only():
    h, (computed, canonical) = next(iter(ve.MAINNET_HASH_QUIRKS.items()))
    main = _node(is_mainnet=True, is_testnet=False)
    assert ve.canonical_block_hash(main, h, computed) == canonical
    assert ve.canonical_block_hash(main, h, "ff" * 28) == "ff" * 28
    assert ve.canonical_block_hash(main, h + 1, computed) == computed
    assert ve.canonical_block_hash(_node(), h, computed) == computed


def test_a_refused_source_does_not_stop_the_next(tmp_path, serve):
    bad = _chain(str(tmp_path / "bad"), tip=31, alter=lambda h, r: h == 5 and r[0].__setitem__(4, "9"))
    good = _chain(str(tmp_path / "good"), tip=30)
    node = _node()
    got = sp.fetch_db_from_peers(node, [serve(bad), serve(good)], str(tmp_path / "dst"))
    assert got and got[1]["height"] == 30 and "does not hash" in _refused(node)


def test_corroboration(monkeypatch):
    answers = {}
    monkeypatch.setattr(sp, "_header_hash", lambda host, port, h: answers.get(host))
    monkeypatch.setattr("rest_client.get_difficulty", lambda host, port, timeout=0: diffs.get(host))
    diffs = {}
    cands = [("src", 1), ("p1", 1), ("p2", 1), ("p3", 1)]
    near = (100, "good", "110.5")

    def run(node=None, **a):
        answers.clear()
        answers.update(a)
        sp.corroborate(node or _node(bootstrap_p2p_peers=[]), near, ("src", 1), cands)
    run(p1="good", p2="good")
    run(p1="good", p2="good", p3="evil")                   # a lone liar cannot veto
    for bad in ({"p1": "evil"}, {"p1": "good"}, {"p1": "good", "p2": "evil"}, {"src": "good"}, {}):
        with pytest.raises(sp.SnapshotRefused):            # contradicted, or fewer than two others confirm
            run(**bad)
    run(_node())                                           # operator-named source, nobody else answers
    diffs.update(p1={"difficulty": 60}, p2={"difficulty": 61})
    with pytest.raises(sp.SnapshotRefused, match="difficulty"):
        run(p1="good", p2="good")


def test_a_malformed_env_cannot_kill_the_node(tmp_path):
    with pytest.raises(sp.SnapshotRefused, match="died"):
        sp._isolated(os._exit, 9)
    src = _chain(str(tmp_path / "src"), tip=300)
    dest = tmp_path / "dst"
    dest.mkdir()
    with open(dest / "data.mdb", "wb") as f:
        src.stream_snapshot(f)
    info = sp.db_snapshot_info(types.SimpleNamespace(ledger=src))
    src.close()
    os.truncate(dest / "data.mdb", os.path.getsize(dest / "data.mdb") // 2)
    with pytest.raises(sp.SnapshotRefused, match="truncated"):
        sp._verify_db_snapshot(_node(), str(dest), info, ("x", 1), [])


class _Body:
    """A canned HTTP response."""

    def __init__(self, data, length=None):
        self.data, self.headers = data, {} if length is None else {"Content-Length": str(length)}

    def read(self, n):
        out, self.data = self.data[:n], self.data[n:]
        return out

    __enter__ = lambda self: self
    __exit__ = lambda self, *a: False


def test_download_bounds(tmp_path, monkeypatch):
    import hashlib
    body = b"x" * (3 << 20)
    dest = str(tmp_path / "data.mdb")

    def get(data=body, length=None, **kw):
        monkeypatch.setattr(sp.urllib.request, "urlopen", lambda *a, **k: _Body(data, length))
        if os.path.lexists(dest + ".part"):
            os.unlink(dest + ".part")
        return sp._download("http://x/", dest, 5, **kw)
    get(length=len(body), sha256=hashlib.sha256(body).hexdigest())
    os.unlink(dest)
    for kw, why in (({"max_bytes": 1 << 20}, "exceeds"), ({"length": 1 << 50}, "cap"), ({"size": 10}, "exceeds 10"),
                    ({"length": 5 << 20}, "truncated"), ({"length": 5, "size": 6}, "contradicting"),
                    ({"sha256": "00"}, "sha256")):
        with pytest.raises(sp.SnapshotRefused, match=why):
            get(**kw)
        assert not os.path.exists(dest)
    monkeypatch.setattr(sp, "DISK_RESERVE", 1 << 60)
    with pytest.raises(sp.SnapshotRefused, match="disk"):
        get()
    monkeypatch.setattr(sp, "DISK_RESERVE", 0)
    monkeypatch.setattr(sp, "RATE_GRACE_S", -100)          # as if the stream had been running for 100 s
    with pytest.raises(sp.SnapshotRefused, match="slow"):
        get()


def test_download_never_follows_a_planted_symlink(tmp_path, monkeypatch):
    victim = tmp_path / "victim"
    victim.write_text("keep")
    os.symlink(victim, tmp_path / "data.mdb.part")
    monkeypatch.setattr(sp.urllib.request, "urlopen", lambda *a, **k: _Body(b"evil"))
    with pytest.raises(OSError):
        sp._download("http://x/", str(tmp_path / "data.mdb"), 5)
    assert victim.read_text() == "keep"
    os.mkdir(tmp_path / "real")
    (tmp_path / "real" / "f").write_text("keep")
    os.symlink(tmp_path / "real", tmp_path / "dst")
    sp._discard_dir(str(tmp_path / "dst"))
    assert (tmp_path / "real" / "f").exists() and not os.path.lexists(tmp_path / "dst")


def test_mainnet_reward_schedule():
    """Values read off the canonical chain (reward minus fees) at the era boundaries."""
    n = _node(is_mainnet=True, is_testnet=False)
    for h, want in ((10, 14.99999), (795436, 14.204564), (1200000, 11.8), (1449999, 9.700002), (1450000, 9.7),
                    (1450001, 5.49999909)):
        assert sp._base_reward(n, h) == pytest.approx(want, abs=1e-6)


# ---- install ------------------------------------------------------------------------------------
def _boot(tmp_path, **kw):
    return _node(ledger_path=str(tmp_path / "ledger.db"), bootstrap_p2p=True, sync_from_genesis=False,
                 fork_height=None, **kw)


def test_bootstrap_takes_the_fork_height_from_the_chain(tmp_path, serve):
    node = _boot(tmp_path)
    fork.save_locked_height(node.ledger_path, "hf2", 4242, lock_in=4000)      # a leftover of another ledger
    host, port = serve(_chain(str(tmp_path / "src"), tip=9, signal_from=3))
    node.bootstrap_p2p_peers = [f"{host}:{port}"]
    assert chain_ops.bootstrap(node) is True
    assert node.fork_height == 10 and fork.load_locked_height(node.ledger_path, "hf2") == 10
    assert fork.load_lockin_height(node.ledger_path, "hf2") == 7


def test_failed_swap_keeps_the_old_ledger(tmp_path, monkeypatch):
    dest = str(tmp_path / "store")
    os.mkdir(dest)
    open(os.path.join(dest, "data.mdb"), "w").write("old")
    with pytest.raises(OSError):
        chain_ops._swap_in_ledger(str(tmp_path / "missing"), dest)
    assert open(os.path.join(dest, "data.mdb")).read() == "old"


def test_interrupted_swap_is_undone_at_boot(tmp_path):
    node = _boot(tmp_path)
    dest = kvstore.store_path(node.ledger_path, "blockstore")
    os.makedirs(dest + ".old")
    open(os.path.join(dest + ".old", "data.mdb"), "w").write("old")
    assert chain_ops.bootstrap(node) is True
    assert open(os.path.join(dest, "data.mdb")).read() == "old" and not os.path.exists(dest + ".old")
