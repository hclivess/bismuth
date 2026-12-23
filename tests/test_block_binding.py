"""hf2 block rules and pre-fork exploit fixes, hermetic.

* the post-fork proof of work covers the whole block (mining_hash_v2);
* block limits (block_limits) and the fee on `operation`;
* pre-fork: a padded sender address is debited, and a payment cannot be replayed with a re-encoded signature.
"""
import base64
import os
import sys
import types
from decimal import Decimal

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bismuth_serialize as bs  # noqa: E402
import block_limits  # noqa: E402
import digest  # noqa: E402
import digest_tx  # noqa: E402
import essentials  # noqa: E402
import mining_heavy3  # noqa: E402
import tx_replay  # noqa: E402
from block_store import BlockStore  # noqa: E402

A, B, M = "a" * 56, "b" * 56, "c" * 56
PREV = "1f" * 28
TX = ("1700000000.00", A, B, "1.00000000", base64.b64encode(b"sig").decode(), "", "op", "of")
CB = ("1700000001.00", M, M, "0.00000000", "abcd", "hf2", "", "")


# ------------------------------------------------------------------------------------------ mining_hash_v2
def test_mining_hash_ignores_only_the_nonce():
    base = bs.mining_hash_v2([TX, CB], PREV)
    assert len(base) == 64 and base != bs.block_hash_v2([TX, CB], PREV)
    assert bs.mining_hash_v2([TX, CB[:4] + ("other",) + CB[5:]], PREV) == base
    assert bs.block_hash_v2([TX, CB[:4] + ("other",) + CB[5:]], PREV) != bs.block_hash_v2([TX, CB], PREV)


@pytest.mark.parametrize("txs,prev", [
    ([CB], PREV),                                                             # tx dropped
    ([TX, TX, CB], PREV),                                                     # tx added
    ([TX[:3] + ("2.00000000",) + TX[4:], CB], PREV),                          # amount
    ([TX[:4] + (base64.b64encode(b"sih").decode(),) + TX[5:], CB], PREV),     # signature
    ([TX[:7] + ("og",), CB], PREV),                                           # openfield
    ([TX, ("1700000002.00",) + CB[1:]], PREV),                                # block timestamp
    ([TX, CB[:1] + (B, B) + CB[3:]], PREV),                                   # miner
    ([TX, CB[:5] + ("",) + CB[6:]], PREV),                                    # commitment
    ([TX, CB[:6] + ("x", "")], PREV),                                         # coinbase operation
    ([TX, CB[:6] + ("", "x")], PREV),                                         # coinbase openfield
    ([TX, CB], "2f" * 28),                                                    # parent
])
def test_mining_hash_covers_everything_else(txs, prev):
    assert bs.mining_hash_v2(txs, prev) != bs.mining_hash_v2([TX, CB], PREV)


def _processor(fork_height, monkeypatch):
    seen = {}

    def check_block(height, miner, nonce, work_hash, diff, *a, **k):
        seen.update(work_hash=work_hash, nonce=nonce, new_pow=k["new_pow"])
        return diff
    monkeypatch.setattr(mining_heavy3, "check_block", check_block)
    node = types.SimpleNamespace(is_mainnet=True, is_testnet=False, fork_height=fork_height, last_block=9,
                                 last_block_hash=PREV, last_block_timestamp=Decimal("1699999999.00"),
                                 logger=types.SimpleNamespace(app_log=None))
    return node, digest.BlockProcessor(node, None, "t"), seen


@pytest.mark.parametrize("fork_height", [None, 10])
def test_verifier_checks_work_over_the_right_hash(fork_height, monkeypatch):
    node, proc, seen = _processor(fork_height, monkeypatch)
    block = digest_tx.Block(node)
    block.transaction_list_converted = [TX, CB]
    tx = digest_tx.Transaction()
    miner = tx.from_raw_transaction(CB, 1, 2, 10, fork_height)
    proc.verify_proof_of_work(block, miner, tx, (90.0,))
    assert seen["work_hash"] == (PREV if fork_height is None else bs.mining_hash_v2([TX, CB], PREV))
    assert seen["new_pow"] is (fork_height is not None)


def test_long_nonce_is_never_silently_shortened():
    long_nonce = "f" * 200
    tx = digest_tx.Transaction()
    miner = tx.from_raw_transaction(CB[:4] + (long_nonce,) + CB[5:], 0, 1, 10, 10)
    assert miner.nonce_v2 == long_nonce


def test_miner_block_matches_its_work(monkeypatch):
    import mempool
    import miner
    monkeypatch.setattr(mempool, "MEMPOOL", types.SimpleNamespace(transactions=lambda: [TX]))
    node = types.SimpleNamespace(keys=types.SimpleNamespace(address=M), IS_STOPPING=False, fork_signal=True,
                                 last_block_timestamp=None)
    template = miner._build_template(node)
    block = miner._build_block(node, "nonce1", template)
    assert block[0] == TX and block[-1][4] == "nonce1" and block[-1][5] == "hf2"
    assert bs.mining_hash_v2(block, PREV) == bs.mining_hash_v2(template, PREV)


# ------------------------------------------------------------------------------------------ limits and fees
def test_block_limits():
    block_limits.check([TX] * (block_limits.MAX_BLOCK_TXS - 1) + [CB])
    with pytest.raises(ValueError, match="transactions"):
        block_limits.check([TX] * block_limits.MAX_BLOCK_TXS + [CB])
    big = TX[:7] + ("x" * 1_100_000,)
    block_limits.check([big, CB])
    with pytest.raises(ValueError, match="bytes"):
        block_limits.check([big, big, CB])
    # counted in bytes, and `operation` counts
    assert block_limits.tx_bytes(TX[:6] + ("é", "")) == block_limits.tx_bytes(TX[:6] + ("ee", ""))


def test_template_selection_always_passes_the_limits():
    big, small = TX[:7] + ("x" * 1_100_000,), TX
    chosen = block_limits.select([big, big, small])
    assert chosen == [big, small]
    coinbase = CB[:4] + ("n" * 255, "c" * 255, "o" * essentials.COINBASE_FREEFIELD_MAX,
                         "f" * essentials.COINBASE_FREEFIELD_MAX)
    room = block_limits.MAX_TX_BYTES - block_limits.tx_bytes(TX[:7] + ("",))
    block_limits.check(block_limits.select([TX[:7] + ("x" * room,)]) + [coinbase])
    assert len(block_limits.select([TX] * 9000)) == block_limits.MAX_BLOCK_TXS - 1


def test_operation_is_charged_post_fork_only():
    f = essentials.fee_calculate
    assert f("é" * 1000, "x" * 1030, 9, fork_height=10) == f("é" * 1000) == Decimal("0.02")
    assert f("é" * 1000, "x" * 1030, 10, fork_height=10) == Decimal("0.04")   # 2000 + 1000 bytes
    assert f("", "x" * 30, 10, fork_height=10) == Decimal("0.01")
    assert f("", "token:issue", 10, fork_height=10) == Decimal("10.01")


# ------------------------------------------------------------------------------------------ pre-fork exploits
def test_padded_sender_is_debited():
    node = types.SimpleNamespace(base_fee=None, fork_height=None, is_mainnet=False)
    proc = digest.BlockProcessor(node, None, "t")
    padded = (TX[0], A + "0", B, "5", "s1", "p", "", "")
    totals = proc._block_address_totals([padded, TX, CB], 10)
    assert totals[A] == (Decimal("6"), Decimal("0.02002"))
    assert A + "0" not in totals


@pytest.fixture
def store(tmp_path):
    s = BlockStore(str(tmp_path / "ledger"), map_size=1 << 26)

    def commit(h, ts, *txs):
        rows = [(str(h), t[0], t[1], t[2], t[3], t[4], t[5], "%056x" % h, "0.01", "0", t[6], t[7]) for t in txs]
        rows.append((str(h), ts, M, M, "0", "cb%d" % h, "pk", "%056x" % h, "0", "10", "0", "n"))
        s.commit_block(h, "%056x" % h, rows, difficulty=16)
    commit(1, "1699990000.00")
    commit(2, "1700000001.00", TX[:5] + ("pk",) + TX[6:])
    commit(3, "1700000061.00")
    yield s
    s.close()


def test_replay_with_another_signature_is_refused(store):
    replay = TX[:4] + (base64.b64encode(b"malleated").decode(),) + TX[5:]
    assert tx_replay.is_replay(store, replay, 3)
    assert not tx_replay.is_replay(store, replay, 1)                          # not confirmed yet at height 1
    with pytest.raises(ValueError, match="already in ledger"):
        tx_replay.check_block(store, [replay], 3)


@pytest.mark.parametrize("i,value", [(0, "1700000000.01"), (2, M), (3, "1.00000001"), (6, "o"), (7, "og")])
def test_any_real_difference_is_a_new_payment(store, i, value):
    tx = TX[:i] + (value,) + TX[i + 1:]
    tx_replay.check_block(store, [tx], 3)


def test_in_block_repeat_is_refused(store):
    new = ("1700000100.00",) + TX[1:]
    with pytest.raises(ValueError, match="already in ledger"):
        tx_replay.check_block(store, [new, new[:4] + ("x",) + new[5:]], 3)


def test_content_check_leaves_mainnet_history_alone():
    mainnet = types.SimpleNamespace(is_mainnet=True)
    assert not tx_replay.content_check_active(mainnet, tx_replay.MAINNET_START_HEIGHT)
    assert tx_replay.content_check_active(mainnet, tx_replay.MAINNET_START_HEIGHT + 1)
    assert tx_replay.content_check_active(types.SimpleNamespace(is_mainnet=False), 5)
