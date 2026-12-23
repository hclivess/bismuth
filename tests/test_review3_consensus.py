"""Consensus regressions of the third review, hermetic: the PoW pattern, the replay rule across the fork, the
order of the checks in process_block_data, and the money rules of the early mainnet chain."""
import os
import sys
import types
from decimal import Decimal

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bismuth_serialize as bs  # noqa: E402
import digest  # noqa: E402
import digest_tx  # noqa: E402
import mainnet_history as mh  # noqa: E402
import mining_heavy3  # noqa: E402
import tx_replay  # noqa: E402
import validation_exceptions as ve  # noqa: E402
from block_store import BlockStore  # noqa: E402

A, B, M = "a" * 56, "b" * 56, "c" * 56
PREV, H2 = "1f" * 28, "2e" * 28
FORK = 3
TX = ("1700000000.00", A, B, "1.00000000", "c2ln", "", "op", "of")
CB = ("1700000100.00", M, M, "0.00000000", "abcd", "hf2", "", "")


class _Quiet:
    def __getattr__(self, name):
        return lambda *a, **k: None


def _node(**kw):
    n = types.SimpleNamespace(is_mainnet=False, is_testnet=False, is_regnet=True, fork_height=FORK, last_block=2,
                              last_block_hash=H2, last_block_timestamp=Decimal("1700000001.00"), IS_STOPPING=False,
                              logger=types.SimpleNamespace(app_log=_Quiet()), peers=_Quiet(),
                              plugin_manager=_Quiet(), ledger_path=None)
    n.__dict__.update(kw)
    return n


@pytest.fixture
def store(tmp_path):
    """Two pre-fork blocks; the second one holds TX."""
    s = BlockStore(str(tmp_path / "ledger"), map_size=1 << 26)
    for h, bh, ts, txs in ((1, PREV, "1699990000.00", []), (2, H2, "1700000001.00", [TX])):
        rows = [(str(h), *t[:5], "pk", bh, "0.01", "0", *t[6:]) for t in txs]
        s.commit_block(h, bh, rows + [(str(h), ts, M, M, "0", "cb%d" % h, "pk", bh, "0", "10", "0", "n")],
                       difficulty=16)
    yield s
    s.close()


# ------------------------------------------------------------------------------------------- proof of work
@pytest.mark.parametrize("fork_height", [None, 10])
def test_the_pattern_is_the_previous_block_hash(fork_height, monkeypatch):
    """Never the work hash: the miner varies that one at will and could pick an easy pattern."""
    seen = {}
    monkeypatch.setattr(mining_heavy3, "check_block", lambda *a, **k: seen.update(k, work=a[3]))
    node = _node(fork_height=fork_height, last_block=9, is_mainnet=True)
    block = digest_tx.Block(node)
    block.transaction_list_converted = [TX, CB]
    tx = digest_tx.Transaction()
    miner = tx.from_raw_transaction(CB, 1, 2, 10, fork_height)
    digest.BlockProcessor(node, None, "t").verify_proof_of_work(block, miner, tx, (90.0,))
    assert seen["pattern"] == H2
    assert (seen["work"] == H2) is (fork_height is None)


def test_work_is_checked_before_the_signatures(store, monkeypatch):
    calls = []
    real = digest.BlockProcessor.validate_transactions
    monkeypatch.setattr(digest.BlockProcessor, "validate_transactions",
                        lambda self, txs, bi, coinbase: calls.append(len(txs)) or (
                            real(self, txs, bi, coinbase) if coinbase else None))
    monkeypatch.setattr(digest, "update_fork_height", lambda *a: None)
    monkeypatch.setattr(digest, "sync_mempool_fork_view", lambda *a: None)
    monkeypatch.setattr(digest.fee_dynamics, "next_base_fee", lambda *a, **k: Decimal("0.01"))
    monkeypatch.setattr(digest, "difficulty", lambda *a: (90.0,) * 8)
    monkeypatch.setattr(digest, "log_difficulty_info", lambda *a: None)

    def no_work(*a, **k):
        raise ValueError("no work")
    monkeypatch.setattr(mining_heavy3, "check_block", no_work)
    node = _node()
    db = types.SimpleNamespace(store=store)
    new = ("1700000050.00",) + TX[1:]
    with pytest.raises(ValueError, match="no work"):
        digest.process_block_data(node, [[new, CB]], digest.BlockProcessor(node, db, "t"), db, "t")
    assert calls == [1]                      # the coinbase only


# ------------------------------------------------------------------------------------------- replay, fields
def test_replay_of_a_pre_fork_payment_is_refused_after_the_fork(store):
    node = _node()
    assert tx_replay.replay_horizon(node, store, FORK, CB[0]) == FORK - 1
    late = "%.2f" % (1700000001 + tx_replay.LOOKBACK_SECONDS + 1)
    assert tx_replay.replay_horizon(node, store, FORK + 50, late) is None      # too old to be accepted by now
    proc = digest.BlockProcessor(node, types.SimpleNamespace(store=store), "t")
    replay = TX[:4] + ("b3RoZXI=",) + TX[5:]
    block = types.SimpleNamespace(block_height_new=FORK, tx_count=2, transaction_list_converted=[replay, CB])
    with pytest.raises(ValueError, match="same content"):
        proc.check_duplicate_signatures([replay, CB], block)
    # a curated DUPLICATE waiver covers the content rule too
    node.validation_exceptions = {FORK: {"checks": {ve.DUPLICATE}, "reason": "rescue", "signatures": None}}
    proc.check_duplicate_signatures([replay, CB], block)


def _validate(tx, height, node):
    t = digest_tx.Transaction()
    t.from_raw_transaction(tx, 0, 2, height, node.fork_height)
    t.validate(node, node.last_block_timestamp, height, verify_signature=False)


def test_signed_zero_amount():
    zero = TX[:3] + ("-0.00000000",) + TX[4:]
    with pytest.raises(ValueError, match="Signed zero"):
        _validate(zero, 2, _node())
    mainnet = _node(is_mainnet=True, is_regnet=False, fork_height=None)
    _validate(zero, tx_replay.MAINNET_START_HEIGHT, mainnet)                   # history stays as it was accepted
    with pytest.raises(ValueError, match="Signed zero"):
        _validate(zero, tx_replay.MAINNET_START_HEIGHT + 1, mainnet)


def test_address_ending_in_a_newline():
    bad = TX[:2] + ("Bis1" + "a" * 33 + "\n",) + TX[3:]
    _validate(bad, 2, _node())
    with pytest.raises(ValueError, match="newline"):
        _validate(bad, FORK, _node())


# ------------------------------------------------------------------------------------------- bookkeeping
def test_immature_reward_is_read_once_per_sender_and_block(store, monkeypatch):
    calls = []
    monkeypatch.setattr(digest, "immature_coinbase", lambda *a: calls.append(a[0]) or Decimal(0))
    monkeypatch.setattr(store, "balance", lambda a: Decimal(100))
    proc = digest.BlockProcessor(_node(), types.SimpleNamespace(store=store), "t")
    balances, immature = {}, {}
    for _ in range(5):
        proc._validate_balance(A, "1.00000000", Decimal(5), Decimal("0.05"), balances, immature)
    assert calls == [A]


def test_failed_fork_scan_is_repeated(monkeypatch):
    """A height whose signal could not be read must not be skipped by the trailing check afterwards."""
    node = _node(_fork_caught_up=True)

    def boom(*a):
        raise OSError("read failed")
    monkeypatch.setattr(digest, "update_fork_height", boom)

    with pytest.raises(tx_replay.NotPeerFault):
        digest.process_block_data(node, [[CB]], None, None, "t")
    assert node._fork_caught_up is False


# ------------------------------------------------------------------------------------------- early mainnet
def test_early_mainnet_fees():
    """Values read off the canonical chain."""
    assert mh.fee(5, 0, "1", "", "0") == Decimal("1")                          # from the table
    assert mh.fee(109032, 9, "1863.498375", "", "0") == Decimal("1.87349838")  # amount / 1000, a rounding tie
    assert mh.fee(220822, 0, "13.928835", "", "0") == Decimal("0.02392884")
    assert mh.fee(mh.AMOUNT_FEE_END, 7, "1000", "", "0") == Decimal("0.01")    # the amount part has ended


@pytest.mark.parametrize("height,reward", [(10, "14.99999"), (795436, "14.204564"), (800000, "12.6"),
                                           (1200000, "11.8")])
def test_early_mainnet_rewards(height, reward):
    assert mh.base_reward(height) == Decimal(reward)
    node = _node(is_mainnet=True, is_regnet=False, fork_height=None, last_block=height - 1)
    proc = digest.BlockProcessor(node, None, "t")
    assert Decimal(proc.calculate_mining_reward(digest_tx.Block(node))) == Decimal(reward)


def test_the_early_rules_are_mainnet_only():
    proc = digest.BlockProcessor(_node(base_fee=None, fork_height=None), None, "t")
    assert proc.tx_fee(5, 0, "1000", "", "0") == Decimal("0.01")


def test_reversed_block_is_put_in_canonical_order(monkeypatch):
    height = min(mh.REVERSED_BLOCKS)
    canonical = bs.block_hash_at(height, None, [TX, CB], PREV)
    monkeypatch.setitem(ve.MAINNET_HASH_QUIRKS, height, ("00" * 28, canonical))
    assert mh.canonical_order(height, [CB, TX], PREV) == [TX, CB]
    assert mh.canonical_order(height, [TX, CB], PREV) == [TX, CB]
    other = [CB, TX[:3] + ("2.00000000",) + TX[4:]]
    assert mh.canonical_order(height, other, PREV) == other                    # only the known block is touched
    assert mh.canonical_order(height + 1, [CB, TX], PREV) == [CB, TX]
