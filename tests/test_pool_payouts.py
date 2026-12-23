"""
Pool payouts and the pool/explorer servers (hermetic, tests/_fake_node.py).

* what is owed is stored before anything is sent; a payout tx is stored before it is sent and sent again unchanged
  until it is final, so a crash, a refusal or a lost reply neither pays twice nor loses anything;
* only final rewards are paid out, together with the shares made for the blocks up to then;
* the alternate fee does not touch the fee address's own shares;
* a store written by an older version keeps working.
"""
import json
import os
import subprocess
import sys

import pytest

from test_pool_jobs import _add_share, _chain, _paid, attach, solve
from test_pool_share_validation import MINER, POOL, ROOT, _share, pool, set_job  # noqa: F401  (fixture)
import pool_store
from kvstore import Codec, open_store

OTHER, THIRD = "a" * 56, "e" * 56
FEE = 1_004_000


def sent(node):
    return [b["transaction"] for p, b in node.posts if p == "/transaction"]


def shares(pool, address, n=1, height=None):
    for _ in range(n):
        pool.get_store().add_share({"address": address, "shares": 1, "timestamp": "1000.00", "paid": "0", "rate": "0",
                                    "name": "w", "workers": "1", "subname": "w1", "height": height})


def crash_at(pool, monkeypatch, n):
    """The process dies in the ``n``-th POST, after the node took it. Returns the undo function."""
    real, count = pool._node_post, [0]

    def post(path, body, timeout=15):
        r = real(path, body, timeout)
        count[0] += 1
        if count[0] == n:
            raise KeyboardInterrupt
        return r
    monkeypatch.setattr(pool, "_node_post", post)
    return lambda: monkeypatch.setattr(pool, "_node_post", real)


def restart(pool):
    pool.get_store().close()
    pool._store = None


@pytest.mark.parametrize("n", [1, 2, 3])
def test_a_crash_while_sending_pays_everybody_once(pool, monkeypatch, n):
    node = attach(pool, monkeypatch)
    _chain(pool, node, 3)
    for a in (MINER, OTHER, THIRD):
        shares(pool, a)
    undo = crash_at(pool, monkeypatch, n)
    with pytest.raises(KeyboardInterrupt):
        pool.payout(0.00000001, 0, 0)
    undo()
    restart(pool)
    for _ in range(3):
        pool.payout(0.00000001, 0, 0)
    by_recipient = {}
    for tx in sent(node):
        by_recipient.setdefault(tx[2], set()).add(json.dumps(tx))
    assert {k: len(v) for k, v in by_recipient.items()} == {MINER: 1, OTHER: 1, THIRD: 1}     # one tx each, resent
    assert all(json.loads(v.pop())[3] == "0.98996000" for v in by_recipient.values())


def test_nothing_is_sent_before_it_is_stored(pool, monkeypatch):
    node = attach(pool, monkeypatch)
    _chain(pool, node, 3)
    shares(pool, MINER)
    seen = []
    monkeypatch.setattr(pool, "_node_post", lambda path, body, timeout=15: seen.append(
        (body["transaction"], [r["tx"] for _, r in pool.get_store().sent()], pool.get_store().rewards_paid_to())) or {})
    pool.payout(0.00000001, 0, 0)
    [(tx, stored, watermark)] = seen
    assert stored == [tx] and watermark == 3 and not pool.get_store().unpaid()


def test_a_distribution_happens_once(pool):
    st = pool.get_store()
    st.distribute({MINER: 5}, [MINER], 7, 0)
    with pytest.raises(ValueError):
        st.distribute({MINER: 5}, [MINER], 7, 0)
    assert st.owed() == {MINER: 5} and st.rewards_paid_to() == 7
    with pytest.raises(ValueError):
        st.start_payment(MINER, 6, ["tx"])                      # more than is owed: nothing changes
    assert st.owed() == {MINER: 5} and not st.sent()


def test_a_payout_is_followed_until_it_is_final(pool, monkeypatch):
    node = attach(pool, monkeypatch)
    _chain(pool, node, 3)
    shares(pool, MINER)
    pool.payout(0.00000001, 0, 0)
    [tx] = sent(node)
    pool.settle()
    assert sent(node) == [tx, tx]
    node.confirmed[tx[4]] = node.height                         # mined: not sent again, but not forgotten either
    pool.settle()
    assert len(sent(node)) == 2 and len(pool.get_store().sent()) == 1
    del node.confirmed[tx[4]]                                   # reorged away
    pool.settle()
    assert sent(node)[2:] == [tx]
    node.confirmed[tx[4]] = node.height
    node.height += 29
    pool.settle()
    assert not pool.get_store().sent() and not pool.get_store().owed() and len(sent(node)) == 3


@pytest.mark.parametrize("height,max_age", [(40, 86400), (1_450_040, 7200)])
def test_a_new_tx_is_signed_only_when_the_old_one_can_never_confirm(pool, monkeypatch, height, max_age):
    node = attach(pool, monkeypatch, height=height)
    clock = [1_800_000_000.0]
    monkeypatch.setattr(pool.time, "time", lambda: clock[0])
    st = pool.get_store()
    st.distribute({MINER: 10 ** 8}, [], 1, 0)
    pool.settle()
    [old] = sent(node)
    clock[0] += max_age + 60
    deep = node.chain[height - 29] = [{"timestamp": "%.2f" % (float(old[0]) + max_age - 1)}]
    pool.settle()
    assert sent(node) == [old, old]                             # the clock alone proves nothing
    deep[0]["timestamp"] = "%.2f" % (float(old[0]) + max_age + 2)
    real = node.get

    def unsure(path, timeout=10):
        if path.startswith("/transaction/"):
            raise OSError("timeout")
        return real(path)
    monkeypatch.setattr(pool, "_node_get", unsure)
    pool.settle()
    assert len(sent(node)) == 2 and len(st.sent()) == 1         # no answer is not "it is not there"
    monkeypatch.setattr(pool, "_node_get", real)
    pool.settle()
    new = sent(node)[2]
    assert len(sent(node)) == 3 and new[4] != old[4] and new[2:4] == old[2:4]
    assert [r["tx"] for _, r in st.sent()] == [list(new)]


def test_one_failing_recipient_does_not_stop_the_others(pool, monkeypatch):
    node = attach(pool, monkeypatch)
    _chain(pool, node, 3)
    for a in (MINER, OTHER, THIRD):
        shares(pool, a)
    real = pool._node_post
    monkeypatch.setattr(pool, "_node_post", lambda path, body, timeout=15: (_ for _ in ()).throw(OSError("down"))
                        if body["transaction"][2] == OTHER else real(path, body))
    pool.payout(0.00000001, 0, 0)
    assert {t[2] for t in sent(node)} == {MINER, THIRD}
    monkeypatch.setattr(pool, "_node_post", real)
    node.confirmed.update({t[4]: node.height for t in sent(node)})
    node.posts.clear()
    pool.settle()
    assert [t[2] for t in sent(node)] == [OTHER]


def test_amounts_below_the_fee_add_up(pool, monkeypatch):
    node = attach(pool, monkeypatch)
    st = pool.get_store()
    st.distribute({MINER: FEE - 1}, [], 1, 0)
    pool.settle()
    assert not sent(node)
    st.distribute({MINER: 3}, [], 2, 0)
    pool.settle()
    assert [t[3] for t in sent(node)] == ["0.00000002"] and not st.owed()


@pytest.mark.parametrize("fork_height,mature", [(None, 71), (1, 1)], ids=["pre", "post"])
def test_shares_for_later_blocks_wait_with_their_rewards(pool, monkeypatch, fork_height, mature):
    node = attach(pool, monkeypatch, fork_height=fork_height)
    _chain(pool, node, 100)
    node.rows = [r for r in node.rows if r["block_height"] in (mature, mature + 1)]
    node.height = 100
    shares(pool, MINER, height=mature)
    shares(pool, OTHER, height=mature + 1)
    pool.payout(0.00000001, 0, 0)
    assert [t[2] for t in sent(node)] == [MINER] and _paid(node) == pytest.approx(1)
    assert [r["address"] for r in pool.get_store().unpaid()] == [OTHER]
    node.height = 101
    pool.payout(0.00000001, 0, 0)
    assert [t[2] for t in sent(node)] == [OTHER] and _paid(node) == pytest.approx(1)


def test_shares_record_the_height_they_were_made_for(pool, monkeypatch):
    attach(pool, monkeypatch, diff=10_000, height=10)
    pool.refresh()
    work = pool._build_work()
    assert pool.process_share(MINER, _share(solve(pool, work, 1), work["blockhash"]))["accepted"]
    assert pool.get_store().all_shares()[0]["height"] == 11


def test_the_alternate_fee_keeps_the_fee_address_shares(pool, monkeypatch):
    node = attach(pool, monkeypatch)
    _chain(pool, node, 10)
    monkeypatch.setattr(pool, "alt_add", THIRD)
    shares(pool, MINER, 9)
    shares(pool, THIRD)                                         # a miner of its own, below the minimum payout
    pool.payout(2, 0, 10)
    assert {t[2]: t[3] for t in sent(node)} == {MINER: "8.98996000", THIRD: "0.98996000"}
    assert [r["address"] for r in pool.get_store().unpaid()] == [THIRD]


def test_an_old_store_is_taken_over(pool, monkeypatch, tmp_path):
    node = attach(pool, monkeypatch)
    _chain(pool, node, 3)
    restart(pool)
    path = str(tmp_path / "old")
    old = open_store("lmdb", path, dbs=["shares", "archive", "nonces", "meta"], map_size=1 << 20)
    with old.txn(write=True) as txn:
        for i, paid in enumerate(("0", "1")):                   # the paid row was left by a crash
            txn.put(old.open_db("shares"), Codec.hkey(i + 1), json.dumps(
                {"address": MINER, "shares": 1, "timestamp": "1000.00", "paid": paid}).encode())
        txn.put(old.open_db("meta"), b"seq", Codec.hkey(2))
        txn.put(old.open_db("meta"), b"rewards", Codec.hkey(1))
    old.close()
    ro = pool_store.PoolStore(path, readonly=True)              # the dashboard may open it first
    assert ro.owed() == {} and ro.sent() == [] and len(ro.unpaid()) == 1
    ro.close()
    monkeypatch.setattr(pool_store, "DEFAULT_PATH", path)
    pool.payout(0.00000001, 0, 0)
    assert _paid(node) == pytest.approx(2) and not pool.get_store().all_shares()


def test_the_payout_thread_survives_an_error(pool, monkeypatch):
    calls = []

    def settle():
        calls.append(1)
        raise RuntimeError("disk full")

    def sleep(_s):
        if len(calls) == 2:
            raise SystemExit
    monkeypatch.setattr(pool, "settle", settle)
    monkeypatch.setattr(pool.time, "sleep", sleep)
    pool.new_time = pool.time.time()
    with pytest.raises(SystemExit):
        pool.paydb()
    assert len(calls) == 2


# --- difficulty -------------------------------------------------------------------------------------------
@pytest.mark.parametrize("late,need", [(60, 100), (400, 97), (1000, 64), (3000, 50)])
def test_job_difficulty_follows_the_emergency_drop(pool, monkeypatch, late, need):
    node = attach(pool, monkeypatch, diff=100.7)
    now = 1_800_000_000.0
    monkeypatch.setattr(pool.time, "time", lambda: now)
    node.tip_txs[-1]["timestamp"] = "%.2f" % (now - late)
    pool.refresh()
    assert pool._build_work()["netdiff"] == need == pool.mining.required_difficulty(100.7, now, now - late)


def test_a_difficulty_for_another_block_is_not_used(pool, monkeypatch):
    node = attach(pool, monkeypatch)
    real, height, mono = node.get, [9], [1000.0]
    monkeypatch.setattr(pool, "_node_get", lambda p, timeout=10: dict(real(p), block_height=height[0])
                        if p == "/difficulty" else real(p))
    monkeypatch.setattr(pool.time, "monotonic", lambda: mono[0])
    with pytest.raises(ValueError):
        pool.refresh()
    assert pool._build_work() is None
    mono[0] += 31                                               # rolled back, and no block since: better than no work
    assert pool.refresh() is True
    height[0] = 10
    assert pool.refresh(True) is True


def test_a_nonce_is_credited_once_even_after_its_job_expired(pool, monkeypatch):
    attach(pool, monkeypatch, diff=10_000)
    clock = [1_800_000_000.0]
    monkeypatch.setattr(pool.time, "time", lambda: clock[0])
    pool.refresh()
    work = pool._build_work()
    share = _share(solve(pool, work, 1), work["blockhash"])
    assert pool.process_share(MINER, share)["accepted"]
    pool.get_store().close_round()                              # a payout run clears the stored guard
    clock[0] += pool.JOB_TTL + 1
    pool.refresh()                                              # pre-fork: the same work hash again
    assert pool.process_share(MINER, share)["duplicate"]


# --- servers ----------------------------------------------------------------------------------------------
def test_the_pool_runs_from_the_repo_root(tmp_path):
    """``python3 pool/optipoolware.py`` puts pool/, not the repo root, on the path. (Run up to the missing config.)"""
    code = "import runpy, sys; sys.path[0] = %r; runpy.run_path(%r, run_name='x')" % (
        POOL, os.path.join(POOL, "optipoolware.py"))
    r = subprocess.run([sys.executable, "-c", code], cwd=tmp_path, capture_output=True, text=True, timeout=60)
    assert "ModuleNotFoundError" not in r.stderr, r.stderr


def test_servers_drop_silent_clients(pool):
    import optiexplorer
    assert pool._make_pool_handler().timeout == 30 == optiexplorer._make_handler().timeout
    for f in ("optipoolware.py", "optiexplorer.py"):
        src = open(os.path.join(POOL, f)).read()
        assert " BoundedThreadingHTTPServer((" in src and " ThreadingHTTPServer(" not in src


def test_explorer_lists_only_the_pools_own_payouts(pool, monkeypatch):
    import optiexplorer
    rows = [{"address": a, "recipient": MINER, "amount": 1, "openfield": "pool", "timestamp": "1.00", "block_height": 5}
            for a in (pool.address, OTHER)]
    monkeypatch.setattr(optiexplorer, "POOL_ADDRESS", pool.address)
    monkeypatch.setitem(optiexplorer._CACHE, "data", None)
    monkeypatch.setattr(optiexplorer, "_rest", lambda path, timeout=6: {"transactions": rows}
                        if path.startswith("/address/") else {})
    assert len(optiexplorer._network_and_ledger()["payouts"]) == 1
