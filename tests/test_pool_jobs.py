"""
Pool template jobs and payout paging (hermetic: the node is tests/_fake_node.py, which judges submitted blocks
with the real work-hash and Heavy3 functions; regnet anneal, no 1 GB file).

* the pool builds the block itself: its own timestamp (newer than the parent), txs that fit, the work hash
  committing to all of it; the winning nonce goes into exactly that template;
* jobs: bounded, refreshed, older ones on the same tip stay good, an older tip's are stale, one credit per nonce;
* an unknown fork state is never taken for pre-fork;
* payouts find every reward, once, however many rows the address has.
"""
import hashlib
import io
import urllib.error

import pytest

from _fake_node import FakeNode, mempool_row
from test_pool_share_validation import MINER, _share, pool  # noqa: F401  (fixture)
import bismuth_serialize
import block_limits
import blocktemplate
import mining_heavy3 as mh

NEXT = hashlib.sha224(b"next").hexdigest()


def attach(pool, monkeypatch, **kw):
    node = FakeNode(**kw)
    monkeypatch.setattr(pool, "_node_get", node.get)
    monkeypatch.setattr(pool, "_node_post", node.post)
    pool._jobs.clear()
    pool.new_hash, pool._fork_state = None, None
    return node


def solve(pool, work, need=None, skip=()):
    need = work["netdiff"] if need is None else need
    return next(n for n in ("%xa" % i for i in range(20000)) if n not in skip and
                mh.diffme_heavy3(pool.address, n, work["blockhash"], new_pow=work["new_pow"],
                                 pattern=work["prev_hash"]) >= need)


# --- blocks -----------------------------------------------------------------------------------------------
@pytest.mark.parametrize("fork_height", [None, 1, 11], ids=["pre", "post", "first-post-fork-block"])
def test_found_block_is_accepted_by_consensus(pool, monkeypatch, fork_height):
    node = attach(pool, monkeypatch, fork_height=fork_height, diff=8, tip_hash="ab" * (28 if fork_height != 1 else 32))
    node.mempool = [mempool_row(1), mempool_row(2, amount="0.12345678", openfield="x" * 100)]
    assert pool.refresh() is True
    work = pool._build_work()
    assert work["new_pow"] is (fork_height is not None) and work["height"] == 11
    assert len(work["blockhash"]) == (64 if fork_height else 56)
    # nothing but the nonce comes from the miner: its timestamp is ignored
    res = pool.process_share(MINER, dict(_share(solve(pool, work), work["blockhash"]), block_timestamp="1.00"))
    assert res["accepted"] and res["block_found"] and res["block_accepted"]
    block = node.accepted[0]
    assert [t[4] for t in block[:-1]] == ["sig1", "sig2"] and block[1][3] == "0.12345678"
    assert float(block[-1][0]) > 1700000000 and pool._wake.is_set()


def test_post_fork_block_is_exactly_the_job_handed_out(pool, monkeypatch):
    node = attach(pool, monkeypatch, fork_height=1, diff=8)
    node.mempool = [mempool_row(1)]
    pool.refresh()
    work = pool._build_work()
    node.mempool = [mempool_row(2)]                     # changes after the job was made do not leak into it
    nonce = solve(pool, work)
    assert pool.process_share(MINER, _share(nonce, work["blockhash"]))["block_accepted"]
    assert bismuth_serialize.mining_hash_v2(node.accepted[0], "ab" * 28) == work["blockhash"]
    assert node.accepted[0][-1][4] == nonce


def test_timestamp_is_newer_than_a_parent_from_the_future():
    assert blocktemplate.next_timestamp("1700000000.00", now=1600000000) == "1700000000.01"
    assert blocktemplate.next_timestamp("1700000000.99", now=1700000000.991) == "1700000001.00"
    assert blocktemplate.next_timestamp("1700000000.00", now=1700000005.129) == "1700000005.13"


def test_template_fits_the_block_limits(pool, monkeypatch):
    node = attach(pool, monkeypatch, fork_height=1)
    node.mempool = [mempool_row(i, openfield="x" * 600_000) for i in range(5)] + [mempool_row(9)]
    pool.refresh()
    block = pool._current_job().template.finish("f" * 128)
    block_limits.check(block)
    assert [t[4] for t in block[:-1]] == ["sig0", "sig1", "sig2", "sig9"]


def test_txs_already_in_the_tip_are_left_out(pool, monkeypatch):
    node = attach(pool, monkeypatch, fork_height=1)
    node.mempool = [mempool_row(1), mempool_row(2)]
    node.tip_txs.insert(0, {"timestamp": "1.00", "signature": "sig1"})
    pool.refresh()
    assert [t[4] for t in pool._current_job().template.txs] == ["sig2"]


def test_refused_template_is_dropped_and_rebuilt_without_txs(pool, monkeypatch):
    node = attach(pool, monkeypatch, fork_height=1, diff=1)
    node.mempool = [mempool_row(1, openfield="poison")]
    pool.refresh()
    work = pool._build_work()
    res = pool.process_share(MINER, _share(solve(pool, work), work["blockhash"]))
    assert res["accepted"] and res["block_accepted"] is False       # the miner's share still counts
    assert pool._build_work() is None and pool._wake.is_set()
    pool.refresh(True)
    work = pool._build_work()
    assert pool.process_share(MINER, _share(solve(pool, work), work["blockhash"]))["block_accepted"]


# --- job life cycle ---------------------------------------------------------------------------------------
def test_jobs_refresh_and_go_stale(pool, monkeypatch):
    node = attach(pool, monkeypatch, fork_height=1, diff=10_000)
    pool.mdiff = 1
    clock = [1800000000.0]
    monkeypatch.setattr(pool.time, "time", lambda: clock[0])
    assert pool.refresh() is True
    first = pool._build_work()
    clock[0] += 1
    assert pool.refresh() is False                                  # nothing due yet
    clock[0] += pool.w_time
    assert pool.refresh() is True                                   # worker_time elapsed
    second = pool._build_work()
    assert second["blockhash"] != first["blockhash"] and second["prev_hash"] == first["prev_hash"]
    # the older job on the same tip is still good
    n = solve(pool, first, 1)
    assert pool.process_share(MINER, _share(n, first["blockhash"]))["accepted"]
    node.new_tip(NEXT)
    assert pool.refresh() is True                                   # at once when the tip moves
    third = pool._build_work()
    assert third["prev_hash"] == NEXT
    for old in (first, second):
        r = pool.process_share(MINER, _share(solve(pool, old, 1), old["blockhash"]))
        assert r["accepted"] is False and "blockhash" in r["reason"]
    clock[0] += pool.JOB_TTL + 1                                    # the node went away: the job expires
    assert pool._build_work() is None
    assert not pool.process_share(MINER, _share(solve(pool, third, 1), third["blockhash"]))["accepted"]


def test_job_map_is_bounded(pool, monkeypatch):
    attach(pool, monkeypatch, fork_height=1)
    clock = [1800000000.0]
    monkeypatch.setattr(pool.time, "time", lambda: clock[0])
    for _ in range(pool.MAX_JOBS + 20):
        clock[0] += 0.01
        pool.refresh(True)
    assert len(pool._jobs) == pool.MAX_JOBS


@pytest.mark.parametrize("fork_height", [None, 1])
def test_one_credit_per_job_and_nonce_even_after_a_payout_run(pool, monkeypatch, fork_height):
    attach(pool, monkeypatch, fork_height=fork_height, diff=10_000)
    pool.refresh()
    work = pool._build_work()
    n = solve(pool, work, 1)
    assert pool.process_share(MINER, _share(n, work["blockhash"]))["accepted"]
    pool.get_store().close_round()                                  # clears the stored nonce guard
    pool.refresh(True)                                              # pre-fork this re-makes the same job
    dup = pool.process_share(MINER, _share(n, work["blockhash"]))
    assert dup["duplicate"] and not dup["accepted"]


def test_replayed_winning_share_does_not_resubmit_the_block(pool, monkeypatch):
    node = attach(pool, monkeypatch, fork_height=1)
    pool.refresh()
    work = pool._build_work()
    sh = _share(solve(pool, work), work["blockhash"])
    pool.process_share(MINER, sh)
    assert pool.process_share(MINER, sh)["accepted"] is False
    assert len([p for p, _ in node.posts if p == "/block"]) == 1


# --- fork state -------------------------------------------------------------------------------------------
def test_unknown_fork_state_gives_no_work_and_never_falls_back(pool, monkeypatch):
    node = attach(pool, monkeypatch, fork_height=1)
    node.computing = True
    assert pool.refresh() is False and pool._build_work() is None   # never known: no work at all
    node.computing = False
    pool.refresh(True)
    assert pool._build_work()["new_pow"] is True
    node.computing = True
    pool.refresh(True)
    assert pool._build_work()["new_pow"] is True                    # known before: kept
    real = node.get
    monkeypatch.setattr(pool, "_node_get", lambda p, timeout=10: _raise() if p == "/fork" else real(p))
    pool.refresh(True)
    assert pool._build_work()["new_pow"] is True


def _raise():
    raise OSError("down")


@pytest.mark.parametrize("n,ok", [("0a", True), ("ABCa", True), ("1234", False), ("١a", False), ("a b", False),
                                  ("a\n", False), ("a" * 128, True), ("a" * 129, False), ("", False)])
def test_nonce_format(pool, n, ok):
    assert pool.n_test(n) is ok


# --- payout: reward paging --------------------------------------------------------------------------------
def _chain(pool, node, blocks, other_rows=0):
    """``blocks`` pool blocks (1 BIS each) at heights 1..blocks, all of them final, plus ``other_rows`` ordinary txs per block."""
    node.rows, node.chain, node.height = [], {}, blocks + 30
    for h in range(1, blocks + 1):
        ts = "%.2f" % (1000 + h)
        txs = [{"block_height": h, "timestamp": "5.00", "address": pool.address, "reward": 0, "signature": "p%d.%d" % (h, i)}
               for i in range(other_rows)]
        txs.append({"block_height": h, "timestamp": ts, "address": pool.address, "reward": 1.0, "signature": "c%d" % h})
        node.chain[h] = txs
        node.rows = txs + node.rows


def _add_share(pool, ts="1000.00", address=MINER):
    pool.get_store().add_share({"address": address, "shares": 1, "timestamp": ts, "paid": "0", "rate": "0",
                                "name": "w", "workers": "1", "subname": "w1"})


def _paid(node):
    """What the pool sent since the last call; all of it is in a block now."""
    txs = [b["transaction"] for p, b in node.posts if p == "/transaction"]
    node.posts.clear()
    node.confirmed.update({t[4]: node.height for t in txs})
    return round(sum(float(t[3]) + 0.01004 for t in txs), 6)


@pytest.mark.parametrize("paging", [True, False], ids=["offset-paging", "block-walk"])
@pytest.mark.parametrize("blocks,other", [(3, 0), (499, 0), (500, 0), (1234, 0), (400, 3)])
def test_every_reward_is_paid_once(pool, monkeypatch, paging, blocks, other):
    node = attach(pool, monkeypatch, paging=paging)
    _chain(pool, node, blocks, other)
    _add_share(pool)
    pool.payout(0.00000001, 0, 0)
    assert _paid(node) == pytest.approx(blocks, abs=1e-6)
    assert pool.get_store().rewards_paid_to() == blocks
    # three more blocks: only those are paid next time, whatever the shares' timestamps say
    _chain(pool, node, blocks + 3, other)
    _add_share(pool)
    pool.payout(0.00000001, 0, 0)
    assert _paid(node) == pytest.approx(3, abs=1e-6)


@pytest.mark.parametrize("paging", [True, False])
def test_first_payout_stops_at_the_oldest_share(pool, monkeypatch, paging):
    node = attach(pool, monkeypatch, paging=paging)
    _chain(pool, node, 900)
    pool.JOB_TTL = 0
    _add_share(pool, "1201.00")                                     # blocks 201..900
    pool.payout(0.00000001, 0, 0)
    assert _paid(node) == pytest.approx(700, abs=1e-6)


def test_failed_page_pays_nothing(pool, monkeypatch):
    node = attach(pool, monkeypatch)
    _chain(pool, node, 900)
    del node.chain[300]                                             # an incomplete answer is a failure too
    _add_share(pool)
    pool.payout(0.00000001, 0, 0)
    assert _paid(node) == 0 and len(pool.get_store().unpaid()) == 1 and pool.get_store().rewards_paid_to() is None


def test_refused_payout_is_sent_again_unchanged(pool, monkeypatch):
    node = attach(pool, monkeypatch)
    _chain(pool, node, 3)
    _add_share(pool)
    first = []
    monkeypatch.setattr(pool, "_node_post", lambda path, body, **k: first.append(body["transaction"]) or
                        {"result": ["Mempool: Sending more than owned"]})
    pool.payout(0.00000001, 0, 0)
    err = urllib.error.HTTPError("u", 403, "forbidden", None, io.BytesIO(b""))
    monkeypatch.setattr(pool, "_node_post", lambda *a, **k: (_ for _ in ()).throw(err))
    pool.payout(0.00000001, 0, 0)
    monkeypatch.setattr(pool, "_node_post", node.post)
    pool.payout(0.00000001, 0, 0)
    assert [b["transaction"] for _, b in node.posts] == first
    assert _paid(node) == pytest.approx(3, abs=1e-6) and not pool.get_store().unpaid()


def test_immature_rewards_wait_for_a_later_payout(pool, monkeypatch):
    node = attach(pool, monkeypatch)
    _chain(pool, node, 250)
    node.fork_height, node.height, node.chain = 200, 250, {}
    _add_share(pool)
    pool.payout(0.00000001, 0, 0)
    mature = 251 - 100
    assert _paid(node) == pytest.approx(mature, abs=1e-6)
    assert pool.get_store().rewards_paid_to() == mature
    _chain(pool, node, 300)
    node.height = 300
    _add_share(pool)
    pool.payout(0.00000001, 0, 0)
    assert _paid(node) == pytest.approx(50, abs=1e-6)               # the next 50 have matured, nothing is lost


def test_alt_fee_alone_does_not_use_up_the_rewards(pool, monkeypatch):
    node = attach(pool, monkeypatch)
    _chain(pool, node, 3)
    _add_share(pool)
    pool.payout(1000, 1, 1)                                         # below the minimum
    assert _paid(node) == 0 and pool.get_store().rewards_paid_to() is None


def test_restamped_and_new_shares_mix(pool, monkeypatch):
    node = attach(pool, monkeypatch)
    _chain(pool, node, 3)
    _add_share(pool, 1000.0)                                        # a number, as older versions stored it
    _add_share(pool, "1002.00", "a" * 56)
    pool.payout(0.00000001, 0, 0)
    assert _paid(node) == pytest.approx(3, abs=1e-6)
