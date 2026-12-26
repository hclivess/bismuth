"""Consensus/admission hardening (review findings A1-A9) — hermetic, no node process.

A1 over-length address padding mint · A2 non-canonical signature re-encoding replay · A3 dedup txid ==
indexed txid · A4 mempool admits what blocks reject · A5 pre-fork mempool operation/openfield bounds ·
A7 restart-resumable lock-in scan · A8 lock dropped on a rollback below lock-in · A9 is_sequence.

Run with: python3 -m pytest tests/test_consensus_hardening.py -v
"""
import base64
import hashlib
import os
import random
import sys
import threading
import time
from decimal import Decimal

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from Cryptodome.PublicKey import RSA  # noqa: E402

import bismuth_serialize  # noqa: E402
import block_store  # noqa: E402
import digest  # noqa: E402
import digest_tx  # noqa: E402
import essentials  # noqa: E402
import fork  # noqa: E402
import hd_wallet  # noqa: E402
import mempool as mp_mod  # noqa: E402
from block_store import BlockStore  # noqa: E402
from polysign.signer import SignerType  # noqa: E402
from polysign.signerfactory import SignerFactory, is_canonical_b64  # noqa: E402

SMALL = 1 << 26
OTHER = "b" * 56


# --------------------------------------------------------------------------------------------- helpers
class Cfg:
    version = "regnet"
    debug = False
    mandatory_message = {}


class Log:
    def __init__(self):
        self.msgs = []

    def warning(self, m, *a):
        self.msgs.append(str(m))
    info = error = warning


class _Logger:
    def __init__(self):
        self.app_log = Log()


@pytest.fixture(scope="module")
def ident():
    key = RSA.generate(1024)
    pub_pem = key.publickey().exportKey().decode("utf-8")
    pub_b64 = base64.b64encode(pub_pem.encode("utf-8"))
    return key, pub_b64, hashlib.sha224(pub_pem.encode("utf-8")).hexdigest()


def _signed(ident, amount, ts=None, recipient=OTHER, op="", of="", post_fork=False):
    key, pub_b64, addr = ident
    ts = "%.2f" % (time.time() - 5 if ts is None else ts)
    return list(essentials.sign_rsa(ts, addr, recipient, amount, op, of, key, pub_b64, post_fork))


@pytest.fixture
def ledger(tmp_path, ident):
    s = BlockStore(str(tmp_path / "ledger"), map_size=SMALL)
    addr = ident[2]
    s.commit_block(1, "%056x" % 1, [("1", "1000", "genesis", addr, "0", "g", "pk", "%056x" % 1, "0", "1", "1",
                                     "genesis")], difficulty=16)
    s.commit_block(2, "%056x" % 2, [("2", "1060", addr, addr, "0", "cb2", "pk", "%056x" % 2, "0", "10", "0",
                                     "n")], difficulty=16)
    yield s                                                     # addr holds 11 BIS
    s.close()


def _pool(fork_height=None):
    p = mp_mod.Mempool(Log(), Cfg(), threading.Lock())
    p.fork_height = fork_height
    return p


def _merge(pool, tx, ledger):
    return pool.merge([tx], "127.0.0.1", ledger=ledger, size_bypass=True)


def _respell_b64(sig):
    """Same decoded bytes, different (non-canonical) spelling: set a spare bit in the last data char."""
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
    body = sig.rstrip("=")
    pad = sig[len(body):]
    assert pad, "test needs a padded signature (spare bits)"
    last = alphabet.index(body[-1])
    alt = body[:-1] + alphabet[last + 1] + pad
    assert base64.b64decode(alt) == base64.b64decode(sig) and alt != sig
    return alt


# ----------------------------------------------------------------------------------------------- the gate
def test_is_post_fork_gate():
    assert fork.is_post_fork(None, 10) is False
    assert fork.is_post_fork(10, None) is False
    assert fork.is_post_fork(10, 9) is False
    assert fork.is_post_fork(10, 10) is True          # inclusive at fork_height
    assert fork.is_post_fork(10, 11) is True


# ------------------------------------------------------------------------------------------------- A3
def test_dedup_txid_matches_indexed_txid_for_float_timestamp():
    ts = 1700000000.865                               # Decimal(float) = ...865000009..., str() = '...865'
    raw = [ts, "a" * 56, OTHER, "1.5", "sig", "pk", "op", "of"]
    tx = digest_tx.Transaction()
    tx.from_raw_transaction(raw, 0, 2, block_height=20, fork_height=10)
    conv = tx.to_tuple()
    assert conv[0] == "1700000000.87"
    dedup = bismuth_serialize.tx_id_at(20, 10, str(conv[0]), str(conv[1]), str(conv[2]), str(conv[3]),
                                       str(conv[6]), str(conv[7]))
    # the stored row (process_transaction_balances form) -> block_store.txid_of (what commit_block indexes)
    row = ["20", "%.2f" % digest_tx.quantize_two(ts), "a" * 56, OTHER, "1.50000000", "sig", "pk", "h",
           "0.01", "0", "op", "of"]
    assert block_store.txid_of(row, 10) == dedup
    # the old raw-str dedup path disagreed (rounded half-even from the '.865' text)
    old = bismuth_serialize.tx_id_at(20, 10, str(ts), "a" * 56, OTHER, "1.5", "op", "of")
    assert old != dedup


def test_check_duplicate_signatures_postfork_uses_converted_txid():
    ts = 1700000000.865
    raw = [[ts, "a" * 56, OTHER, "1.5", "sigA", "pk", "", ""],
           [ts, "c" * 56, "c" * 56, "0", "nonce", "hf2", "", ""]]
    seen = {}

    class Store:
        def signature_exists(self, s, h):
            return False

        def txid_height(self, t):
            seen.setdefault("q", []).append(t)
            return 5 if t == want else None

    class DB:
        store = Store()

    class N:
        fork_height = 10
        last_block = 19
    bi = digest_tx.Block(N())
    bi.tx_count = 2
    for i, r in enumerate(raw):
        t = digest_tx.Transaction()
        t.from_raw_transaction(r, i, 2, block_height=20, fork_height=10)
        bi.transaction_list_converted.append(t.to_tuple())
    c = bi.transaction_list_converted[0]
    want = bismuth_serialize.tx_id_at(20, 10, c[0], c[1], c[2], c[3], c[6], c[7])
    proc = digest.BlockProcessor(N(), DB(), "t")
    with pytest.raises(ValueError, match="already in ledger \\(txid\\)"):
        proc.check_duplicate_signatures(raw, bi)


# ------------------------------------------------------------------------------------------------- A1
def test_postfork_rejects_over_length_fields_prefork_truncates():
    R = "a" * 56
    pad = [1700000000.0, R + "0", OTHER, "1", "sig", "pk", "", ""]
    t = digest_tx.Transaction()
    t.from_raw_transaction(pad, 0, 2, block_height=5, fork_height=10)       # pre-fork: frozen truncation
    assert t.received_address == R
    for i, bad in ((1, R + "0"), (2, OTHER + "x"), (4, "s" * (essentials.MAX_TX_SIGNATURE_LEN + 1)),
                   (5, "p" * (essentials.MAX_TX_PUBKEY_LEN + 1))):
        raw = [1700000000.0, R, OTHER, "1", "sig", "pk", "", ""]
        raw[i] = bad
        with pytest.raises(ValueError, match="post-fork"):
            digest_tx.Transaction().from_raw_transaction(raw, 0, 2, block_height=10, fork_height=10)


def test_postfork_debit_sum_uses_canonical_address():
    class N:
        base_fee = None
        last_block = 0
        is_mainnet = False
    proc = digest.BlockProcessor(N(), None, "t")
    R = "a" * 56
    conv = [("1700000000.00", R, OTHER, "5.00000000", "s", "p", "", ""),
            ("1700000000.00", "c" * 56, "c" * 56, "0.00000000", "n", "", "", "")]
    debit, fees = proc._block_address_totals(conv, 10, post_fork=True)[R]
    assert debit == Decimal("5") and fees == Decimal("0.01")


def test_mempool_rejects_padded_address_all_heights(ident, ledger):
    tx = _signed(ident, 1.0)
    tx[1] = tx[1] + "0"
    for fh in (None, 1):
        res = _merge(_pool(fh), tx, ledger)
        assert "Success" not in res and any("Invalid address" in r for r in res)


# ------------------------------------------------------------------------------------------------- A2
def test_canonical_signature_rules():
    good = base64.b64encode(b"\x01\x02\x03\x04").decode()           # 'AQIDBA=='
    assert is_canonical_b64(good)
    assert not is_canonical_b64(_respell_b64(good))                 # spare bits
    assert not is_canonical_b64(good[:2] + "\n" + good[2:])         # junk char
    assert not is_canonical_b64(good.rstrip("="))                   # missing padding
    signer = SignerFactory.from_seed("a" * 64, signer_type=SignerType.ECDSA)
    tx = hd_wallet.sign_transaction(signer, "1718000000.00", signer.address(), OTHER, "1", post_fork=True)

    def verify(signature):
        SignerFactory.verify_tx_signature(True, *tx[:4], *tx[6:], signature, "")
    verify(tx[4])
    for alt in (tx[4].upper(), " " + tx[4], tx[4][:-1]):
        with pytest.raises(ValueError):
            verify(alt)


def test_mempool_rejects_respelled_signature_replay(ident, ledger):
    tx = _signed(ident, 1.0)
    alt = list(tx)
    alt[4] = _respell_b64(tx[4])
    # the lenient verifier accepts the respelled signature — that is the replay vector
    SignerFactory.verify_bis_signature(alt[4], alt[5],
                                       bismuth_serialize.signature_buffer(*[alt[i] for i in (0, 1, 2, 3, 6, 7)]),
                                       alt[1])
    pool = _pool()
    assert "Success" in _merge(pool, tx, ledger)
    res = _merge(pool, alt, ledger)
    assert "Success" not in res and any("Non-canonical" in r for r in res)


def test_block_postfork_rejects_noncanonical_signature():
    class N:
        fork_height = 10
        pk_registry = None
    raw = [time.time() - 5, "a" * 56, OTHER, "1", "AQIDBB==", "cGs=", "", ""]    # spare bits set
    t = digest_tx.Transaction()
    t.from_raw_transaction(raw, 0, 2, block_height=10, fork_height=10)
    with pytest.raises(ValueError, match="canonically"):
        t.validate(N(), time.time(), 10)


# ------------------------------------------------------------------------------------------------- A4
def test_mempool_sender_type_gate_prefork(ident, ledger, monkeypatch):
    tx = _signed(ident, 1.0)
    monkeypatch.setattr(SignerFactory, "address_is_post_fork_sender_type", classmethod(lambda c, a: True))
    res = _merge(_pool(None), tx, ledger)
    assert any("requires hf2" in r for r in res)


def test_mempool_postfork_txid_dedup_ledger_and_pool(ident, ledger, monkeypatch):
    tx = _signed(ident, 0.5, post_fork=True)  # post-fork: the block-2 reward (10) is still immature -> 1 BIS spendable
    txid = bismuth_serialize.tx_id_v2_s(tx[0], tx[1], tx[2], "%.8f" % 0.5, tx[6], tx[7])
    monkeypatch.setattr(BlockStore, "txid_height", lambda self, t: 7 if t == txid else None)
    res = _merge(_pool(1), tx, ledger)
    assert any("already in our ledger (txid)" in r for r in res)
    monkeypatch.setattr(BlockStore, "txid_height", lambda self, t: None)
    pool = _pool(1)
    assert "Success" in _merge(pool, tx, ledger)
    assert pool.pool.txids == {txid: tx[4]}
    pool.delete_transaction(tx[4])
    assert pool.pool.txids == {}


def test_mempool_revalidate_drops_now_invalid(ident, ledger):
    pool = _pool(None)
    tx = _signed(ident, 1.0)
    assert "Success" in _merge(pool, tx, ledger)
    pool.pool.add(("%.2f" % time.time(), "a" * 56, OTHER, "1.00000000", "junk", "pk", "", "", 0))
    pool.revalidate(ledger=ledger)
    assert pool.sig_check(tx[4]) and not pool.sig_check("junk")


def test_strict_utf8_fields():
    assert digest_tx.wire_fields_strict_utf8(["a", 1.5, b"\xff", "ü"])
    assert not digest_tx.wire_fields_strict_utf8(["a", "x\ud800"])


def test_mempool_rejects_lone_surrogate(ident, ledger):
    tx = _signed(ident, 1.0, of="hi\ud800")
    res = _merge(_pool(), tx, ledger)
    assert any("Malformed" in r for r in res)


# ------------------------------------------------------------------------------------------------- A5
def test_mempool_prefork_operation_bound_counts_bytes(ident, ledger):
    over_op = _signed(ident, 0.5, op="é" * 16)                  # 16 chars, 32 UTF-8 bytes
    res = _merge(_pool(), over_op, ledger)
    assert any("Invalid operation" in r for r in res)
    ok = _signed(ident, 0.5, op="x" * 30)
    assert "Success" in _merge(_pool(), ok, ledger)


def test_mempool_postfork_operation_uncapped(ident, ledger):
    # hf2 (3f3fb86a): operation/openfield are free-form and uncapped for every tx post-fork
    assert "Success" in _merge(_pool(1), _signed(ident, 0.5, op="x" * 31, post_fork=True), ledger)


def test_mempool_mandatory_message_is_prefork_only(ident, ledger):
    cfg = type("C", (), {"version": "regnet", "debug": False, "mandatory_message": {OTHER: "memo"}})()
    pre, post = _pool(), _pool(1)
    pre.config = post.config = cfg
    assert any("Missing message" in r for r in _merge(pre, _signed(ident, 1.0), ledger))
    assert not any("Missing message" in r for r in _merge(post, _signed(ident, 1.0), ledger))


# ------------------------------------------------------------------------------------------------- A7
@pytest.mark.parametrize("seed", range(12))
def test_resume_scan_identical_to_full_scan(seed):
    rnd = random.Random(seed)
    w = rnd.choice([3, 5, 10])
    tip = rnd.randint(50, 400)
    sig = {h for h in range(1, tip + 1) if rnd.random() < 0.85}
    rs = lambda h: h in sig                                        # noqa: E731
    rh = lambda h: "h%d" % h                                       # noqa: E731
    full = fork.dynamic_fork_height(rs, tip, w, 100, 2)
    # scan in restart-sized steps, persisting the checkpoint between them
    state, lock = None, None
    for t in range(w, tip + 1, rnd.randint(7, 60)):
        lock, state = fork.resume_lockin_scan(rs, rh, t, state, w, margin=rnd.randint(1, 30))
        if lock is not None:
            break
    if lock is None:
        lock, state = fork.resume_lockin_scan(rs, rh, tip, state, w, margin=5)
    got = None if lock is None else fork.next_fork_boundary(lock + 2, 100)
    assert got == full


def test_resume_scan_stale_checkpoint_falls_back_to_full():
    rs = lambda h: h >= 3                                          # noqa: E731
    stale = {"h": 50, "hash": "OLD", "run": 0}
    lock, st = fork.resume_lockin_scan(rs, lambda h: "h%d" % h, 100, stale, 10, margin=10)
    assert lock == 12


class _FakeStore:
    def __init__(self, signal_from=None):
        self.signal_from = signal_from
        self.reads = 0

    def last_openfield(self, h):
        self.reads += 1
        return "hf2" if self.signal_from is not None and h >= self.signal_from else "nonce"

    def block_hash(self, h):
        return "hash%d" % h


class _FakeDB:
    def __init__(self, store):
        self.store = store


def _node(tmp_path, tip):
    n = type("N", (), {})()
    n.last_block = tip
    n.ledger_path = str(tmp_path / "ledger.db")
    n.fork_height = None
    n.logger = _Logger()
    n.is_regnet = True
    n.fork_window, n.fork_boundary, n.fork_bury = 10, 100, 2
    return n


def test_restart_resumes_scan_from_sidecar(tmp_path, monkeypatch):
    monkeypatch.setattr(block_store, "as_ledger", lambda o: o.store if hasattr(o, "store") else o)
    st = _FakeStore()
    db = _FakeDB(st)
    n = _node(tmp_path, 5000)
    digest.update_fork_height(n, db)
    assert n.fork_height is None and st.reads >= 4000             # first ever start: full scan
    saved = fork.load_scan_state(n.ledger_path, "hf2")
    assert saved and saved["h"] == 5000 - fork.SCAN_CHECKPOINT_MARGIN
    st.reads = 0
    n2 = _node(tmp_path, 5003)                                     # "restart"
    digest.update_fork_height(n2, db)
    assert st.reads <= fork.SCAN_CHECKPOINT_MARGIN + 10           # resumed, not from genesis


def test_restart_resume_yields_identical_lockin(tmp_path, monkeypatch):
    monkeypatch.setattr(block_store, "as_ledger", lambda o: o.store if hasattr(o, "store") else o)
    st = _FakeStore()
    db = _FakeDB(st)
    digest.update_fork_height(_node(tmp_path, 3000), db)           # persists a checkpoint, no lock
    st.signal_from = 3500                                          # chain grew with signalling blocks
    n = _node(tmp_path, 4200)
    digest.update_fork_height(n, db)
    full = fork.dynamic_fork_height(lambda h: h >= 3500, 4200, 10, 100, 2)
    assert n.fork_height == full == fork.next_fork_boundary(3509 + 2, 100)
    assert fork.load_lockin_height(n.ledger_path, "hf2") == 3509


# ------------------------------------------------------------------------------------------------- A8
def test_rollback_below_lockin_drops_and_rederives(tmp_path, monkeypatch):
    monkeypatch.setattr(block_store, "as_ledger", lambda o: o.store if hasattr(o, "store") else o)
    st = _FakeStore(signal_from=100)
    db = _FakeDB(st)
    n = _node(tmp_path, 200)
    digest.update_fork_height(n, db)
    assert n.fork_height == fork.next_fork_boundary(109 + 2, 100)
    # a deep reorg replaced the chain below the lock-in block with one that never signalled
    st.signal_from = None
    n.last_block = 105
    digest.update_fork_height(n, db)
    assert n.fork_height is None
    assert fork.load_locked_height(n.ledger_path, "hf2") is None


def test_pinned_height_is_never_dropped(tmp_path, monkeypatch):
    monkeypatch.setattr(block_store, "as_ledger", lambda o: o.store if hasattr(o, "store") else o)
    n = _node(tmp_path, 3)
    fork.save_locked_height(n.ledger_path, "hf2", 10)              # operator pin: no lock-in recorded
    n.fork_height = 10
    digest.update_fork_height(n, _FakeDB(_FakeStore()))
    assert n.fork_height == 10


# ------------------------------------------------------------------------------------------------- A9
def test_is_sequence():
    assert essentials.is_sequence([1]) and essentials.is_sequence((1,))
    assert not essentials.is_sequence("abc")
    assert not essentials.is_sequence({"a": 1})
    assert not essentials.is_sequence(b"ab")
    assert not essentials.is_sequence(5)


def test_mempool_regnet_detection_unified():
    p = mp_mod.Mempool(Log(), type("C", (), {"version": "regnet2"})(), threading.Lock())
    assert p._is_regnet()                                          # "regnet" in version, like the digester
    p.node = type("N", (), {"is_regnet": False})()
    assert not p._is_regnet()
