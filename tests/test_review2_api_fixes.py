"""Hermetic (node-free) regression tests for the second API / RPC / wallet review pass.

Each test pins one confirmed bug:
  * legacy api_getblockswhereoflike: LIKE matcher was a backtracking regex (ReDoS froze the node)
  * legacy api_clearmempool: wiped the mempool for ANY peer allowed on the socket (default "any")
  * legacy api_gettransaction*: an unknown id with format=True raised -> client left blocking
  * bitcoind getmempoolentry: a Decimal fee crashed the JSON encoder -> no response at all
  * eth web3_sha3: keccak was imported from `Crypto` (absent; the tree uses pycryptodomex) -> always failed
  * JSON-RPC shape: unknown eth method was -32603 (spec: -32601), malformed request / empty batch
    (spec: -32600), unbounded batch size (amplification)
  * eth polling filters: unbounded registry (memory leak / DoS)
  * hd_wallet: out-of-range / negative path indices silently aliased other paths
  * wallet_helpers.keys_save: wallet.der (private key) written world-readable
  * rpcconnections: a split length header desynced the stream; no payload cap
  * send_csv: SEND_PATH resolved against the cwd
  * bitcoind getnodeaddresses: count=0 must mean "all"
"""
import http.client
import json
import os
import socket
import stat
import sys
import threading
import time
from decimal import Decimal
from types import SimpleNamespace

import pytest

import api_common
import connections


def _post(port, body):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    conn.request("POST", "/", body=body, headers={"Content-Type": "application/json"})
    r = conn.getresponse()
    out = r.status, json.loads(r.read() or b"null")
    conn.close()
    return out


class _Store:
    def __init__(self):
        self.closed = 0

    def tip(self):
        return 100

    def close(self):
        pass

    def balance(self, address):
        return Decimal("1")


@pytest.fixture
def rpc_server(monkeypatch):
    import dbhandler
    store = _Store()
    monkeypatch.setattr(dbhandler.DbHandler, "for_node", staticmethod(lambda node: store))
    servers = []

    def start(module, node):
        srv = api_common.BoundedThreadingHTTPServer(("127.0.0.1", 0), module._make_handler(node))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        servers.append(srv)
        return srv.server_address[1]

    yield start
    for s in servers:
        s.shutdown()
        s.server_close()


def _node(**kw):
    peers = SimpleNamespace(connection_pool=[], peer_dict={}, peer_opinion_dict={})
    base = dict(fork_height=None, last_block=100, ledger=_Store(), peers=peers, app_version="x",
                base_fee=None, port=5658)
    base.update(kw)
    return SimpleNamespace(**base)


# ------------------------------------------------------------------------------- LIKE matcher (ReDoS)
def test_like_matcher_is_not_catastrophic():
    from apihandler_blocks import _like
    m = _like("%a" * 30 + "b%")
    s = "a" * 5000
    t = time.time()
    assert m(s) is False
    assert time.time() - t < 1.0


@pytest.mark.parametrize("pattern,value,expected", [
    ("abc%", "abcdef", True), ("abc%", "xabc", False), ("ABC%", "abcd", True), ("a_c%", "aXcZ", True),
    ("a_c", "abbc", False), ("%b%", "abc", True), ("%", "", True), ("", "", True), ("", "a", False),
    ("a%c", "abbbc", True), ("a%c", "abbb", False), ("a%b%c", "aXbYc", True), ("a%b%c", "acb", False),
    ("x.y%", "x.y1", True), ("x.y%", "xzy1", False), ("_%", "", False), ("%%a", "ba", True),
    ("a\nb%", "a\nbc", True), ("a_b", "a\nb", True), ("é%", "É", False), ("é%", "éa", True),
    ("[a]%", "[a]x", True), ("%ab%ab", "abab", True), ("%ab%ab", "aab", False),
])
def test_like_matcher_semantics(pattern, value, expected):
    from apihandler_blocks import _like
    assert bool(_like(pattern)(value)) is expected


# ------------------------------------------------------------------------------- legacy socket API
def _tcp_pair():
    lst = socket.socket()
    lst.bind(("127.0.0.1", 0))
    lst.listen(1)
    cli = socket.create_connection(lst.getsockname())
    srv, _ = lst.accept()
    lst.close()
    return srv, cli


def test_api_clearmempool_requires_a_whitelisted_peer():
    import apihandler
    import mempool as mp
    cleared = []
    saved = mp.MEMPOOL
    mp.MEMPOOL = SimpleNamespace(clear=lambda: cleared.append(1))
    log = SimpleNamespace(warning=lambda *a, **k: None, info=lambda *a, **k: None)
    h = apihandler.ApiHandler(log)
    srv, cli = _tcp_pair()
    try:
        outsider = SimpleNamespace(is_whitelisted=lambda ip, *a: False, inbound_peer_ip=lambda s: s.getpeername()[0])
        h.dispatch("api_clearmempool", srv, None, outsider)
        assert connections.receive(cli, timeout=5) != "ok"
        assert not cleared
        local = SimpleNamespace(is_whitelisted=lambda ip, *a: ip == "127.0.0.1", inbound_peer_ip=lambda s: s.getpeername()[0])
        h.dispatch("api_clearmempool", srv, None, local)
        assert connections.receive(cli, timeout=5) == "ok"
        assert cleared == [1]
    finally:
        mp.MEMPOOL = saved
        srv.close()
        cli.close()


@pytest.mark.parametrize("method,args", [
    ("api_gettransaction", ["nosuchid", True]),
    ("api_gettransactionbysignature", ["nosuchsig", True]),
    ("api_gettransaction_for_recipients", ["nosuchid", ["a" * 56], True]),
])
def test_api_gettransaction_unknown_id_replies_none(method, args):
    import apihandler

    class _S:
        def tip(self):
            return 10

        def signature_rows(self, sig, limit=None):
            return []

        def txid_height(self, t):
            return None

        def rows_by_sig_prefix(self, t, limit=None):
            return []

    log = SimpleNamespace(warning=lambda *a, **k: None, info=lambda *a, **k: None)
    h = apihandler.ApiHandler(log, node=SimpleNamespace(fork_height=None, ledger=_S()))
    srv, cli = _tcp_pair()
    try:
        for a in args:
            connections.send(cli, a)
        t = threading.Thread(target=lambda: h.dispatch(method, srv, SimpleNamespace(store=_S()), None))
        t.start()
        t.join(5)
        assert connections.receive(cli, timeout=5) is None
    finally:
        srv.close()
        cli.close()


# ------------------------------------------------------------------------------- bitcoind adapter
def test_btc_getmempoolentry_serialises_fee(rpc_server):
    import mempool as mp
    import rpc_bitcoin
    row = ["1700000000.00", "a" * 56, "b" * 56, "1.00000000", "SIGNATURE", "PK", "", "hello"]
    saved = mp.MEMPOOL
    mp.MEMPOOL = SimpleNamespace(wire_transactions=lambda: [row])
    try:
        port = rpc_server(rpc_bitcoin, _node())
        status, resp = _post(port, json.dumps({"method": "getmempoolentry", "params": ["SIGN"], "id": 1}))
        assert status == 200 and resp["error"] is None, resp
        assert Decimal(resp["result"]["fees"]["base"]) == Decimal("0.01005")
    finally:
        mp.MEMPOOL = saved


def test_btc_getnodeaddresses_zero_means_all(rpc_server):
    import rpc_bitcoin
    node = _node()
    node.peers.peer_dict = {"1.1.1.1": 1, "2.2.2.2": 1, "3.3.3.3": 1}
    port = rpc_server(rpc_bitcoin, node)
    _, resp = _post(port, json.dumps({"method": "getnodeaddresses", "params": [0], "id": 1}))
    assert len(resp["result"]) == 3
    _, resp = _post(port, json.dumps({"method": "getnodeaddresses", "params": [2], "id": 1}))
    assert len(resp["result"]) == 2
    _, resp = _post(port, json.dumps({"method": "getnodeaddresses", "params": [], "id": 1}))
    assert len(resp["result"]) == 1   # bitcoind default count is 1


@pytest.mark.parametrize("module", ["rpc_bitcoin", "rpc_ethereum"])
def test_rpc_batch_limits_and_invalid_request(rpc_server, module, monkeypatch):
    import importlib
    mod = importlib.import_module(module)
    port = rpc_server(mod, _node())
    m = "getblockcount" if module == "rpc_bitcoin" else "eth_blockNumber"
    # empty batch -> ONE Invalid Request error object (JSON-RPC 2.0 §6)
    _, resp = _post(port, "[]")
    assert isinstance(resp, dict) and resp["error"]["code"] == -32600
    # a non-object request / missing method -> Invalid Request
    _, resp = _post(port, json.dumps([1, {"id": 2}]))
    assert [r["error"]["code"] for r in resp] == [-32600, -32600]
    # an over-sized batch is refused as a whole
    monkeypatch.setattr(api_common, "MAX_RPC_BATCH", 5)
    _, resp = _post(port, json.dumps([{"method": m, "id": i} for i in range(6)]))
    assert isinstance(resp, dict) and resp["error"]["code"] == -32600
    _, resp = _post(port, json.dumps([{"method": m, "id": i} for i in range(5)]))
    assert len(resp) == 5 and all(r.get("error") is None for r in resp)


# ------------------------------------------------------------------------------- eth shim
def test_eth_unknown_method_is_method_not_found(rpc_server):
    import rpc_ethereum
    port = rpc_server(rpc_ethereum, _node())
    _, resp = _post(port, json.dumps({"jsonrpc": "2.0", "method": "eth_noSuchThing", "id": 1}))
    assert resp["error"]["code"] == -32601


def test_eth_web3_sha3_is_keccak256(rpc_server):
    import rpc_ethereum
    port = rpc_server(rpc_ethereum, _node())
    _, resp = _post(port, json.dumps({"jsonrpc": "2.0", "method": "web3_sha3",
                                      "params": ["0x68656c6c6f20776f726c64"], "id": 1}))
    assert resp.get("result") == "0x47173285a8d7341e5e972fc677286384f802f8ef42a5ec5f03bbfa254cb01fad", resp


def test_eth_filter_registry_is_bounded(rpc_server, monkeypatch):
    import rpc_ethereum
    monkeypatch.setattr(rpc_ethereum, "_MAX_FILTERS", 4)
    port = rpc_server(rpc_ethereum, _node())
    ids = [_post(port, json.dumps({"jsonrpc": "2.0", "method": "eth_newBlockFilter", "id": i}))[1]["result"]
           for i in range(6)]
    alive = [_post(port, json.dumps({"jsonrpc": "2.0", "method": "eth_uninstallFilter", "params": [f],
                                     "id": 9}))[1]["result"] for f in ids]
    assert alive == [False, False, True, True, True, True]   # oldest evicted, registry capped


def test_eth_filters_expire_when_not_polled(rpc_server, monkeypatch):
    import rpc_ethereum
    clock = [1000.0]
    monkeypatch.setattr(rpc_ethereum, "_now", lambda: clock[0])
    port = rpc_server(rpc_ethereum, _node())
    call = lambda m, p=(): _post(port, json.dumps({"jsonrpc": "2.0", "method": m, "params": list(p), "id": 1}))[1]
    stale = call("eth_newBlockFilter")["result"]
    polled = call("eth_newBlockFilter")["result"]
    clock[0] += rpc_ethereum._FILTER_TTL - 1
    assert call("eth_getFilterChanges", [polled]).get("error") is None
    clock[0] += 2
    call("eth_newBlockFilter")                          # any filter call prunes the expired ones
    assert call("eth_getFilterChanges", [stale])["error"]["message"] == "filter not found"
    assert call("eth_getFilterChanges", [polled]).get("error") is None


# ------------------------------------------------------------------------------- hd wallet
def test_hd_path_rejects_out_of_range_indices():
    import hd_wallet
    w = hd_wallet.HDWallet(bytes(range(16)))
    m = w.master
    for bad in ("m/-1", "m/2147483648", "m/4294967296'", "m/2147483648'", "m/+5", "m/1x", "m/'"):
        with pytest.raises(ValueError):
            m.derive_path(bad)
    with pytest.raises(ValueError):
        m.child(-1)
    with pytest.raises(ValueError):
        m.child(1 << 32)
    with pytest.raises(ValueError):
        w.receive_address(hd_wallet.HARDENED)
    # valid edges still work and stay distinct
    assert m.derive_path("m/2147483647").index == 2147483647
    assert m.derive_path("m/2147483647'").index == 0xFFFFFFFF
    assert m.derive_path("m/0'").private_hex != m.derive_path("m/0").private_hex


def test_hd_bip32_official_vector_1(monkeypatch):
    """BIP32 test vector 1 (with Bitcoin's domain tag) — the derivation math is textbook."""
    import hd_wallet
    monkeypatch.setattr(hd_wallet, "_SEED_DOMAIN", b"Bitcoin seed")
    m = hd_wallet.HDWallet(bytes.fromhex("000102030405060708090a0b0c0d0e0f")).master
    assert m.private_hex == "e8f32e723decf4051aefac8e2c93c9c5b214313817cdb01a1494b917c8436b35"
    assert m.chain.hex() == "873dff81c02f525623fd1fe5167eac3a55a049de3d314bb42ee227ffed37d508"
    n = m.derive_path("m/0H/1/2H/2/1000000000")
    assert n.private_hex == "471b76e389e528d6de6d816857e012c5455051cad6660850e58372a6c3e6e7c8"
    assert n.chain.hex() == "c783e67b921d2beb8f6b389cc646d7263b4145701dadd2161548a8b078e65e9e"


# ------------------------------------------------------------------------------- wallet file perms
@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")
def test_keys_save_writes_owner_only(tmp_path):
    import wallet_helpers
    f = tmp_path / "wallet.der"
    old = os.umask(0o022)
    try:
        wallet_helpers.keys_save("PRIV", "PUB", "ADDR", str(f))
        assert stat.S_IMODE(os.stat(f).st_mode) == 0o600
        os.chmod(f, 0o644)                                # an existing world-readable file is tightened
        wallet_helpers.keys_save("PRIV2", "PUB", "ADDR", str(f))
        assert stat.S_IMODE(os.stat(f).st_mode) == 0o600
    finally:
        os.umask(old)
    assert json.loads(f.read_text())["Private Key"] == "PRIV2"


# ------------------------------------------------------------------------------- rpcconnections
def test_rpcconnections_reads_a_split_header_and_caps_length():
    import rpcconnections
    lst = socket.socket()
    lst.bind(("127.0.0.1", 0))
    lst.listen(1)
    c = rpcconnections.Connection(lst.getsockname())
    srv, _ = lst.accept()
    try:
        payload = json.dumps({"ok": 1}).encode()
        header = str(len(payload)).encode().zfill(10)

        def feed():
            srv.sendall(header[:4])
            time.sleep(0.2)
            srv.sendall(header[4:] + payload)
        threading.Thread(target=feed).start()
        assert c._receive() == {"ok": 1}
    finally:
        srv.close()
        c.close()
    # a hostile length header is refused before reading
    c = rpcconnections.Connection(lst.getsockname())
    srv, _ = lst.accept()
    try:
        srv.sendall(b"9999999999")
        with pytest.raises(RuntimeError):
            c._receive()
    finally:
        srv.close()
        c.close()
        lst.close()


# ------------------------------------------------------------------------------- send_csv
def test_send_csv_resolves_sender_next_to_itself(tmp_path, monkeypatch):
    import send_csv
    monkeypatch.chdir(tmp_path)
    assert os.path.isfile(send_csv.SEND_PATH)
    assert os.path.isabs(send_csv.SEND_PATH)
