"""
Hermetic regressions for the API / wallet review round:

* simplecrypt format 3 (scrypt) for new blobs, formats 0-2 still decrypt; HD passphrase derivation version 2,
  version 1 unchanged. The golden vectors were produced by the code BEFORE the change: they are existing
  wallets, so a failure here means somebody's funds became unreachable.
* api_getconfig answers with an explicit list of public keys.
* no submission transport bypasses the mempool size cap.
* /api/status server_timestamp is a number; /api/fee describes the size charge of both fork eras.
* /api/proxy target vetting, redirect / content-type / deadline handling, IPv6 embeddings.
"""
import base64
import ipaddress
import json
import socket
import threading
import time
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

import pytest

import api_common
import essentials
import hd_wallet
import rest_api
import simplecrypt

# ------------------------------------------------------------------------------------- simplecrypt
PASSWORD, PLAINTEXT = "pässword", b"golden-secret"
OLD_BLOBS = {
    0: "c2MAAKXpVDg7VZOxCkYujSuPOWZlob7I3u9R1iAXhUu/X82gh/NJHY2Fe/Sa1zOTLY9nAsvc2M1vXgRJla0Bl9k=",
    1: "c2MAAfp0bUNSp7XLm/hxXHTOQesh9RzZ+R5FfFeUVEsMcik6ltrVVvTxbROQnxCFovVbnBJzKau4UhnGuYjb+ePIYIiVsJzMNQnatdyLzVgO",
    2: "c2MAAqSV78JYydSYXS/hTf9Ym8wcjQyxUazr3/wjTUoCV+NFfGdEgx8uleE3RgL/9WZdrniCD9Ae3v/cBHoA/s4bKXtc2AR2I9NY9RmKA7wT",
}


@pytest.mark.parametrize("version", sorted(OLD_BLOBS))
def test_old_wallet_blobs_still_decrypt(version):
    blob = base64.b64decode(OLD_BLOBS[version])
    assert blob[:4] == b"sc\x00" + bytes([version])
    assert simplecrypt.decrypt(PASSWORD, blob) == PLAINTEXT
    with pytest.raises(simplecrypt.DecryptionException):
        simplecrypt.decrypt("wrong", blob)


def test_new_blobs_use_scrypt_and_are_authenticated():
    blob = simplecrypt.encrypt(PASSWORD, PLAINTEXT)
    assert blob[:4] == b"sc\x00\x03"
    assert simplecrypt.SCRYPT["n"] >= 2 ** 17
    assert simplecrypt.decrypt(PASSWORD, blob) == PLAINTEXT
    for bad in (blob[:-1] + bytes([blob[-1] ^ 1]),          # MAC
                b"sc\x00\x02" + blob[4:]):                  # version tag moved to the weaker KDF
        with pytest.raises(simplecrypt.DecryptionException):
            simplecrypt.decrypt(PASSWORD, bad)
    with pytest.raises(simplecrypt.DecryptionException):
        simplecrypt.decrypt(PASSWORD, b"sc\x00\x04" + blob[4:])      # a future format is refused, not guessed


# ------------------------------------------------------------------------------------- HD wallet
WORDS = "correct horse battery staple"
GOLDEN_HD = [
    (lambda: hd_wallet.HDWallet.from_passphrase(WORDS),
     "2084d1d256c08f17f119c95171571db51ab6095227dae24b66a7e5becf950d43",
     "082be028b176093f5f4dcbf3b817afe25ef3e6e929ece20b574dadd74a52cc17",
     "Bis1cKzUWbb1fVN2Pfp33sg2E8MjjTAJFLP9j", "Bis1JkVbTL5PGYeNQokEi9abwX5XSQGVJVn9j",
     "Bis1SH7BfFBVHMFTteB8EN7L6GVetk2HQsvek"),
    (lambda: hd_wallet.HDWallet.from_passphrase(WORDS, "me", 5000),
     "34877aa9e2892709f945fc16d1669fe74d357465bee4e10e520cf17aa4d15966",
     "3c1c746926891b108d91f5b7a9c072d75d32f5eae1f91ed775b568ff60b68949",
     "Bis1YUHzppnoJUHDL1cLmfXbWFeqoJ32KV9nM", "Bis1b8ghedE3u5J51sPPwd9TQ5NVNuaMdFzF1",
     "Bis1Nz1QxJDUE8YXmGBjwusa7AvsH2ksgEinK"),
    (lambda: hd_wallet.HDWallet(bytes(range(32))),
     "3e68c52e0c37bcf1d5467900902259095acd4e082935e2f8fb9a12070edd532a",
     "ec1ede9bf3a2cf26c52b54fe287fa86e4a4bc3dbf33e0a0ce06bbf7ec482c1a5",
     "Bis1cp3WLKhmWZvwMKkLr2wPUbGw8JS2UEQRy", "Bis1TiQCTNwZEja4y2ZRHuLbBZZgsR93EjMax",
     "Bis1ZKHv7iqsNWLUoT2wCRsnQh78bj57eCK8z"),
    (lambda: hd_wallet.HDWallet.from_mnemonic("abandon " * 11 + "about"),
     "285d2bdf146e14c3624f3db8ffae6d1faa6626a4de933b4c24b2048498fc9d93",
     "283d0d701a1a15d20c67a4f382659ee95c2037f0fe83c2d840510a66a9dba8be",
     "Bis1KjSeaxn4Z9ypB4T1jFvJmGS8sHvDwq8Lq", "Bis1Ue6E9SPDiwcSUcLZmj7r5en69TmPAxF6r",
     "Bis1KGrmiZ7TZbZnZshw2EGvKfguwCfvdDFXz"),
]


@pytest.mark.parametrize("make,key,chain,recv0,recv1,change1", GOLDEN_HD,
                         ids=["passphrase", "passphrase-salt-iter", "raw-seed", "bip39"])
def test_existing_seeds_derive_the_same_addresses(make, key, chain, recv0, recv1, change1):
    w = make()
    assert (w.master.private_hex, w.master.chain.hex()) == (key, chain)
    assert (w.receive_address(0), w.receive_address(1)) == (recv0, recv1)
    assert w.node_at(0, change=1).address() == change1


def test_passphrase_kdf_versions():
    cls = hd_wallet.HDWallet
    explicit = cls.from_passphrase(WORDS, version=1)
    assert explicit.receive_address(0) == GOLDEN_HD[0][3]
    version, new = cls.new_from_passphrase("café " + WORDS)
    assert version == hd_wallet.KDF_LATEST == 2
    # frozen from the first release of version 2: changing this strands wallets made with it
    assert new.receive_address(0) == V2_RECEIVE_0
    # restorable from passphrase + version, also when the accent arrives in decomposed form
    assert cls.from_passphrase("café " + WORDS, version=2).receive_address(0) == V2_RECEIVE_0
    for kw in ({"version": 2, "iterations": 5000}, {"version": 3}, {"version": 0}, {"version": None}):
        with pytest.raises(ValueError):
            cls.from_passphrase(WORDS, **kw)
    with pytest.raises(ValueError):
        cls.from_passphrase("", version=2)


V2_RECEIVE_0 = "Bis1WsfufE4HNwt7y9cV6SF43xu1GXthorFGS"


# ------------------------------------------------------------------------------------- api_getconfig
def test_getconfig_answers_public_keys_only(monkeypatch):
    import apihandler
    import options
    sent = []
    monkeypatch.setattr(apihandler.connections, "send", lambda sock, data: sent.append(data))
    # every option set to a recognisable secret, plus an attribute nobody has listed
    config = SimpleNamespace(**{key: "secret-" + key for key in options.Get.vars}, future_api_key="secret")
    apihandler.ApiHandler(None, config).api_getconfig(None, None, None)
    assert set(sent[0]) == set(apihandler.PUBLIC_CONFIG_KEYS) <= set(options.Get.vars)
    private = {"allowed", "whitelist", "banlist", "mempool_allowed", "light_ip", "node_ip", "ledger_path",
               "heavy3_path", "validation_exceptions_file", "api_sync_source", "bootstrap_p2p_peers"}
    assert not private & set(sent[0]) and not [k for k in sent[0] if k.startswith("tor")]


# ------------------------------------------------------------------------------------- submission routes
class _Pool:
    def __init__(self):
        self.calls = []

    def merge(self, data, peer_ip, ledger=None, size_bypass=False, wait=False, revert=False):
        self.calls.append((size_bypass, wait))
        return ["Success"]


def _handler(module, node):
    handler = module._make_handler(node)
    h = handler.__new__(handler)
    h.client_address = ("198.51.100.7", 1234)
    return h


TX = ["1700000000.00", "a" * 56, "b" * 56, "1.00000000", "sig", "pub", "", ""]


def test_no_submission_route_bypasses_the_mempool_cap(monkeypatch):
    import mempool
    import rpc_bitcoin
    import rpc_ethereum
    pool = _Pool()
    monkeypatch.setattr(mempool, "MEMPOOL", pool)
    node = SimpleNamespace(rest_api_write=True, fork_height=None, last_block=10,
                           peers=SimpleNamespace(is_allowed=lambda ip, cmd: True))
    _handler(rest_api, node)._submit_transaction(None, {"transaction": TX})
    _handler(rpc_bitcoin, node).rpc_sendrawtransaction(None, [TX])
    _handler(rpc_ethereum, node).m_eth_sendRawTransaction(None, [TX])
    assert pool.calls == [(False, True)] * 3


def test_testmempoolaccept_reports_a_full_pool(monkeypatch):
    import mempool
    live = mempool.Mempool(api_common._NullLog(), db_lock=threading.Lock(),
                           config=SimpleNamespace(mandatory_message={}, debug=False, version="mainnet"))
    monkeypatch.setattr(mempool, "MEMPOOL", live)
    monkeypatch.setattr(mempool.Mempool, "size", lambda self: 0.7)      # MB: past the last fee tier
    node = SimpleNamespace(fork_height=None, last_block=100)
    ledger = SimpleNamespace(tip=lambda: 100)
    tx = ["%.2f" % time.time()] + TX[1:]
    [(allowed, reason)] = api_common.probe_transactions(node, [tx], "1.2.3.4", ledger)
    assert allowed is False and "full" in reason


# ------------------------------------------------------------------------------------- status and fee
def test_status_server_timestamp_is_a_number():
    node = SimpleNamespace(difficulty=None, version="v", app_version="a", is_testnet=False, is_regnet=True,
                           reveal_address=False, hdd_block=1, last_block_hash="h", startup_time=time.time(),
                           peers=SimpleNamespace(connection_pool=[], consensus=1))
    ts = json.loads(json.dumps(_handler(rest_api, node)._status()))["server_timestamp"]
    assert isinstance(ts, float) and abs(ts - time.time()) < 5


def _fee_from_endpoint(info, openfield, operation):
    """What a client without essentials.py computes from /api/fee alone."""
    if info["size_unit"] == "bytes":
        size = len(openfield.encode()) + max(0, len(operation.encode()) - info["free_operation_bytes"])
    else:
        size = len(openfield)
    return Decimal(info["base_fee"]) + Decimal(size) / info["size_divisor"]


@pytest.mark.parametrize("last_block,unit", [(98, "chars"), (99, "bytes"), (500, "bytes")])
def test_fee_endpoint_describes_the_next_block(last_block, unit):
    node = SimpleNamespace(base_fee=Decimal("0.02"), fork_height=100, last_block=last_block)
    info = json.loads(json.dumps(_handler(rest_api, node)._fee()))
    assert info["size_unit"] == unit and info["next_height"] == last_block + 1 and info["fork_height"] == 100
    openfield, operation = "ž" * 40, "ö" * 35
    assert _fee_from_endpoint(info, openfield, operation) == essentials.fee_calculate(
        openfield, operation, block=last_block + 1, base_fee=node.base_fee, fork_height=100)


@pytest.mark.parametrize("last_block", [98, 99])
def test_getmempoolentry_fee_follows_the_fork(monkeypatch, last_block):
    import mempool
    import rpc_bitcoin
    row = TX[:4] + ["sigsig", "pub", "o" * 50, "ž" * 10]
    monkeypatch.setattr(mempool, "MEMPOOL", SimpleNamespace(wire_transactions=lambda: [row]))
    node = SimpleNamespace(fork_height=100, last_block=last_block, base_fee=None)
    out = _handler(rpc_bitcoin, node).rpc_getmempoolentry(None, ["sigsig"])
    assert out["fees"]["base"] == ("0.01010000" if last_block == 98 else "0.01040000")


def test_sender_fee_params_from_new_old_and_unknown_nodes():
    import send_nogui_noconf as sender
    node = sender.Node.__new__(sender.Node)
    node.caps = {}

    def fee(info):
        node._get = lambda path: info
        return essentials.fee_calculate("ž" * 10, "o" * 50, **node.fee_params())
    assert fee({"base_fee": "0.02", "fork_height": 100, "next_height": 99}) == Decimal("0.0201")
    assert fee({"base_fee": "0.02", "fork_height": 100, "next_height": 100}) == Decimal("0.0204")
    assert fee({"base_fee": "0.02", "post_fork": True}) == Decimal("0.0204")
    assert fee({"base_fee": "0.02", "post_fork": False}) == Decimal("0.0201")
    assert fee({}) == Decimal("0.0101")
    node.caps = None                                                   # socket-only node
    assert node.fee_params() == {}


# ------------------------------------------------------------------------------------- /api/proxy
@pytest.mark.parametrize("target,expected", [
    ("http://node.example:5659/api/status", ("http", "node.example", 5659, "/api/status")),
    ("https://node.example/api", ("https", "node.example", 443, "/api")),
    ("http://[2606:4700::1]/api/fee?x=1#frag", ("http", "2606:4700::1", 80, "/api/fee?x=1")),
    ("http://a.b/api/transaction/ab%2Fcd%2B1", ("http", "a.b", 80, "/api/transaction/ab%2Fcd%2B1")),
    ("http://a.b:0/api", ("http", "a.b", 0, "/api")),                  # port 0 is not "default"
])
def test_proxy_target_accepts(target, expected):
    assert rest_api._proxy_target(target) == expected


@pytest.mark.parametrize("target", [
    None, "", "ftp://a.b/api", "file:///etc/passwd", "//a.b/api", "http:///api",
    "http://a.b/api/x\r\nHost: evil", "http://a.b/api/x y", "http://a.b/api\\..\\x", "http://a.b/api/ž",
    "http://user:pw@a.b/api", "http://a.b:99999/api", "http://a.b:x/api", "http://[::1/api",
    "http://[fe80::1%25eth0]/api", "http://a%2eb/api", "http://a.b/api/" + "x" * 3000,
])
def test_proxy_target_bad_request(target):
    with pytest.raises(rest_api._BadRequest):
        rest_api._proxy_target(target)


@pytest.mark.parametrize("path", [
    "/", "/apix", "/api/../admin", "/api/%2e%2e/admin", "/api/%252e%252e/admin", "/api/x/..%2f..%2fadmin",
    "/api/..%5cadmin", "/api/./x", "/api/proxy?target=http://a.b/api", "/api//PROXY", "/api/%70roxy",
    "/api/snapshot", "/api/snapshot/info",
])
def test_proxy_target_forbidden_paths(path):
    with pytest.raises(rest_api._Forbidden):
        rest_api._proxy_target("http://a.b" + path)


@pytest.mark.parametrize("addr,public", [
    ("2606:4700::1111", True), ("1.1.1.1", True),
    ("fec0::1", False), ("::127.0.0.1", False), ("::ffff:0:10.0.0.1", False), ("64:ff9b:1::a00:1", False),
    ("2606:4700::5efe:10.0.0.1", False), ("2606:4700::200:5efe:10.0.0.1", False), ("3fff::1", False),
    ("2001:0:7f00::1", False), ("2002:a9fe:a9fe::", False), ("192.88.99.1", False), ("168.63.129.16", False),
])
def test_ip_is_public_embeddings(addr, public):
    assert api_common.ip_is_public(ipaddress.ip_address(addr)) is public


def test_proxy_connects_to_the_vetted_address_only(monkeypatch):
    h = _handler(rest_api, SimpleNamespace(rest_api_port=5659))
    answers = iter([[(0, 0, 0, "", ("8.8.8.8", 0))], [(0, 0, 0, "", ("127.0.0.1", 0))]])     # rebinding DNS
    monkeypatch.setattr(rest_api.socket, "getaddrinfo", lambda *a, **k: next(answers))
    seen = []
    h._proxy_fetch = lambda scheme, host, ip, port, path: (seen.append((host, ip, port)), (200, b"{}"))[1]
    monkeypatch.setattr(rest_api, "_proxy_rl", {})
    assert h._proxy({"target": ["http://evil.example:5659/api/status"]}) == (200, {})
    assert seen == [("evil.example", "8.8.8.8", 5659)]
    monkeypatch.setattr(rest_api.socket, "getaddrinfo", lambda *a, **k: [
        (0, 0, 0, "", ("8.8.8.8", 0)), (0, 0, 0, "", ("10.0.0.1", 0))])                      # one bad answer
    for _ in range(rest_api.PROXY_MAX_CONCURRENCY + 1):          # a refusal gives its relay slot back
        with pytest.raises(rest_api._Forbidden):
            h._proxy({"target": ["http://evil.example:5659/api/status"]})


class _Upstream(BaseHTTPRequestHandler):
    def do_GET(self):
        code = int(self.path.rsplit("/", 1)[1])
        self.send_response(code)
        self.send_header("Content-Type", "text/html" if code == 201 else "application/json; charset=utf-8")
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *a):
        pass


def test_proxy_fetch_status_and_content_type():
    srv = HTTPServer(("127.0.0.1", 0), _Upstream)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        h = _handler(rest_api, SimpleNamespace())

        def fetch(code):
            return h._proxy_fetch("http", "x", "127.0.0.1", srv.server_address[1], "/api/%d" % code)
        assert fetch(200) == (200, b"{}")
        assert fetch(404) == (404, b"{}")
        for code in (300, 302, 305, 308):
            with pytest.raises(rest_api._Forbidden):
                fetch(code)
        with pytest.raises(ValueError):
            fetch(201)                                                 # not JSON
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.mark.parametrize("head", [
    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n\r\n", b"HTTP/1.1 200 OK\r\nX-Slow: "])
def test_proxy_deadline_beats_a_dripping_upstream(monkeypatch, head):
    monkeypatch.setattr(rest_api, "PROXY_DEADLINE", 0.6)
    lst = socket.create_server(("127.0.0.1", 0))

    def drip():
        c, _ = lst.accept()
        try:
            c.sendall(head)
            for _ in range(100):                                       # always well inside PROXY_TIMEOUT
                c.sendall(b"1")
                time.sleep(0.1)
        except OSError:
            pass
        finally:
            c.close()
    threading.Thread(target=drip, daemon=True).start()
    h = _handler(rest_api, SimpleNamespace())
    started = time.monotonic()
    try:
        with pytest.raises(Exception):
            h._proxy_fetch("http", "x", "127.0.0.1", lst.getsockname()[1], "/api/x")
        assert time.monotonic() - started < 4
    finally:
        lst.close()
