"""
The mempool under congestion (mempool.TxPool and the capacity rule of Mempool.merge): a full pool admits a tx only
by dropping ones that pay less per byte. The nominal amount and the sender address buy nothing.

Run with: python3 -m pytest tests/test_mempool_antispam.py -v
"""
import random
import time

import pytest

import block_limits
import mempool
from mempool import TxPool
from polysign.signerfactory import SignerFactory
from test_mempool_memory import Cfg, Log, ident, ledger, _signed  # noqa: F401  (fixtures)


def _tx(sig, amount="1", operation="", openfield="", sender="a"):
    return ("%.2f" % time.time(), sender, "b", amount, sig, "", operation, openfield, 0)


def test_best_fee_per_byte_first_then_oldest():
    pool = TxPool()
    for tx in (_tx("s1"), _tx("s2"), _tx("s3", openfield="x" * 1000), _tx("s4", operation="token:issue"),
               _tx("s5", openfield="alias=me")):
        pool.add(tx)
    assert [t[4] for t in pool.best_first()] == ["s4", "s5", "s1", "s2", "s3"]


def test_only_a_better_paying_tx_displaces_and_only_as_many_as_needed():
    pool = TxPool()
    for i in range(3):
        pool.add(_tx("plain%d" % i))
    limit, size = pool.bytes, block_limits.tx_bytes(_tx("plain0"))
    rich = TxPool.rate(_tx("n", amount="1000000"), False)
    assert rich < TxPool.rate(_tx("n"), False)                          # an amount only makes the tx longer
    assert pool.displaced_by(size, TxPool.rate(_tx("plain9"), False), limit) is None
    assert pool.displaced_by(size, 1.0, limit) == ["plain2"]            # equal ones: the newest goes first
    assert pool.displaced_by(size + 1, 1.0, limit) == ["plain2", "plain1"]
    assert pool.displaced_by(limit + 1, 1.0, limit) is None             # does not fit even alone
    assert pool.displaced_by(0, 0.0, limit) == []


def test_indexes_follow_every_add_and_remove():
    rnd, pool, model = random.Random(4), TxPool(), {}
    for step in range(3000):
        sig = "s%d" % rnd.randrange(60)
        if rnd.random() < 0.5:
            tx = _tx(sig, openfield="x" * rnd.randrange(50), sender="a%d" % rnd.randrange(5))
            pool.add(tx, post_fork=True, txid="t" + sig)
            model.pop(sig, None)
            model[sig] = tx
        else:
            pool.remove(sig)
            model.pop(sig, None)
    for p in (pool, pool.copy()):
        assert p.rows == model and set(p.txids) == {"t" + s for s in model}
        assert p.bytes == sum(block_limits.tx_bytes(t) for t in model.values())
        assert sorted(p.best_first()) == sorted(model.values())
        for a in range(5):
            assert p.from_sender("a%d" % a) == [t for t in model.values() if t[1] == "a%d" % a]
    twin = pool.copy()
    for sig in model:
        twin.remove(sig)
    assert (twin.bytes, twin.rows, twin.txids, twin._senders, twin._order) == (0, {}, {}, {}, [])
    assert pool.rows == model


def test_merge_into_a_full_pool(ledger, ident, monkeypatch):  # noqa: F811
    pool = mempool.Mempool(Log(), Cfg(), None)
    plain, other, data = _signed(ident, 0.1), _signed(ident, 0.2), _signed(ident, 0.1, of="x" * 500)
    alias = _signed(ident, 0.1, of="alias=me")
    assert "Success" in pool.merge([data, plain], "127.0.0.1", ledger=ledger)
    monkeypatch.setattr(mempool, "POOL_BYTES_PRE_FORK", pool.pool.bytes)
    assert "Success" in pool.merge([other], "127.0.0.1", ledger=ledger)
    assert set(pool.pool.rows) == {plain[4], other[4]}                  # the data tx paid least per byte
    monkeypatch.setattr(mempool, "POOL_BYTES_PRE_FORK", pool.pool.bytes)
    verified = []
    monkeypatch.setattr(SignerFactory, "verify_tx_signature", lambda *a, **k: verified.append(1))
    assert any("full" in r for r in pool.merge([data], "127.0.0.1", ledger=ledger))
    assert not verified                                                 # refused before the costly check
    pool.merge([data], "127.0.0.1", ledger=ledger, size_bypass=True)
    assert pool.count() == 3
    assert "Success" in pool.merge([alias], "127.0.0.1", ledger=ledger)
    assert alias[4] in pool.pool.rows and data[4] not in pool.pool.rows


def test_an_invalid_tx_displaces_nothing(ledger, ident, monkeypatch):  # noqa: F811
    pool = mempool.Mempool(Log(), Cfg(), None)
    plain = _signed(ident, 0.1)
    forged = _signed(ident, 0.1, op="token:issue")
    forged[3] = "0.20000000"
    pool.merge([plain], "127.0.0.1", ledger=ledger)
    monkeypatch.setattr(mempool, "POOL_BYTES_PRE_FORK", pool.pool.bytes)
    assert "Success" not in pool.merge([forged], "127.0.0.1", ledger=ledger)
    assert list(pool.pool.rows) == [plain[4]]


@pytest.mark.parametrize("text,ok", [("plain", True), ("žluťoučký 漢字", True), ("\U0001f600 \U0001f680", True),
                                     ("\U0001fae8", False), ("", True), ("͸", False)])
def test_text_that_nodes_may_spell_differently_is_refused_before_hf2(ledger, ident, text, ok):  # noqa: F811
    pool = mempool.Mempool(Log(), Cfg(), None)
    assert ("Success" in pool.merge([_signed(ident, 0.1, of=text)], "127.0.0.1", ledger=ledger)) is ok
