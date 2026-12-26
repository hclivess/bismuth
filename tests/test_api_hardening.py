"""Hermetic (node-free) coverage of the HTTP front-end hardening and the shared api_common helpers:

  * bounded-concurrency HTTP server (total cap -> 503) + handler socket timeout (slowloris)
  * SSRF guard: global-only, CGNAT and NAT64/IPv4-mapped/6to4 wrapping of internal IPv4 refused
  * rest_client gzip-bomb / oversized-body caps
  * the one shared tx-id resolver + pending-tx id, the shared write guards (mpinsert / block)
  * testmempoolaccept dry run: the REAL Mempool.merge validation, never touching the live pool
  * REST write path: mpinsert gate (403), body cap (400)
  * exact wei scaling in the eth shim, exact amount strings in the wallets, send_csv failure accounting

Run with: python3 -m pytest tests/test_api_hardening.py -v   (no regnet node is started)
"""
import gzip
import http.client
import ipaddress
import json
import os
import random
import socket
import subprocess
import sys
import threading
import time
from decimal import Decimal
from http.server import BaseHTTPRequestHandler
from types import SimpleNamespace

import pytest

import api_common
import block_store


# ----------------------------------------------------------------------------- HTTP server bounds
class _Slow(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 0.5

    def log_message(self, *a):
        pass

    def do_GET(self):
        body = b"ok"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def _serve(max_connections=2, max_per_ip=32):
    srv = api_common.BoundedThreadingHTTPServer(("127.0.0.1", 0), _Slow, max_connections=max_connections,
                                                max_per_ip=max_per_ip)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def _wait(pred, t=3.0):
    end = time.time() + t
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.02)
    return pred()


def test_server_rejects_when_saturated_and_times_out_idle_clients():
    srv = _serve(max_connections=2)
    port = srv.server_address[1]
    try:
        idle = [socket.create_connection(("127.0.0.1", port)) for _ in range(2)]   # slowloris: send nothing
        assert _wait(lambda: srv.active_connections() == 2)
        s = socket.create_connection(("127.0.0.1", port), timeout=3)
        s.sendall(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
        assert b"503" in s.recv(200).split(b"\r\n")[0]
        s.close()
        # the handler timeout (0.5 s) drops the idle clients and frees their slots
        assert _wait(lambda: srv.active_connections() == 0, 5)
        for c in idle:
            c.close()
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
        conn.request("GET", "/")
        assert conn.getresponse().read() == b"ok"
        conn.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_per_ip_cap_exempts_loopback():
    srv = api_common.BoundedThreadingHTTPServer(("127.0.0.1", 0), _Slow, max_connections=100, max_per_ip=2,
                                                bind_and_activate=False)
    try:
        assert srv._admit("203.0.113.5") and srv._admit("203.0.113.5")
        assert not srv._admit("203.0.113.5")              # third from one public IP refused
        assert srv._admit("198.51.100.7")                 # another IP still fine
        assert all(srv._admit("127.0.0.1") for _ in range(10))   # nginx on loopback is not per-IP capped
        srv._release("203.0.113.5")
        assert srv._admit("203.0.113.5")
    finally:
        srv.server_close()


def test_rest_and_rpc_handlers_carry_a_socket_timeout():
    import rest_api
    import rpc_bitcoin
    import rpc_ethereum
    node = SimpleNamespace()
    for mod in (rest_api, rpc_bitcoin, rpc_ethereum):
        assert mod._make_handler(node).timeout == api_common.HANDLER_TIMEOUT


# ----------------------------------------------------------------------------- SSRF guard
@pytest.mark.parametrize("addr,public", [
    ("8.8.8.8", True), ("2001:4860::8888", True), ("64:ff9b::808:808", True),
    ("100.64.1.1", False),            # CGNAT
    ("10.0.0.1", False), ("127.0.0.1", False), ("169.254.169.254", False), ("224.0.0.1", False),
    ("64:ff9b::7f00:1", False),       # NAT64 -> 127.0.0.1
    ("64:ff9b::a9fe:a9fe", False),    # NAT64 -> cloud metadata
    ("::ffff:10.0.0.1", False),       # IPv4-mapped private
    ("2002:0a00:0001::1", False),     # 6to4 of 10.0.0.1
    ("::1", False), ("fe80::1", False), ("fc00::1", False),
])
def test_ip_is_public(addr, public):
    assert api_common.ip_is_public(ipaddress.ip_address(addr)) is public


# ----------------------------------------------------------------------------- rest_client caps
def test_gunzip_capped_rejects_bomb_and_truncation():
    import rest_client
    ok = gzip.compress(b"x" * 1000)
    assert rest_client.gunzip_capped(ok, 1000) == b"x" * 1000
    bomb = gzip.compress(b"\0" * 5_000_000)          # ~5 KB on the wire
    with pytest.raises(rest_client.ResponseTooLarge):
        rest_client.gunzip_capped(bomb, 1_000_000)
    with pytest.raises(ValueError):
        rest_client.gunzip_capped(ok[:-10], 1000)


def test_read_body_caps_raw_size():
    import rest_client

    class R:
        headers = {}

        def __init__(self, data):
            self.data = data

        def read(self, n):
            return self.data[:n]
    assert rest_client._read_body(R(b"abc"), max_bytes=3) == b"abc"
    with pytest.raises(rest_client.ResponseTooLarge):
        rest_client._read_body(R(b"abcd"), max_bytes=3)


# ----------------------------------------------------------------------------- tx ids / resolver
def _row(h, sig, recip="r", ts="1700000000.00", addr="a", amount="1.00000000", op="", of=""):
    return [h, ts, addr, recip, amount, sig, "", "bh", "0", "0", op, of]


class _FakeStore:
    def __init__(self, blocks, txids=None):
        self.blocks = blocks          # height -> rows
        self.txids = txids or {}      # txid -> height
        self.prefix_calls = 0

    def txid_height(self, t, coinbase=False):
        return None if coinbase else self.txids.get(t)

    def get_block(self, h):
        return self.blocks.get(h)

    def rows_by_sig_prefix(self, p, limit=None):
        self.prefix_calls += 1
        out = [r for h in sorted(self.blocks) for r in self.blocks[h] if str(r[5]).startswith(p)]
        return out[:limit] if limit else out


def test_find_tx_row_content_txid_and_signature_prefix():
    post = _row(20, "SIGPOST", recip="bob")
    pre = _row(5, "SIGPRE" + "x" * 60, recip="carol")
    tid = block_store.txid_of(post, 10)
    store = _FakeStore({5: [pre], 20: [post]}, {tid: 20})
    assert api_common.find_tx_row(store, tid, 10) is post               # content txid via the index
    assert api_common.find_tx_row(store, tid, None) is None             # unknown fork height: no index
    assert api_common.find_tx_row(store, "SIGPRE", 10) is pre           # legacy signature prefix
    assert api_common.find_tx_row(store, "SIGPRE", 10, recipients={"zed"}) is None
    assert api_common.find_tx_row(store, "SIGPRE", 10, recipients={"carol"}) is pre
    store.prefix_calls = 0
    assert api_common.find_tx_row(store, "SIG", 10, min_prefix=4) is None and store.prefix_calls == 0
    assert api_common.find_tx_row(store, "", 10) is None


def test_mempool_txid_follows_next_block():
    import bismuth_serialize
    row = ["1700000000.00", "a", "b", "1.00000000", "SIG" * 30, "", "", ""]
    assert api_common.mempool_txid(SimpleNamespace(fork_height=None, last_block=5), row) == row[4][:56]
    assert api_common.mempool_txid(SimpleNamespace(fork_height=10, last_block=8), row) == row[4][:56]
    assert api_common.mempool_txid(SimpleNamespace(fork_height=10, last_block=9), row) == \
        bismuth_serialize.tx_id_v2_s(*row[:4], row[6], row[7])


# ----------------------------------------------------------------------------- write guards
def _guard_node(allowed=True, mainnet=False, pool=10, locked=False, last=100, cmax=100, white=False):
    peers = SimpleNamespace(is_allowed=lambda ip, cmd: allowed, is_whitelisted=lambda ip: white,
                            connection_pool=list(range(pool)), consensus_max=cmax + 1000,
                            consensus_reputation_weighted=cmax)
    return SimpleNamespace(peers=peers, is_mainnet=mainnet, last_block=last,
                           db_lock=SimpleNamespace(locked=lambda: locked))


def test_write_guards():
    api_common.check_tx_submit(_guard_node(), "1.2.3.4")
    with pytest.raises(api_common.SubmitRefused) as e:
        api_common.check_tx_submit(_guard_node(allowed=False), "1.2.3.4")
    assert e.value.forbidden
    api_common.check_block_submit(_guard_node(mainnet=True), "1.2.3.4")
    for kw in ({"pool": 2}, {"locked": True}, {"last": 90}):
        with pytest.raises(api_common.SubmitRefused) as e:
            api_common.check_block_submit(_guard_node(mainnet=True, **kw), "1.2.3.4")
        assert not e.value.forbidden
    api_common.check_block_submit(_guard_node(mainnet=True, pool=2, white=True), "1.2.3.4")
    with pytest.raises(api_common.SubmitRefused) as e:
        api_common.check_block_submit(_guard_node(allowed=False), "1.2.3.4")
    assert e.value.forbidden


# ----------------------------------------------------------------------------- testmempoolaccept dry run
class _LedgerStub:
    def __init__(self, balances):
        self.balances = balances

    def tip(self):
        return 100

    def signature_rows(self, sig, max_height=None, limit=None):
        return []

    def address_rows(self, address, **kw):
        return []

    def balance(self, address):
        return Decimal(self.balances.get(address, 0))


@pytest.fixture
def live_mempool():
    import mempool as mp
    saved = mp.MEMPOOL
    cfg = SimpleNamespace(mandatory_message={}, debug=False, version="mainnet")
    pool = mp.Mempool(api_common._NullLog(), config=cfg, db_lock=threading.Lock())
    mp.MEMPOOL = pool
    try:
        yield pool
    finally:
        mp.MEMPOOL = saved


def _ecdsa_tx(seed, amount, recipient=None, ts=None):
    import hd_wallet
    from polysign.signer import SignerType
    from polysign.signerfactory import SignerFactory
    s = SignerFactory.from_seed(seed, signer_type=SignerType.ECDSA)
    rcpt = recipient or SignerFactory.from_seed("dest-" + seed[:8], signer_type=SignerType.ECDSA).address()
    return s.address(), list(hd_wallet.sign_transaction(s, "%.2f" % (ts or time.time() - 5), s.address(),
                                                        rcpt, amount))


def test_probe_runs_real_validation_without_touching_live_pool(live_mempool):
    addr, good = _ecdsa_tx("a" * 64, "1.5")
    _, other = _ecdsa_tx("b" * 64, "1")
    bad_sig = list(good)
    bad_sig[3] = "2.00000000"                               # amount tampered after signing
    ledger = _LedgerStub({addr: "2.0"})
    node = SimpleNamespace(fork_height=None, last_block=100, ledger=ledger)
    verdicts = api_common.probe_transactions(node, [good, bad_sig, other], "1.2.3.4", ledger)
    assert verdicts[0] == (True, "")
    assert verdicts[1][0] is False and "Signature" in verdicts[1][1]
    assert verdicts[2][0] is False and "more than owned" in verdicts[2][1]      # unfunded sender
    assert not live_mempool.pool.rows                             # nothing inserted into the LIVE pool
    # package semantics: a second spend sees the first one's pending debit
    _, second = _ecdsa_tx("a" * 64, "1.5", ts=time.time() - 4)
    v = api_common.probe_transactions(node, [good, second], "1.2.3.4", ledger)
    assert v[0][0] is True and v[1][0] is False


# ----------------------------------------------------------------------------- REST write path
def _rest_server(node):
    import rest_api
    srv = api_common.BoundedThreadingHTTPServer(("127.0.0.1", 0), rest_api._make_handler(node))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def _post(port, path, body, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn.request("POST", path, body=body, headers=headers or {"Content-Type": "application/json"})
    r = conn.getresponse()
    out = r.status, json.loads(r.read() or b"null")
    conn.close()
    return out


def test_rest_tx_submit_enforces_mpinsert_gate_and_body_cap():
    node = SimpleNamespace(rest_api_write=True, peers=SimpleNamespace(is_allowed=lambda ip, cmd: False))
    srv = _rest_server(node)
    port = srv.server_address[1]
    try:
        tx = ["1", "a", "b", "1", "s", "p", "", ""]
        status, body = _post(port, "/api/transaction", json.dumps({"transaction": tx}))
        assert status == 403 and "not allowed" in body["detail"]
        node.peers = SimpleNamespace(is_allowed=lambda ip, cmd: True)
        status, body = _post(port, "/api/transaction", b"{}",
                             headers={"Content-Length": str(api_common.MAX_TX_BODY + 1)})
        assert status == 400 and "oversized" in body["detail"]
    finally:
        srv.shutdown()
        srv.server_close()


# ----------------------------------------------------------------------------- exact amounts
def test_eth_wei_scaling_is_exact():
    import amounts
    import rpc_ethereum
    assert rpc_ethereum._wei("90071992.54740993") == 9007199254740993 * 10 ** 10    # > 2**53 units
    assert rpc_ethereum._wei(Decimal("0.00000001")) == 10 ** 10
    saved = amounts.LEDGER_INTEGER
    try:
        amounts.LEDGER_INTEGER = True
        assert rpc_ethereum._ledger_wei(9007199254740993) == 9007199254740993 * 10 ** 10
        amounts.LEDGER_INTEGER = False
        assert rpc_ethereum._ledger_wei("1.50000000") == 15 * 10 ** 17
    finally:
        amounts.LEDGER_INTEGER = saved


def test_wallet_amount_string_matches_legacy_float_format():
    from wallet_helpers import amount_str
    rnd = random.Random(7)
    for _ in range(5000):
        v = round(rnd.uniform(0, 1_000_000), rnd.randint(0, 8))
        assert amount_str(v) == "%.8f" % v
        assert amount_str(str(v)) == "%.8f" % v
    assert amount_str("1.123456785") == "1.12345678"      # ROUND_HALF_EVEN on the exact decimal
    assert amount_str("0") == "0.00000000"


# ----------------------------------------------------------------------------- send_csv accounting
def test_send_csv_counts_only_successful_sends(tmp_path):
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    fake = tmp_path / "fake_send.py"
    # succeeds for the first recipient, fails for the second
    fake.write_text("import sys\nsys.exit(0 if sys.argv[2].startswith('aa') else 1)\n")
    csv = tmp_path / "rewards.csv"
    csv.write_text("aa" + "0" * 54 + ",1.5,1\nbb" + "0" * 54 + ",2,1\n")
    code = ("import sys; sys.path.insert(0, %r); import send_csv; send_csv.SEND_PATH = %r; "
            "sys.exit(send_csv.main(['-y', '-w', 'w.der', '-f', %r]))" % (root, str(fake), str(csv)))
    p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=str(tmp_path),
                       timeout=60)
    assert p.returncode == 1
    assert "1 transactions sent, 1.5 $BIS total" in p.stdout
    assert "1 FAILED" in p.stdout


def test_rpc_testmempoolaccept_end_to_end(live_mempool, monkeypatch):
    import dbhandler
    import rpc_bitcoin
    addr, good = _ecdsa_tx("c" * 64, "1")
    bad = list(good)
    bad[3] = "1.10000000"
    ledger = _LedgerStub({addr: "5"})
    ledger.close = lambda: None
    monkeypatch.setattr(dbhandler.DbHandler, "for_node", staticmethod(lambda node: ledger))
    node = SimpleNamespace(fork_height=None, last_block=100, ledger=ledger)
    srv = api_common.BoundedThreadingHTTPServer(("127.0.0.1", 0), rpc_bitcoin._make_handler(node))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        body = json.dumps({"method": "testmempoolaccept", "params": [[good, bad, ["short"]]], "id": 1})
        status, resp = _post(srv.server_address[1], "/", body)
        assert status == 200 and resp["error"] is None, resp
        res = resp["result"]
        assert res[0]["allowed"] is True and res[0]["txid"] == good[4][:56]
        assert res[1]["allowed"] is False and "Signature" in res[1]["reject-reason"]
        assert res[2]["allowed"] is False and res[2]["txid"] is None
        assert not live_mempool.pool.rows
    finally:
        srv.shutdown()
        srv.server_close()
