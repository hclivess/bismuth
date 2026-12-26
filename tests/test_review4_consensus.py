"""Consensus and chain-operation regressions of the fourth review, hermetic."""
import os
import sys
import threading
import types
from decimal import Decimal

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import chain_ops  # noqa: E402
import difficulty  # noqa: E402
import digest  # noqa: E402
from block_store import BlockStore  # noqa: E402
from dbhandler import DbHandler  # noqa: E402

A, M = "a" * 56, "c" * 56


class _Quiet:
    def __getattr__(self, name):
        return lambda *a, **k: None


def _node(**kw):
    rewards = []
    peers = types.SimpleNamespace(is_banned=lambda ip: False, reward=rewards.append, rewards=rewards,
                                  warning=lambda *a: False, penalize=lambda *a: None, consensus=None)
    n = types.SimpleNamespace(is_mainnet=False, is_testnet=False, is_regnet=True, fork_height=None, last_block=2,
                              last_block_hash="h2", hdd_block=2, hdd_hash="h2", IS_STOPPING=False, checkpoint=0,
                              logger=types.SimpleNamespace(app_log=_Quiet()), peers=peers,
                              plugin_manager=_Quiet(), db_lock=threading.Lock(), ledger_path=None)
    n.__dict__.update(kw)
    return n


@pytest.fixture
def store(tmp_path):
    s = BlockStore(str(tmp_path / "ledger"), map_size=1 << 26)
    for h, ts in ((1, "1700000000.00"), (2, "1700000060.01")):
        s.commit_block(h, "h%d" % h, [(str(h), ts, M, M, "0", "cb%d" % h, "pk", "h%d" % h, "0", "10", "0", "n")],
                       difficulty=16)
    yield s
    s.close()


@pytest.fixture
def pool(monkeypatch):
    p = types.SimpleNamespace(lock=threading.Lock(), log=[], fork_height=None, pk_registry=None)
    p.revalidate = lambda ledger=None, senders=None: p.log.append("revalidate")
    p.merge = lambda tx, *a, **k: p.log.append(tx[4]) or []
    monkeypatch.setattr(digest.mp, "MEMPOOL", p)
    return p


# ------------------------------------------------------------------------------------------- digest_block
def _digest(monkeypatch, node, store, process):
    monkeypatch.setattr(digest, "process_block_data", process)
    monkeypatch.setattr(digest, "checkpoint_set", lambda n: None)
    return digest.digest_block(node, [], None, "1.2.3.4", DbHandler(store, node=node))


def test_only_an_accepted_block_is_rewarded(monkeypatch, store, pool):
    node = _node()
    _digest(monkeypatch, node, store, lambda *a: "h2")
    assert node.peers.rewards == []

    def accept(n, *a):
        n.last_block += 1
        return "h3"
    _digest(monkeypatch, node, store, accept)
    assert node.peers.rewards == ["1.2.3.4"]


@pytest.mark.parametrize("data", [None, 5])
def test_malformed_data_never_keeps_the_ledger_lock(monkeypatch, store, pool, data):
    node = _node()
    with pytest.raises(ValueError):
        digest.digest_block(node, data, None, "1.2.3.4", DbHandler(store, node=node))
    assert not node.db_lock.locked()


def test_moved_tip_is_reported_as_skipped(store, pool):
    seen = []
    node = _node(plugin_manager=types.SimpleNamespace(execute_action_hook=lambda name, d: seen.append((name, d))))
    digest.digest_block(node, [], None, "1.2.3.4", DbHandler(store, node=node), base_hash="old")
    assert seen == [("digestblock", {"failed": "skipped", "ip": "1.2.3.4"})] and not node.db_lock.locked()


# ------------------------------------------------------------------------------------------- parent timestamp
def test_parent_timestamp_has_one_source(store):
    raw = Decimal(1700000060.01)
    assert difficulty.parent_timestamp(store, None) == raw != Decimal("1700000060.01")
    assert difficulty.parent_timestamp(store, 4) == raw                        # block 3 is still legacy
    assert difficulty.parent_timestamp(store, 3) == Decimal("1700000060.01")
    for fork_height in (None, 3):
        node = _node(fork_height=fork_height)
        difficulty.difficulty(node, store)
        assert node.last_block_timestamp == DbHandler(store, node=node).last_block_timestamp() \
            == difficulty.parent_timestamp(store, fork_height)


def test_a_block_is_compared_with_its_parent_not_with_a_leftover(monkeypatch, store):
    """The first block of a batch follows the same rule as the rest, whatever the node object last held."""
    node = _node(last_block_timestamp=Decimal(0))
    monkeypatch.setattr(digest, "sync_mempool_fork_view", lambda *a: None)
    monkeypatch.setattr(digest, "update_fork_height", lambda *a: None)
    seen = []

    class Processor:
        def convert_transactions(self, *a):
            seen.append(node.last_block_timestamp)
            raise ValueError("enough")
    with pytest.raises(ValueError, match="enough"):
        digest.process_block_data(node, [[]], Processor(), DbHandler(store, node=node), "t")
    assert seen == [Decimal(1700000060.01)]


# ------------------------------------------------------------------------------------------- balance
def test_one_transaction_may_not_exceed_the_balance_even_when_the_debit_does_not_show_it(store):
    """The raw debit sum is keyed by the address as sent. The transaction's own amount is checked as well: the one
    intended difference from the 4.7.0.1 verdicts, for a block no node ever produced."""
    proc = digest.BlockProcessor(_node(), DbHandler(store, node=_node()), "t")
    with pytest.raises(ValueError):
        proc._validate_balance(M, "50.00000000", Decimal(0), Decimal(0), {}, {})
    proc._validate_balance(M, "20.00000000", Decimal(20), Decimal(0), {}, {})


# ------------------------------------------------------------------------------------------- rollback
def test_a_rollback_revalidates_the_pool(store, pool):
    node = _node()
    chain_ops.rollback(node, DbHandler(store, node=node), 2)
    assert store.tip() == 1 and pool.log == ["revalidate"]


def test_rolling_to_an_ancestor_returns_what_it_removed(store):
    node = _node()
    db = DbHandler(store, node=node)
    db.tokens_rollback = db.aliases_rollback = lambda *a: None
    assert [r[0] for r in chain_ops._roll_to_locked(node, db, 1)] == [2]
    assert node.last_block == 1 and node.last_block_timestamp == Decimal(1700000000)


def test_removed_payments_go_back_to_the_pool(store, pool):
    node = _node()
    rows = [(2, 1.0, A, M, "1", "sig", "pk", "h2", "0.01", 0, "", ""), (2, 1.0, M, M, "0", "cb", "pk", "h2", 0, 10, "", "")]
    assert chain_ops._merge_removed(node, DbHandler(store, node=node), rows, "1.2.3.4") == 1
    assert pool.log == ["sig"]
