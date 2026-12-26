"""P2P ledger snapshot: what the fetching side must prove before a peer's env becomes the ledger.

  * the download is bounded (declared size, actual bytes, disk, rate, sha256);
  * the blocks up to the checkpoint are exactly the committed history, columns the block hash omits included;
  * the ledger is built from those rows alone: nothing else in the peer's env, and no form of its own, gets in;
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
import block_store
import chain_ops
import fork
import kvstore
import ledger_checkpoint as lc
import ledger_genesis
import node_init
import snapshot_p2p as sp
from block_store import BlockStore
from tools import make_checkpoint

SMALL = 64 * 1024 * 1024
MINER, ALICE = "a" * 56, "b" * 56


class _Log:
    def __init__(self):
        self.lines = []

    def warning(self, m):
        self.lines.append(str(m))

    info = error = critical = warning


def _node(**kw):
    n = types.SimpleNamespace(is_mainnet=False, is_testnet=True, is_regnet=False, ledger_checkpoint=None,
                              bootstrap_p2p_peers=["127.0.0.1:1"],
                              logger=types.SimpleNamespace(app_log=_Log()), peers=None)
    n.__dict__.update(kw)
    return n


def _chain(path, tip=30, alter=None, fork_height=None):
    """A correctly hashed chain (coinbase + one payment per block). ``alter(h, rows)`` edits rows AFTER
    hashing, i.e. forges what the hash does not cover (or breaks it)."""
    s = BlockStore(path, map_size=SMALL)
    s.commit_block(1, ledger_genesis.GENESIS_BLOCK_HASH, ledger_genesis.rows(), difficulty=1)
    prev = ledger_genesis.GENESIS_BLOCK_HASH
    for h in range(2, tip + 1):
        ts = "%.2f" % (1600000000 + h)
        txs = [(ts, MINER, ALICE, "1.00000000", "sigA%d" % h, "pubM", "0", ""),
               (ts, MINER, MINER, "0.00000000", "sigC%d" % h, "pubM", "0", "n%d" % h)]
        bh = bismuth_serialize.block_hash_at(h, fork_height, txs, prev)
        rows = [[h, *t[:6], bh, "0.01" if i == 0 else "0", "0" if i == 0 else "12.01", *t[6:]]
                for i, t in enumerate(txs)]
        if alter:
            alter(h, rows)
        s.commit_block(h, bh, rows, difficulty=50, fork_height=fork_height)
        prev = bh
    return s


def _serve(store, **info_extra):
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


def _checkpoint(store, height=20, fork_height=None):
    return make_checkpoint.make(store, height, fork_height=fork_height)


def test_snapshot_becomes_exactly_the_committed_history(tmp_path, serve):
    """Blocks above the checkpoint are not taken, and a forged balance index does not survive."""
    src, reference = _chain(str(tmp_path / "src")), _chain(str(tmp_path / "ref"), tip=20)
    want = reference.balance_units(ALICE), reference.tx_count(), reference.last_difficulty()
    reference.close()
    src.store.write(lambda txn: src._apply_balances(txn, {ALICE: [10 ** 15, 0, 0, 0]}))
    src.store.write(lambda txn: txn.put(src.meta, b"alloc", kvstore.Codec.pack({ALICE: 10 ** 15})))
    node, dest = _node(ledger_checkpoint=_checkpoint(src)), str(tmp_path / "dst")
    assert sp.fetch_db_from_peers(node, [serve(src)], dest) == dest, node.logger.app_log.lines
    assert os.listdir(dest) == ["data.mdb"]
    copy = BlockStore(dest, map_size=SMALL)
    try:
        assert (copy.balance_units(ALICE), copy.tx_count(), copy.last_difficulty()) == want
        assert copy.allocations() == {} and copy.tip() == 20 and copy.block_hash(21) is None
        assert copy.get_block(20) == src.get_block(20) and copy.difficulty(21) is None
        copy.commit_block(21, src.block_hash(21), src.get_block(21), difficulty=50)      # the chain goes on from there
    finally:
        copy.close()


def test_snapshot_across_the_fork(tmp_path, serve):
    src = _chain(str(tmp_path / "src"), tip=30, fork_height=10)
    node, dest = _node(ledger_checkpoint=_checkpoint(src, 30, 10)), str(tmp_path / "dst")
    assert sp.fetch_db_from_peers(node, [serve(src)], dest), node.logger.app_log.lines
    copy = BlockStore(dest, map_size=SMALL, readonly=True)
    try:
        assert copy.txid_count() == src.txid_count() == 42 and copy.pkref_count() == src.pkref_count()
        assert copy.get_block(30) == src.get_block(30)
    finally:
        copy.close()


@pytest.mark.parametrize("what,why", [
    ("body", "committed"), ("money", "committed"), ("fee", "committed"), ("signature", "committed"),
    ("tip", "not the checkpoint block"), ("genesis", "committed"), ("missing", "block 7 is missing"),
    ("schema", "schema 1"), ("format", "wrong fork's format")])
def test_forged_history_is_refused(tmp_path, serve, what, why):
    def alter(h, rows):
        if h == 5 and what == "body":
            rows[0][4] = "500.00000000"
        if h == 5 and what == "money":
            rows[1][9] = "5000"                            # inflated reward: not covered by the block hash
        if h == 5 and what == "fee":
            rows[0][8] = "0.02"
        if h == 5 and what == "signature":
            rows[0][5] += "x"
    good = _chain(str(tmp_path / "good"))
    checkpoint = _checkpoint(good)
    good.close()
    src = _chain(str(tmp_path / "src"), alter=alter)

    def put(db, key, value):
        src.store.write(lambda txn: txn.put(db, key, value))
    if what == "tip":
        checkpoint = checkpoint._replace(block_hash="00" * 28)
    if what == "schema":
        put(src.meta, b"schema", b"1")
    if what == "genesis":
        rows = [list(ledger_genesis.rows()[0])]
        rows[0][3] = ALICE
        src.store.write(lambda txn: src._put_body(txn, 1, ledger_genesis.GENESIS_BLOCK_HASH, rows, None, {}))
    if what == "missing":
        src.store.write(lambda txn: txn.delete(src.blocks, kvstore.Codec.hkey(7)))
    if what == "format":
        checkpoint = checkpoint._replace(fork_height=10)
    node, dest = _node(ledger_checkpoint=checkpoint), str(tmp_path / "dst")
    assert sp.fetch_db_from_peers(node, [serve(src)], dest) is None
    assert not os.path.exists(dest) and why in _refused(node)


def test_only_the_committed_rows_are_taken_and_in_canonical_form(tmp_path, serve):
    """A peer's indexes, difficulties and storage forms (int or text) never reach the ledger built from it."""
    def other_forms(h, rows):
        if h % 2:
            for r in rows:
                r[1], r[4], r[8], r[9] = float(r[1]), float(r[4]), "%.8f" % float(r[8]), "%.8f" % float(r[9])
    reference = _chain(str(tmp_path / "ref"), tip=20)
    src = _chain(str(tmp_path / "src"), alter=other_forms)
    checkpoint = _checkpoint(reference)
    src.put_difficulties([(20, "51"), (19, "1")])
    for bh, height in ((src.block_hash(6), 7), ("ab" * 28, 7)):
        src.store.write(lambda txn: txn.put(src.hashes, src._bh(bh), kvstore.Codec.hkey(height)))
    with src.store.txn() as txn:
        key = next(iter(txn.iterate(src.pk)))[0]
    src.store.write(lambda txn: txn.put(src.pk, key, kvstore.Codec.hkey(77)))
    node, dest = _node(ledger_checkpoint=checkpoint), str(tmp_path / "dst")
    assert sp.fetch_db_from_peers(node, [serve(src)], dest), node.logger.app_log.lines
    copy = BlockStore(dest, map_size=SMALL)
    try:
        def dump(s, names):
            with s.store.txn() as txn:
                return {n: [(k, v) for k, v in txn.iterate(getattr(s, n))] for n in names}
        names = ("hashes", "pk", "pkr", "sig", "addr", "bal", "txid", "pkref")
        assert dump(copy, names) == dump(reference, names)
        assert [copy.get_block(h) for h in range(1, 21)] == [reference.get_block(h) for h in range(1, 21)]
        assert copy.difficulty(20) == reference.difficulty(20) and copy.difficulty(19) is None
        assert lc.fold(copy, 1, 20).hex() == checkpoint.digest
    finally:
        copy.close()
        reference.close()


def test_an_interrupted_build_leaves_no_ledger_a_node_would_open(tmp_path):
    src, dest = _chain(str(tmp_path / "src")), BlockStore(str(tmp_path / "dst"), map_size=SMALL)

    def cut():
        for i, block in enumerate(sp.committed_blocks(src, _checkpoint(src))):
            if i == 15:
                raise RuntimeError("killed")
            yield block
    try:
        with pytest.raises(RuntimeError):
            dest.import_chain(cut(), 50, {}, batch=5)
        assert dest.tip() == 15 and dest.schema() != block_store.SCHEMA
        with pytest.raises(ValueError, match="empty"):
            dest.import_chain(cut(), 50, {})
    finally:
        dest.close()
        src.close()


def test_a_stopping_node_gives_the_snapshot_up(tmp_path, serve, boot, monkeypatch):
    src = _chain(str(tmp_path / "src"))
    node, dest = _node(ledger_checkpoint=_checkpoint(src)), str(tmp_path / "dst")
    peer = serve(src)
    isolated = sp._isolated

    def stop_first(*a, **k):
        node.IS_STOPPING = True
        return isolated(*a, **k)
    monkeypatch.setattr(sp, "_isolated", stop_first)
    for d in (dest, dest + ".peer"):                          # and what a killed attempt left goes
        os.mkdir(d)
        open(os.path.join(d, "data.mdb"), "w").write("old")
    assert sp.fetch_db_from_peers(node, [peer], dest) is None
    assert not os.path.exists(dest) and not os.path.exists(dest + ".peer") and not _refused(node)
    node = boot(ledger_checkpoint=lc.Checkpoint(20, "00" * 28, "50", "00" * 32), IS_STOPPING=True)
    with pytest.raises(SystemExit):
        node_init.open_ledger(node)


def test_a_refused_source_does_not_stop_the_next(tmp_path, serve, monkeypatch):
    monkeypatch.setattr(sp.random, "shuffle", lambda offers: None)
    bad = _chain(str(tmp_path / "bad"), alter=lambda h, r: h == 5 and r[0].__setitem__(4, "9"))
    good = _chain(str(tmp_path / "good"))
    node = _node(ledger_checkpoint=_checkpoint(good))
    assert sp.fetch_db_from_peers(node, [serve(bad), serve(good)], str(tmp_path / "dst"))
    assert "committed" in _refused(node)


def test_only_snapshots_that_reach_the_checkpoint_are_fetched(tmp_path, serve, monkeypatch):
    src = _chain(str(tmp_path / "src"), tip=10)
    monkeypatch.setattr(sp, "_download", lambda *a, **k: pytest.fail("downloaded"))
    checkpoint = _checkpoint(src, 10)
    peer, dest = serve(src), str(tmp_path / "dst")
    assert sp.fetch_db_from_peers(_node(ledger_checkpoint=checkpoint._replace(height=11)), [peer], dest) is None
    assert sp.fetch_db_from_peers(_node(), [peer], dest) is None            # a network without a checkpoint


def _die(progress):
    os._exit(9)


def test_a_malformed_env_cannot_kill_the_node(tmp_path):
    with pytest.raises(sp.SnapshotRefused, match="died .exit code 9"):
        sp._isolated(_die)
    src = _chain(str(tmp_path / "src"), tip=300)
    dest = tmp_path / "dst"
    dest.mkdir()
    with open(dest / "data.mdb", "wb") as f:
        src.stream_snapshot(f)
    checkpoint = _checkpoint(src)
    src.close()
    os.truncate(dest / "data.mdb", os.path.getsize(dest / "data.mdb") // 2)
    with pytest.raises(sp.SnapshotRefused, match="truncated"):
        sp._isolated(sp.build, str(dest), str(tmp_path / "new"), checkpoint, {}, False)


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


# ---- install ------------------------------------------------------------------------------------
def _boot(tmp_path, **kw):
    kw.setdefault("ledger_checkpoint", None)
    return _node(ledger_path=str(tmp_path / "ledger.db"), bootstrap_p2p=True, fork_height=None, **kw)


@pytest.fixture
def boot(tmp_path):
    nodes = []

    def start(**kw):
        nodes.append(_boot(tmp_path, **kw))
        return nodes[-1]
    yield start
    for node in nodes:
        block_store.close_ledger(kvstore.store_path(node.ledger_path, "blockstore"))


def test_boot_replaces_a_ledger_without_the_committed_history(tmp_path, serve, boot):
    src = _chain(str(tmp_path / "src"), tip=30, fork_height=10)
    host, port = serve(src)
    node = boot(ledger_checkpoint=_checkpoint(src, 20, 10), bootstrap_p2p_peers=[f"{host}:{port}"])
    fork.save_locked_height(node.ledger_path, "hf2", 4242, lock_in=4000)      # describes the old ledger
    _chain(kvstore.store_path(node.ledger_path, "blockstore"), tip=25).close()     # a pre-fork chain
    node_init.open_ledger(node)
    assert node.ledger.tip() == 20 and node.ledger.block_hash(20) == src.block_hash(20)
    assert node.fork_height == 10 and fork.load_locked_height(node.ledger_path, "hf2") == 10
    assert fork.load_lockin_height(node.ledger_path, "hf2") is None
    assert os.listdir(os.path.dirname(node.ledger.path)).count("blockstore-ledger.db.old") == 0


def test_a_bootstrap_keeps_the_operators_fork_pin(tmp_path, serve, boot, monkeypatch):
    src = _chain(str(tmp_path / "src"))
    host, port = serve(src)
    node = boot(ledger_checkpoint=_checkpoint(src), bootstrap_p2p_peers=[f"{host}:{port}"])
    monkeypatch.setenv("BISMUTH_HF2_FORK_HEIGHT", "5000")
    node_init.open_ledger(node)
    assert node.fork_height == 5000 == fork.load_locked_height(node.ledger_path, "hf2")


def test_boot_keeps_a_ledger_that_holds_the_checkpoint(tmp_path, boot, monkeypatch):
    node = boot()
    ours = _chain(kvstore.store_path(node.ledger_path, "blockstore"), tip=25)
    node.ledger_checkpoint = _checkpoint(ours)
    ours.close()
    monkeypatch.setattr(node_init, "bootstrap", lambda n: pytest.fail("bootstrapped"))
    node_init.open_ledger(node)
    assert node.ledger.tip() == 25


def test_boot_waits_for_a_snapshot_and_keeps_the_old_ledger(tmp_path, boot, monkeypatch):
    node = boot(ledger_checkpoint=lc.Checkpoint(20, "00" * 28, "50", "00" * 32))
    path = kvstore.store_path(node.ledger_path, "blockstore")
    _chain(path, tip=25).close()
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 3:
            raise KeyboardInterrupt
    monkeypatch.setattr(node_init.time, "sleep", sleep)
    with pytest.raises(KeyboardInterrupt):
        node_init.open_ledger(node)
    assert os.path.exists(os.path.join(path, "data.mdb"))
    node.bootstrap_p2p = False
    with pytest.raises(SystemExit):
        node_init.open_ledger(node)
    assert "enable bootstrap_p2p" in node.logger.app_log.lines[-1]


def test_a_network_without_a_checkpoint_starts_from_genesis(boot):
    node = boot()
    node_init.open_ledger(node)
    assert node.ledger.tip() == 1 and node.ledger.block_hash(1) == ledger_genesis.GENESIS_BLOCK_HASH
    chain_ops.seed_genesis(node)                            # never touches a ledger that has blocks
    assert node.ledger.tx_count() == 1


def test_failed_swap_keeps_the_old_ledger(tmp_path):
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
    chain_ops.undo_interrupted_swap(node, dest)
    assert open(os.path.join(dest, "data.mdb")).read() == "old" and not os.path.exists(dest + ".old")


# ---- the checkpoint -----------------------------------------------------------------------------
def test_mainnet_has_a_checkpoint_and_other_networks_do_not():
    main = _node(is_mainnet=True, is_testnet=False)
    assert lc.of(main) is lc.MAINNET and lc.floor(main) == lc.MAINNET.height > 5000000
    assert len(bytes.fromhex(lc.MAINNET.digest)) == 32 and len(bytes.fromhex(lc.MAINNET.block_hash)) == 28
    assert float(lc.MAINNET.difficulty) > 50
    assert lc.of(_node()) is None and lc.floor(_node()) == 0


def test_moving_the_checkpoint_up_extends_its_digest(tmp_path):
    src = _chain(str(tmp_path / "src"))
    try:
        at10 = _checkpoint(src, 10)
        assert make_checkpoint.make(src, 25, at10) == _checkpoint(src, 25) != at10
        with pytest.raises(ValueError, match="does not hold"):
            make_checkpoint.make(src, 25, at10._replace(block_hash="00" * 28))
        with pytest.raises(ValueError, match="no block 31"):
            make_checkpoint.make(src, 31, at10)
        with pytest.raises(ValueError, match="block 31 is missing"):
            lc.fold(src, 1, 31)
    finally:
        src.close()


def test_no_rollback_goes_below_the_checkpoint(tmp_path):
    import dbhandler
    import essentials
    src = _chain(str(tmp_path / "src"))
    node = _node(ledger_checkpoint=_checkpoint(src), checkpoint=0, fork_height=None)
    db = dbhandler.DbHandler(src, node=node)
    try:
        with pytest.raises(ValueError, match="final"):
            db.rollback_under(20)
        assert src.tip() == 30 and not essentials.rollback_allowed(node, 20) and essentials.rollback_allowed(node, 21)
        db.rollback_under(21)
        assert src.tip() == 20
    finally:
        src.close()
