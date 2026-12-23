"""Networking, storage and snapshot regressions of the third review, hermetic: who may speak for a peer's height,
when a peer is synced from, who is punished for a failed block, and what a snapshot must prove."""
import base64
import os
import socket
import sys
import threading
import time
import types
from decimal import Decimal

import pytest

sys.path[:0] = [os.path.dirname(os.path.dirname(os.path.abspath(__file__))), os.path.dirname(os.path.abspath(__file__))]

import bismuth_serialize as bs  # noqa: E402
import chain_ops  # noqa: E402
import connections  # noqa: E402
import difficulty  # noqa: E402
import digest  # noqa: E402
import kvstore  # noqa: E402
import mainnet_history  # noqa: E402
import node as node_mod  # noqa: E402
import peers_reputation  # noqa: E402
import peershandler  # noqa: E402
import snapshot_p2p as sp  # noqa: E402
import tx_replay  # noqa: E402
import validation_exceptions as ve  # noqa: E402
from block_store import BlockStore  # noqa: E402
from test_review2_net_handlers import _Script, _Sock, _make_node, _run_inbound  # noqa: E402

PEER = "192.0.2.9"


# ------------------------------------------------------------------------------------------- peers' heights
def test_an_opinion_belongs_to_the_connection_that_gave_it(monkeypatch):
    n, _db = _make_node(monkeypatch)
    first, second = object(), object()
    n.peers.consensus_add(PEER, 1001, first, 1000)
    _run_inbound(monkeypatch, _Script(["getversion"]), _Sock(PEER))     # an unrelated probe comes and goes
    assert n.peers.peer_opinion_dict == {PEER: 1001}
    n.peers.consensus_add(PEER, 1002, second, 1000)
    n.peers.consensus_remove(PEER, first)
    assert n.peers.peer_opinion_dict == {PEER: 1002}
    n.peers.consensus_remove(PEER, second)
    assert n.peers.peer_opinion_dict == {} and n.peers.consensus is None


def test_weighted_tip_is_a_median():
    tip = peers_reputation.weighted_tip
    assert tip({}, lambda ip: 1) == 0
    assert tip({"a": 10, "b": 11, "liar": 10 ** 9}, lambda ip: 1) == 11
    assert tip({"a": 10, "b": 11, "liar": 10 ** 9}, {"a": 1, "b": 1, "liar": 2}.get) == 11
    assert tip({"a": 10, "low": 1}, {"a": 3, "low": 1}.get) == 10


def _sync_from(monkeypatch, height, offered=True):
    """Run a peer that says it has our next blocks; returns what it was sent and what reached the digester."""
    n, db = _make_node(monkeypatch)
    n.last_block, n.last_block_timestamp = 1000, time.time()
    db.last_block_timestamp = lambda: n.last_block_timestamp
    n.peers.consensus_add("198.51.100.1", 10 ** 9, None, 1000)          # a liar about its height
    digested = []
    monkeypatch.setattr(node_mod, "prefix_source_ok", lambda *a, **k: True)
    monkeypatch.setattr(node_mod, "digest_block", lambda *a, **k: digested.append((a[1], k)))
    script = _Script(["version", "mainnet0021"] + (["blockheight", height] if offered else [])
                     + ["blocksfnd", [["block"]]])
    _run_inbound(monkeypatch, script, _Sock(PEER))
    return n, script.sent, digested


def test_a_height_liar_does_not_stop_the_sync(monkeypatch):
    n, sent, digested = _sync_from(monkeypatch, 1001)
    assert "blockscf" in sent
    assert digested == [([["block"]], {"base_hash": n.hdd_hash})]


def test_a_peer_that_is_not_ahead_is_not_synced_from(monkeypatch):
    for height, offered in ((1000, True), (1001, False)):
        _n, sent, digested = _sync_from(monkeypatch, height, offered)
        assert "blockscf" not in sent and not digested


def test_the_connection_is_cleaned_up_whatever_ends_it(monkeypatch):
    n, _db = _make_node(monkeypatch)

    def boom():
        raise SystemExit
    sock = _Sock(PEER)
    with pytest.raises(SystemExit):
        _run_inbound(monkeypatch, _Script(["version", "mainnet0021", "blockheight", 1500, boom]), sock)
    assert sock.closed and PEER not in n.peers.peer_opinion_dict


def test_inbound_slots_per_address(monkeypatch):
    names = [f"in_{PEER}"] * peershandler.INBOUND_PER_IP
    monkeypatch.setattr(peershandler.threading, "enumerate",
                        lambda: [types.SimpleNamespace(name=x) for x in names])
    assert peershandler.inbound_slot_free(1000, PEER)                   # the asking thread is counted already
    names.append(f"in_{PEER}")
    assert not peershandler.inbound_slot_free(1000, PEER)
    assert peershandler.inbound_slot_free(1000, "192.0.2.10") and peershandler.inbound_slot_free(1000)


def test_a_command_may_not_be_large():
    a, b = socket.socketpair()
    try:
        b.sendall(str(connections.MAX_SMALL + 1).zfill(connections.SLEN).encode())
        with pytest.raises(Exception, match="(?i)len|large|size|payload"):
            connections.receive(a, max_len=connections.MAX_SMALL)
        connections.send(b, "version")
        assert connections.receive(a, max_len=connections.MAX_SMALL) == "version"
    finally:
        a.close()
        b.close()


# --------------------------------------------------------------------------------------- failed digests
def _digest_node(monkeypatch, error):
    n, db = _make_node(monkeypatch)
    n.last_block, n.last_block_hash = 1000, "tip"
    db.block_height_max, db.last_block_hash = lambda: 1000, lambda: "tip"
    n.peers.consensus = 1000
    monkeypatch.setattr(digest.mp, "MEMPOOL", types.SimpleNamespace(lock=threading.Lock()))
    monkeypatch.setattr(digest, "BlockProcessor", lambda *a: None)
    monkeypatch.setattr(digest, "checkpoint_set", lambda n: None)
    monkeypatch.setattr(digest, "cleanup_after_processing", lambda node, *a, **k: node.db_lock.release())
    calls = []

    def process(*a):
        calls.append(a[1])
        if error:
            raise error
        return "new"
    monkeypatch.setattr(digest, "process_block_data", process)
    return n, db, calls


def test_blocks_for_an_old_tip_are_dropped(monkeypatch):
    n, db, calls = _digest_node(monkeypatch, None)
    assert digest.digest_block(n, [], None, PEER, db, base_hash="old tip") is None
    assert not calls and not n.db_lock.locked() and n.peers.reputation(PEER) == 0
    assert digest.digest_block(n, [], None, PEER, db, base_hash="tip") == "new"
    n.db_lock.acquire()
    assert digest.digest_block(n, [], None, PEER, db, base_hash="tip") is None     # does not wait for the lock
    assert len(calls) == 1


@pytest.mark.parametrize("error,served,struck", [
    (kvstore.StoreFullError("disk full"), True, False),
    (tx_replay.NotPeerFault("fork height unknown"), True, False),
    (tx_replay.StaleBlock("already have it"), False, False),
    (tx_replay.StaleBlock("already have it"), True, True),
    (ValueError("bad signature"), True, True),
    (ValueError("bad signature"), False, True),
])
def test_who_is_struck_for_a_failed_block(monkeypatch, error, served, struck):
    n, db, _calls = _digest_node(monkeypatch, error)
    strikes = []
    monkeypatch.setattr(type(n.peers), "warning", lambda self, *a: strikes.append(a))
    with pytest.raises(ValueError):
        digest.digest_block(n, [], None, PEER, db, base_hash="tip" if served else None)
    assert bool(strikes) is struck
    assert (n.peers.reputation(PEER) < 0) is (struck and served)
    assert not n.db_lock.locked()


def test_a_full_disk_in_a_reorg_is_not_the_donors_fault(monkeypatch):
    n, db, _calls = _digest_node(monkeypatch, kvstore.StoreFullError("disk full"))
    strikes = []
    monkeypatch.setattr(type(n.peers), "warning", lambda self, *a: strikes.append(a))
    error = chain_ops._apply_blocks_locked(n, db, [], PEER)
    assert digest.not_peer_fault(error) and not strikes


# --------------------------------------------------------------------------------------------- storage
@pytest.mark.parametrize("end", ["abort", "close"])
def test_a_stalled_snapshot_client_does_not_block_the_store(tmp_path, end):
    s = kvstore.LmdbKVStore(str(tmp_path / "s"), dbs=("a",), map_size=64 << 20, sync=False)
    with s.txn(write=True) as t:
        for i in range(6000):
            t.put(s.open_db("a"), i.to_bytes(4, "big"), os.urandom(1000))
    ours, theirs = socket.socketpair()                                  # theirs never reads

    def stream():
        try:
            s.copy_to_fileobj(ours)
        except Exception:
            pass                                                        # cut off, as it should be
    streamer = threading.Thread(target=stream, daemon=True)
    streamer.start()
    time.sleep(0.5)
    assert streamer.is_alive()
    if end == "abort":
        def act():
            with pytest.raises(KeyError):
                with s.txn(write=True) as t:
                    t.put(s.open_db("a"), b"k", b"v")
                    raise KeyError
    else:
        act = s.close
    worker = threading.Thread(target=act, daemon=True)
    worker.start()
    worker.join(20)
    blocked = worker.is_alive()
    theirs.close()
    streamer.join(20)
    ours.close()
    assert not blocked
    if end == "abort":
        with s.txn() as t:
            assert t.get(s.open_db("a"), b"k") is None
        s.close()


# --------------------------------------------------------------------------------------------- snapshot
def test_the_newest_checkpoint_has_a_difficulty():
    assert max(ve.MAINNET_CHECKPOINTS) in mainnet_history.CHECKPOINT_DIFFICULTY


START = 200


@pytest.fixture(scope="module")
def key():
    from Cryptodome.PublicKey import RSA
    from polysign.signer_rsa import SignerRSA
    k = RSA.generate(1024)
    pem = k.publickey().export_key().decode()
    return k, base64.b64encode(pem.encode()).decode(), SignerRSA.public_key_to_address(pem)


def _signed_chain(path, key, tip=START + 5, alter=None, diff=None):
    """Coinbase-only blocks, signed above START, with the difficulty records the rules give."""
    from Cryptodome.Hash import SHA
    from Cryptodome.Signature import PKCS1_v1_5
    k, pub, addr = key
    s = BlockStore(path, map_size=64 << 20)
    prev, record = "0" * 56, Decimal(60)
    for h in range(1, tip + 1):
        head = ["%.2f" % (1600000000 + 60 * h), addr, addr, "0.00000000"]
        sig = "c2ln"
        if h > START:
            sig = base64.b64encode(PKCS1_v1_5.new(k).sign(
                SHA.new(bs.signature_buffer(*head, "0", str(h))))).decode()
            need = difficulty.next_difficulty(s, h - 1, record, difficulty.window_timestamps(s, h - 1), None)[0]
            record = Decimal(str(difficulty.recorded(max(need, difficulty.MIN_DIFFICULTY))))
        tx = [*head, sig, pub, "0", str(h)]
        if alter:
            alter(h, tx)
        bh = bs.block_hash_at(h, None, [tuple(tx)], prev)
        s.commit_block(h, bh, [[h, *tx[:6], bh, "0", "12", *tx[6:]]],
                       difficulty=(diff or {}).get(h, float(record)), fork_height=None)
        prev = bh
    return s


@pytest.mark.parametrize("fault", [None, "signature", "difficulty", "anchor", "work", "time"])
def test_blocks_above_the_last_checkpoint_are_proven(monkeypatch, tmp_path, key, fault):
    monkeypatch.setitem(mainnet_history.CHECKPOINT_DIFFICULTY, START, Decimal(90 if fault == "anchor" else 60))
    bad = START + 3

    def alter(h, tx):
        if h == bad and fault == "signature":
            tx[7] += "x"
        if h == bad and fault == "time":
            tx[0] = "%.2f" % (1600000000 + 60 * (h - 1))       # its parent's
    seen = []

    def work(node, processor, block, miner_tx, last_tx, diff, trusted):
        seen.append((block.block_height_new, node.last_block_hash, diff[0], trusted))
        if fault == "work" and block.block_height_new == bad:
            raise ValueError("Difficulty too low")
    monkeypatch.setattr(digest, "required_work_met", work)
    s = _signed_chain(str(tmp_path / "s"), key, alter=alter, diff={bad: 50.5} if fault == "difficulty" else None)
    node = types.SimpleNamespace(is_mainnet=True, is_testnet=False, is_regnet=False, fork_height=None)
    try:
        if fault is None:
            sp._prove_recent(node, s, START, None)
            assert [x[0] for x in seen] == list(range(START + 1, START + 6))
            assert all(x[1] == s.block_hash(x[0] - 1) and x[2] == float(s.difficulty(x[0])) and x[3] is False
                       for x in seen)
        else:
            with pytest.raises(sp.SnapshotRefused, match=f"block {START + 1 if fault == 'anchor' else bad}"):
                sp._prove_recent(node, s, START, None)
    finally:
        s.close()
