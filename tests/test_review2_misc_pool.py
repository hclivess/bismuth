"""
Review-2 pool fixes (hermetic; reuses the optipoolware fixture from test_pool_share_validation):

* paydb compared the wall clock to /api/status's server_timestamp (a STRING) -> TypeError killed the payout
  thread; new_time is now the tip block's float timestamp and is defined before the worker first runs.
* miner-reported rate/workers are coerced to finite numbers and names bounded (a "nan" rate broke the
  dashboard's /api/stats; unbounded names bloated the store).
* the share-reuse guard is keyed on (work hash, nonce).
* distribute only uses up the shares in the payout's snapshot (a share recorded mid-payout stays unpaid).
* a payout whose amount does not cover the fee stays owed, not sent negative / written off.
* the share endpoint refuses oversized bodies.
"""
import http.client
import threading

import pytest

from test_pool_share_validation import MINER, TIP, _share, pool, set_job  # noqa: F401  (fixture)
import mining_heavy3 as mh


def _good_nonce(pool, start=0):
    return next("%xa" % i for i in range(start, start + 5000)
                if mh.diffme_heavy3(pool.address, "%xa" % i, TIP) >= 1)


def test_new_time_defined_and_worker_uses_tip_block_timestamp(pool, monkeypatch):
    assert isinstance(pool.new_time, float)
    def fake_get(path, timeout=10):
        if path == "/status":
            return {"last_block_hash": TIP, "server_timestamp": "1800000000.00", "blocks": 7}
        if path == "/difficulty":
            return {"difficulty": 100.5, "block_height": 7}
        if path == "/block/height/7":
            return {"transactions": [{"timestamp": "1.00"}, {"timestamp": "1700000000.50"}]}
        if path == "/fork":
            return {"fork_height": None}
        return {}
    monkeypatch.setattr(pool, "_node_get", fake_get)
    pool.new_hash = None
    assert pool.refresh() is True
    assert pool.new_time == 1700000000.5 and pool.new_hash == TIP and pool.new_diff == 100
    float('%.2f' % 1.0) - pool.new_time     # paydb's arithmetic no longer raises


def test_share_stats_sanitised(pool):
    sh = _share(_good_nonce(pool))
    sh.update(rate="nan", workers="inf", worker_base="<img src=x onerror=alert(1)>" * 50)
    assert pool.process_share(MINER, sh)["accepted"] is True
    rec = pool.get_store().all_shares()[0]
    assert rec["rate"] == "0" and rec["workers"] == "0" and len(rec["name"]) <= 64


def test_share_guard_keyed_on_work_hash(pool):
    import hashlib
    n = _good_nonce(pool)
    assert pool.process_share(MINER, _share(n))["accepted"] is True
    assert pool.process_share(MINER, _share(n))["duplicate"] is True
    # a new tip: the same nonce string is a different PoW and must be judged on its own merit (not a dup)
    set_job(pool, hashlib.sha224(b"next-tip").hexdigest())
    res = pool.process_share(MINER, _share(n, pool.new_hash))
    assert res["duplicate"] is False


def test_distribute_respects_snapshot(pool):
    st = pool.get_store()
    rec = {"address": MINER, "shares": 1, "timestamp": "1.00", "paid": "0",
           "rate": "0", "name": "w", "workers": "1", "subname": "w1"}
    st.add_share(rec)
    unpaid, seq = st.unpaid_snapshot()
    assert len(unpaid) == 1
    st.add_share(rec)                              # recorded while the payout runs
    st.distribute({MINER: 5}, [MINER], 1, seq)
    assert len(st.unpaid()) == 1


def test_payout_below_fee_deferred(pool, monkeypatch):
    def fake_get(path, timeout=10):
        if path == "/fee":
            return {"base_fee": 0.01}
        if path == "/fork":
            return {"tip": 100, "fork_height": None}
        if path.startswith("/address/"):
            return {"transactions": [{"reward": "0.005", "timestamp": "9999999999", "block_height": 50}]}
        return {}
    monkeypatch.setattr(pool, "_node_get", fake_get)
    pool.get_store().add_share({"address": MINER, "shares": 1, "timestamp": "1.00", "paid": "0",
                                "rate": "0", "name": "w", "workers": "1", "subname": "w1"})
    pool.payout(0.00000001, 0, 0)
    assert not [b for p, b in pool._posted if p == "/transaction"]
    assert pool.get_store().owed() == {MINER: 500_000} and not pool.get_store().unpaid()


def test_share_endpoint_refuses_oversized_body(pool):
    from http.server import ThreadingHTTPServer
    srv = ThreadingHTTPServer(("127.0.0.1", 0), pool._make_pool_handler())
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
        c.putrequest("POST", "/share")
        c.putheader("Content-Length", str(10 ** 9))
        c.endheaders()
        r = c.getresponse()
        assert r.status == 413
        c.close()
        c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
        c.request("POST", "/share", body=b"[1,2]", headers={"Content-Length": "5"})
        assert c.getresponse().status == 400
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.mark.parametrize("addr,ok", [("b" * 56, True), ("ab" * 28, True), ("z" * 55 + "a", False),
                                     ("AB" * 28, False), ("b" * 55, False), ("", False)])
def test_miner_address_validation(pool, addr, ok):
    assert bool(pool.s_test(addr)) is ok
