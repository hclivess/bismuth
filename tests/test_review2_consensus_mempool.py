"""Review pass 2 — consensus / mempool findings (hermetic, no node process).

M1 a NaN timestamp passed every mempool time check, was never purged and wedged every block template
M2 one malformed amount (NaN / beyond u64 units) aborted the whole merge batch
M3 expired-but-unpurged txs (purge runs ~every 30 min) were still handed to block templates
M4 post-fork the mempool admitted at a stale (or, after a restart, the static) base fee, not the next block's
M5 after a block, pool txs whose sender the block spent from were never re-checked (overspending templates)
M6 BlockProcessor recomputed the per-address block totals once per tx (O(n^2) per block)

Run with: python3 -m pytest tests/test_review2_consensus_mempool.py -v
"""
import base64
import hashlib
import os
import sys
import threading
import time
from decimal import Decimal

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from Cryptodome.PublicKey import RSA  # noqa: E402

import bismuth_serialize  # noqa: E402
import digest  # noqa: E402
import digest_tx  # noqa: E402
import essentials  # noqa: E402
import fee_dynamics  # noqa: E402
import mempool as mp_mod  # noqa: E402
from block_store import BlockStore  # noqa: E402
from polysign.signerfactory import SignerFactory, SignerType  # noqa: E402

SMALL = 1 << 26
OTHER = "b" * 56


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


def _sign_raw(ident, ts, amount, recipient=OTHER, op="", of=""):
    """Sign the exact strings given (no amount normalisation), as a hostile wallet can."""
    key, pub_b64, addr = ident
    buf = bismuth_serialize.signature_buffer(str(ts), addr, recipient, str(amount), op, of)
    signer = SignerFactory.from_private_key(key.exportKey().decode("utf-8"), SignerType.RSA)
    sig = signer.sign_buffer_for_bis(buf).decode("utf-8")
    return [str(ts), addr, recipient, str(amount), sig, pub_b64.decode("utf-8"), op, of]


def _now_ts(back=5):
    return "%.2f" % (time.time() - back)


def _commit_genesis(s, addr):
    s.commit_block(1, "%056x" % 1, [("1", "1000", "genesis", addr, "0", "g", "pk", "%056x" % 1, "0", "1", "1",
                                     "genesis")], difficulty=16)
    s.commit_block(2, "%056x" % 2, [("2", "1060", addr, addr, "0", "cb2", "pk", "%056x" % 2, "0", "10", "0",
                                     "n")], difficulty=16)


@pytest.fixture
def ledger(tmp_path, ident):
    s = BlockStore(str(tmp_path / "ledger"), map_size=SMALL)
    _commit_genesis(s, ident[2])
    yield s                                                     # addr holds 11 BIS
    s.close()


def _pool(fork_height=None):
    p = mp_mod.Mempool(Log(), Cfg(), threading.Lock())
    p.fork_height = fork_height
    return p


def _merge(pool, txs, ledger):
    return pool.merge(txs, "127.0.0.1", ledger=ledger, size_bypass=True)


# --------------------------------------------------------------------------------------------------- M1
def test_mempool_rejects_nan_timestamp(ident, ledger):
    tx = _sign_raw(ident, "nan", "1.00000000")
    # the block path can never accept it (Decimal ordering against NaN raises)
    t = digest_tx.Transaction()
    t.from_raw_transaction(tx, 0, 2, 3, None)
    with pytest.raises(Exception):
        t.validate(type("N", (), {"fork_height": None, "pk_registry": None})(), 1000.0, 3)
    p = _pool()
    res = _merge(p, [tx], ledger)
    assert "Success" not in res and p.count() == 0, res


@pytest.mark.parametrize("ts", ["inf", "-inf", "NaN", "snan"])
def test_mempool_rejects_non_finite_timestamps(ident, ledger, ts):
    tx = _sign_raw(ident, ts, "1.00000000")
    p = _pool()
    assert "Success" not in _merge(p, [tx], ledger) and p.count() == 0


def test_purge_drops_non_finite_timestamp_rows():
    p = _pool()
    p._txs["s"] = ("nan", "a" * 56, OTHER, "1.00000000", "s", "pk", "", "", 0)
    p.purge()
    assert p.count() == 0


# --------------------------------------------------------------------------------------------------- M2
@pytest.mark.parametrize("bad_amount", ["nan", "1000000000000.00000000"])
def test_bad_amount_does_not_abort_the_batch(ident, ledger, bad_amount):
    bad = _sign_raw(ident, _now_ts(), bad_amount)
    good = _sign_raw(ident, _now_ts(), "0.50000000")           # (block 2's 10 BIS reward is still immature)
    p = _pool(fork_height=1)                                   # post-fork: the u64 txid pre-image path
    _merge(p, [bad, good], ledger)
    assert p.get(good[4]) is not None and p.get(bad[4]) is None


# --------------------------------------------------------------------------------------------------- M3
def test_templates_never_get_expired_or_expiring_txs(ident, ledger, monkeypatch):
    fresh = _sign_raw(ident, _now_ts(), "1.00000000")
    old = _sign_raw(ident, _now_ts(mp_mod.REFUSE_OLDER_THAN - 30), "1.00000000")
    p = _pool()
    _merge(p, [fresh, old], ledger)
    assert p.count() == 2                                       # both valid at admission
    real = time.time
    monkeypatch.setattr(mp_mod.time, "time", lambda: real() + 60)   # `old` is now past the 2 h block bound
    sigs = {r[4] for r in p.transactions()}
    assert old[4] not in sigs and fresh[4] in sigs
    assert old[4] not in {r[4] for r in p.tx_to_send("1.2.3.4")}
    # a tx inside the template margin (would expire while the block is being mined) is withheld too
    monkeypatch.setattr(mp_mod.time, "time", real)
    near = _sign_raw(ident, _now_ts(mp_mod.REFUSE_OLDER_THAN - mp_mod.TEMPLATE_EXPIRY_MARGIN // 2), "0.50000000")
    _merge(p, [near], ledger)
    assert p.get(near[4]) is not None
    assert near[4] not in {r[4] for r in p.transactions()}


# --------------------------------------------------------------------------------------------------- M4
def _heavy_ledger(tmp_path, addr):
    s = BlockStore(str(tmp_path / "heavy"), map_size=SMALL)
    _commit_genesis(s, addr)
    s.commit_block(3, "%056x" % 3, [("3", "1120", OTHER, OTHER, "0", "cb3", "pk", "%056x" % 3, "0", "0", "",
                                     "x" * 300000)], difficulty=16)
    return s


def test_mempool_admits_at_the_next_blocks_base_fee(ident, tmp_path):
    s = _heavy_ledger(tmp_path, ident[2])
    try:
        need = fee_dynamics.base_fee(essentials.BASE_FEE,
                                     s.recent_block_weights(3, fee_dynamics.WINDOW, fee_dynamics.W_UNIT, strict=True),
                                     target=fee_dynamics.TARGET_WEIGHT)
        assert need > essentials.BASE_FEE                     # congestion raised the next block's fee
        assert fee_dynamics.next_base_fee(s, 3) == need       # the shared helper the digester uses
        # sender holds 11: amount + the STATIC fee fits, amount + the next block's fee does not
        tx = _sign_raw(ident, _now_ts(), "%.8f" % (Decimal(11) - essentials.BASE_FEE))
        p = _pool(fork_height=1)
        res = _merge(p, [tx], s)
        assert p.count() == 0 and "Mempool: Cannot afford to pay fees" in res, res
        ok = _sign_raw(ident, _now_ts(), "%.8f" % (Decimal(11) - need))
        assert "Success" in _merge(p, [ok], s)
        # pre-fork the static fee still applies
        p0 = _pool()
        assert "Success" in _merge(p0, [tx], s)
    finally:
        s.close()


# --------------------------------------------------------------------------------------------------- M5
class _N:
    fork_height = None
    pk_registry = None
    is_regnet = True
    is_testnet = False
    is_mainnet = False
    base_fee = None

    def __init__(self, last_block):
        self.last_block = last_block
        self.logger = _Logger()


def test_post_commit_drops_pool_txs_the_block_made_unaffordable(ident, ledger, monkeypatch):
    addr = ident[2]
    pending = _sign_raw(ident, _now_ts(), "10.00000000")
    p = _pool()
    monkeypatch.setattr(mp_mod, "MEMPOOL", p)
    _merge(p, [pending], ledger)
    assert p.count() == 1
    # block 3 (seen elsewhere first) spends 10 of addr's 11 BIS with another tx
    rows = [("3", _now_ts(), addr, "c" * 56, "10.00000000", "othersig", "pk", "%056x" % 3, "0.01000000", "0",
             "", ""),
            ("3", _now_ts(), OTHER, OTHER, "0", "cb3", "pk", "%056x" % 3, "0", "1", "", "")]
    ledger.commit_block(3, "%056x" % 3, rows, difficulty=16)
    proc = digest.BlockProcessor(_N(3), ledger, "t")
    proc.block_transactions = list(rows)
    proc.remove_from_mempool()
    assert p.count() == 0                                       # it would overspend every template


def test_post_commit_keeps_unrelated_pool_txs(ident, ledger, monkeypatch):
    pending = _sign_raw(ident, _now_ts(), "1.00000000")
    p = _pool()
    monkeypatch.setattr(mp_mod, "MEMPOOL", p)
    _merge(p, [pending], ledger)
    rows = [("3", _now_ts(), OTHER, OTHER, "0", "cb3", "pk", "%056x" % 3, "0", "1", "", "")]
    ledger.commit_block(3, "%056x" % 3, rows, difficulty=16)
    proc = digest.BlockProcessor(_N(3), ledger, "t")
    proc.block_transactions = list(rows)
    proc.remove_from_mempool()
    assert p.get(pending[4]) is not None


# --------------------------------------------------------------------------------------------------- M6
def test_block_totals_computed_once_per_address(monkeypatch):
    n = 300
    ts = 1700000000.0
    raw = [[ts, "a" * 56, OTHER, "0.1", "s%d" % i, "pk", "", "of%d" % i] for i in range(n)]
    raw.append([ts, "c" * 56, "c" * 56, "0", "nonce", "pk", "", ""])

    class Store:
        def balance(self, a):
            return Decimal(1000)

    class DB:
        store = Store()

    node = _N(19)
    bi = digest_tx.Block(node)
    bi.tx_count = len(raw)
    for i, r in enumerate(raw):
        t = digest_tx.Transaction()
        t.from_raw_transaction(r, i, len(raw), block_height=20, fork_height=None)
        bi.transaction_list_converted.append(t.to_tuple())
    mt = digest_tx.MinerTransaction()
    mt.q_block_timestamp = digest_tx.quantize_two(ts)
    proc = digest.BlockProcessor(node, DB(), "t")
    calls = []
    real = digest.BlockProcessor._calculate_address_totals

    def counting(self, *a, **k):
        calls.append(a[1])
        return real(self, *a, **k)
    monkeypatch.setattr(digest.BlockProcessor, "_calculate_address_totals", counting)
    proc.process_transaction_balances(raw, bi, mt)
    assert len(calls) == 2, len(calls)                          # one per distinct sender
    debit, fees = real(proc, raw, "a" * 56, "", "", post_fork=False)
    assert debit == Decimal("30.00000000")
    assert len(proc.block_transactions) == n + 1


# --------------------------------------------------------------------------------------------------- F1
def test_limit_version_removes_every_retired_version():
    import fork

    class Node:
        version_allow = ["mainnet0020", "mainnet0019", "mainnet0018", "mainnet0021", "mainnet0017"]
        last_block = 0
        logger = _Logger()
    n = Node()
    fork.Fork().limit_version(n)
    assert n.version_allow == ["mainnet0021"]


# --------------------------------------------------------------------------------------------------- D1
def test_fork_reward_rollback_rolls_plugin_stores(monkeypatch):
    import chain_ops
    calls = []

    class DB:
        def rollback_under(self, h):
            calls.append(("ledger", h))
            return []

    monkeypatch.setattr(chain_ops, "_rollback_plugin_stores", lambda node, db, h: calls.append(("plugins", h)))
    monkeypatch.setattr(digest.fork, "check_postfork_reward", lambda db: False)
    node = _N(digest.fork.POW_FORK + 10)
    node.is_mainnet = True
    proc = digest.BlockProcessor(node, DB(), "t")
    with pytest.raises(ValueError, match="Rolling back"):
        proc.check_fork_reward(None)
    assert calls == [("ledger", digest.fork.POW_FORK - 1), ("plugins", digest.fork.POW_FORK - 1)]
