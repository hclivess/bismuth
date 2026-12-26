"""
Regressions for the API / wallet / plugin review: one compact test per fix. Everything runs in-process over a
temporary LMDB ledger behind the real HTTP handlers on a loopback port; no node, no network.
"""
import http.client
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from decimal import Decimal
from types import SimpleNamespace

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import api_common  # noqa: E402
import block_store  # noqa: E402
import mempool as mp  # noqa: E402
import options  # noqa: E402
import rest_api  # noqa: E402
import rest_stats  # noqa: E402
import rpc_bitcoin  # noqa: E402
import rpc_ethereum  # noqa: E402
import token_index  # noqa: E402

A, B, C, D = "a" * 56, "b" * 56, "c" * 56, "d" * 56
SUBMIT = json.dumps([["1700000000.00", A, B, "1.00000000", "s", "p", "", ""]])


class _Log:
    def __getattr__(self, _name):
        return lambda *a, **k: None


def _commit(store, height, tag="x", amount="1", reward="5", miner=C, fee="0.01"):
    """One block: a transfer A -> B and the coinbase. ``tag`` makes the block hash and signatures distinct."""
    block_hash = "%02x" % ord(tag[0]) + "%054x" % height
    ts = "%.2f" % (1.6e9 + height)
    store.commit_block(height, block_hash, [
        (height, ts, A, B, amount, "%s/+%d" % (tag, height) + "S" * 50, "pk", block_hash, fee, "0", "", ""),
        (height, ts, miner, miner, "0", "cb%s%d" % (tag, height) + "S" * 50, "pk", block_hash, "0", reward, "0", "n")])


@pytest.fixture
def node(tmp_path):
    store = block_store.BlockStore(str(tmp_path / "blockstore-ledger.db"), map_size=1 << 26)
    for h in range(1, 6):
        _commit(store, h)
    peers = SimpleNamespace(connection_pool=["1.2.3.4:5658"], peer_dict={"1.2.3.4": "5658"},
                            peer_opinion_dict={"1.2.3.4": 777}, is_allowed=lambda *a: True,
                            is_whitelisted=lambda *a: True)
    yield SimpleNamespace(
        ledger=store, ledger_path=str(tmp_path / "ledger.db"), last_block=5, hdd_block=5, last_block_hash="z",
        fork_height=None, peers=peers, app_version="x", base_fee=None, port=5658, IS_STOPPING=False,
        logger=SimpleNamespace(app_log=_Log()), rest_api_write=True, snapshot_serve=True, token_index=None,
        ledger_integer_amounts=True, is_mainnet=True, is_testnet=False, is_regnet=False)
    store.close()


@pytest.fixture
def serve(node):
    servers = []

    def start(module):
        server = api_common.BoundedThreadingHTTPServer(("127.0.0.1", 0), module._make_handler(node))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)

        def request(path, method="GET", body=None, headers=None):
            conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=20)
            try:
                conn.request(method, path, body=body, headers=headers or {})
                r = conn.getresponse()
                raw = r.read()
                return r.status, (json.loads(raw) if raw else None), r.headers
            finally:
                conn.close()
        request.port = server.server_address[1]
        return request
    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


def _rpc(request, method, *params):
    return request("/", "POST", json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}))[1]


# ------------------------------------------------------------------------------------- token index
def test_token_index_refuses_nul_names_and_negative_supply(tmp_path):
    ti = token_index.TokenIndex(str(tmp_path / "t"), map_size=1 << 24)
    ti.register_issue(1, 1, "good", A, "i1", 100)
    ti.register_issue(1, 1, "bad", A, "i2", -5)
    ti.register_issue(1, 1, "good\0" + B, A, "i3", 7)
    ti.apply_transfer(2, 2, "good", A, B + "\0x", "t1", 5)
    ti.register_alias(2, A, "al\0ias")
    assert [t[0] for t in ti.tokens_list()] == ["good"]
    assert ti.token_debit("good", A, 9) == 0 and ti.alias_owner("al\0ias") is None
    ti.close()


def test_token_index_from_older_rules_is_rebuilt_once(tmp_path):
    def reopen():
        return token_index.TokenIndex(str(tmp_path / "t"), map_size=1 << 24)
    ti = reopen()
    ti.register_issue(5, 1, "good", A, "i1", 100)
    ti.close()
    ti = reopen()                                        # clean rows: kept, no backfill
    assert ti.indexed_height() == 5
    with ti.store.txn(write=True) as txn:                # as an old version would have left it
        txn.put(ti.tokreg, b"neg", json.dumps({"supply": "-1", "h": 5}).encode())
        txn.delete(ti.meta, b"version")
    ti.close()
    ti = reopen()
    assert ti.indexed_height() == 0 and ti.tokens_list() == []
    ti.register_issue(5, 1, "good", A, "i1", 100)
    ti.close()
    ti = reopen()
    assert ti.indexed_height() == 5
    ti.close()


def test_plugin_skips_a_transfer_with_nul_in_a_name():
    from test_review2_storage_plugin import _load_plugin
    calls = []
    p = _load_plugin()
    p.ti = SimpleNamespace(has_txid=lambda txid: False, mark_noop=lambda h, txid: calls.append((h, txid)))
    p._transfer(7, "1", A, B, "S" * 60, "to\0k:1")
    assert calls == [(7, "S" * 56)]


# ------------------------------------------------------------------------------------- snapshot
def _snapshot_raw(port, headers=""):
    s = socket.create_connection(("127.0.0.1", port), timeout=10)
    s.sendall(("GET /api/snapshot HTTP/1.1\r\nHost: x\r\n%s\r\n" % headers).encode())
    data = b""
    try:
        while True:
            part = s.recv(65536)
            if not part:
                return data
            data += part
    except OSError:
        return data
    finally:
        s.close()


def test_snapshot_streams_are_bounded_per_client_and_in_total(serve, monkeypatch):
    import snapshot_p2p
    release = threading.Event()
    monkeypatch.setattr(snapshot_p2p, "stream_db_snapshot", lambda n, f: release.wait(10))
    request = serve(rest_api)
    threads = [threading.Thread(target=_snapshot_raw, args=(request.port, "X-Real-IP: 8.8.8.%d\r\n" % i))
               for i in range(rest_api.SNAPSHOT_MAX_STREAMS)]
    threads[0].start()
    _until(lambda: len(rest_api._snapshot_ips) == 1)
    assert request("/api/snapshot", headers={"X-Real-IP": "8.8.8.0"})[0] == 503        # one per client
    for t in threads[1:]:
        t.start()
    _until(lambda: len(rest_api._snapshot_ips) == len(threads))
    status, body, _h = request("/api/snapshot", headers={"X-Real-IP": "9.9.9.9"})      # and in total
    assert status == 503 and body["error"] == "snapshot_busy"
    release.set()
    for t in threads:
        t.join()
    _until(lambda: not rest_api._snapshot_ips)


def test_snapshot_cuts_off_a_client_that_does_not_read(serve, monkeypatch):
    import snapshot_p2p
    monkeypatch.setattr(rest_api, "_snapshot_deadline", lambda store: 0.5)

    def endless(_node, f):
        while True:
            f.write(b"x" * 65536)
    monkeypatch.setattr(snapshot_p2p, "stream_db_snapshot", endless)
    s = socket.create_connection(("127.0.0.1", serve(rest_api).port))
    s.sendall(b"GET /api/snapshot HTTP/1.1\r\nHost: x\r\n\r\n")
    _until(lambda: rest_api._snapshot_ips)
    _until(lambda: not rest_api._snapshot_ips)
    s.close()


def test_snapshot_failure_adds_nothing_to_the_image(serve, monkeypatch):
    import snapshot_p2p

    def boom(_node, f):
        f.write(b"PARTIAL")
        f.flush()
        raise OSError("disk")
    monkeypatch.setattr(snapshot_p2p, "stream_db_snapshot", boom)
    raw = _snapshot_raw(serve(rest_api).port)
    assert raw.count(b"HTTP/1.1") == 1 and raw.endswith(b"PARTIAL")


def _until(condition, seconds=10):
    deadline = time.time() + seconds
    while not condition():
        assert time.time() < deadline, "condition not reached"
        time.sleep(0.02)


# ------------------------------------------------------------------------------------- caches and reorgs
def test_supply_and_stats_follow_a_reorg(serve, node):
    request, store = serve(rest_api), node.ledger

    def supply():
        out = {}

        def ready():
            out.update(request("/api/supply")[1])
            return out["status"] == "ok"
        _until(ready)
        return Decimal(str(out["circulating"]))

    def truth():
        return Decimal(sum(parts[1] - parts[3] for _a, parts in store.iter_balances())) / 10 ** 8

    def stats():
        for _ in range(2):
            rest_stats._maintain(node)
            _until(lambda: not node._stats_maintaining)
        return ({m["address"] for m in rest_stats.top_miners(node, None)["miners"]},
                Decimal(str(rest_stats.largest_txs(node, None)["txs"][0]["amount"])))

    assert supply() == truth()
    _commit(store, 6, amount="900000", fee="3", miner=D)
    node.hdd_block = 6
    assert supply() == truth()
    assert stats() == ({C, D}, 900000)
    store.rollback(5)
    _commit(store, 6, "y")
    _commit(store, 7, "y")
    node.hdd_block = 7
    assert supply() == truth()
    assert stats() == ({C}, 1)


# ------------------------------------------------------------------------------------- REST requests
@pytest.mark.parametrize("messages,accepted", [(["Success"], 1), (["Mempool: Signature did not match"], 0)])
def test_submission_reports_what_the_mempool_said(serve, monkeypatch, messages, accepted):
    monkeypatch.setattr(mp, "MEMPOOL", SimpleNamespace(merge=lambda *a, **k: messages))
    status, body, _h = serve(rest_api)("/api/transaction", "POST", SUBMIT)
    assert (status, body["submitted"], body["accepted"], body["result"]) == (200, 1, accepted, messages)


def test_cors_preflight(serve):
    status, body, headers = serve(rest_api)("/api/transaction", "OPTIONS")
    assert (status, body, headers["Access-Control-Allow-Origin"]) == (204, None, "*")
    assert "POST" in headers["Access-Control-Allow-Methods"]
    assert headers["Access-Control-Allow-Headers"] == "Content-Type"


def test_submitblock_says_when_the_block_was_not_examined(serve, monkeypatch):
    import digest
    monkeypatch.setattr(digest, "digest_block", lambda *a, **k: None)
    monkeypatch.setattr(api_common, "check_block_submit", lambda *a: None)
    _status, body, _h = serve(rest_api)("/api/block", "POST", json.dumps({"block": [[["x"] * 8]]}))
    assert body["accepted"] is False and "retry" in body["reason"]
    assert "retry" in _rpc(serve(rpc_bitcoin), "submitblock", [[["x"] * 8]])["result"]


def test_path_segments_are_decoded(serve, node):
    asked = []
    node.token_index = SimpleNamespace(token_detail=lambda name, *_a: asked.append(name) or {"token": name})
    request = serve(rest_api)
    request("/api/token/my%20token")
    assert asked == ["my token"]
    for path in ("x/+3SSS", "x%2F%2B3SSS", "x%2F%2B3SSS/"):
        assert request("/api/transaction/" + path)[0] == 200
    assert request("/api/transaction/x//3SSS")[0] == 404


@pytest.mark.parametrize("path", ["block/height/-1", "block/height/" + "9" * 30, "blocks/since/" + "9" * 30,
                                  "blocks/range/1/" + "9" * 30, "headers/range/-5/3"])
def test_heights_out_of_range_are_bad_requests(serve, path):
    assert serve(rest_api)("/api/" + path)[0] == 400


def test_malformed_url_is_a_bad_request(serve):
    s = socket.create_connection(("127.0.0.1", serve(rest_api).port), timeout=10)
    s.sendall(b"GET http://[ HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
    assert b" 400 " in s.recv(200).split(b"\r\n")[0]
    s.close()


def test_probe_works_on_a_copy_of_the_pool(monkeypatch):
    held = []

    class Probe:
        def __init__(self, *a, **k):
            pass

        def merge(self, txs, *a):
            held.append(dict(self.pool.txids))
            self.pool.add(("1", "a", "b", "1", "probe sig", "", "", ""), txid="probe")
            return ["Success"]
    live = SimpleNamespace(lock=threading.RLock(), config=None, db_lock=None, testnet=False, pool=mp.TxPool())
    live.pool.add(("1", "a", "b", "1", "sig", "", "", ""), txid="t")
    monkeypatch.setattr(mp, "MEMPOOL", live)
    monkeypatch.setattr(mp, "Mempool", Probe)
    assert api_common.probe_transactions(None, json.loads(SUBMIT), None, None) == [(True, "")]
    assert held == [{"t": "sig"}] and live.pool.txids == {"t": "sig"} and list(live.pool.rows) == ["sig"]


# ------------------------------------------------------------------------------------- client address
def _client(peer, **headers):
    return api_common.client_ip(SimpleNamespace(client_address=(peer, 1),
                                                headers={k.replace("_", "-"): v for k, v in headers.items()}))


def test_forwarded_client_address_counts_only_from_loopback():
    assert _client("127.0.0.1") == "127.0.0.1"
    assert _client("127.0.0.1", X_Real_IP="8.8.8.8") == "8.8.8.8"
    assert _client("127.0.0.1", X_Forwarded_For="127.0.0.1, 8.8.4.4") == "8.8.4.4"
    assert _client("127.0.0.1", X_Real_IP="localhost") == "0.0.0.0"
    assert _client("5.5.5.5", X_Real_IP="127.0.0.1", X_Forwarded_For="127.0.0.1") == "5.5.5.5"


def test_write_gate_sees_the_forwarded_client(serve, node, monkeypatch):
    monkeypatch.setattr(mp, "MEMPOOL", SimpleNamespace(merge=lambda *a, **k: ["Success"]))
    node.peers.is_allowed = lambda ip, _what: ip == "127.0.0.1"
    request = serve(rest_api)
    assert request("/api/transaction", "POST", SUBMIT)[0] == 200
    assert request("/api/transaction", "POST", SUBMIT, {"X-Real-IP": "8.8.8.8"})[0] == 403


# ------------------------------------------------------------------------------------- JSON-RPC adapters
def test_rpc_deeply_nested_json_is_a_parse_error(serve):
    for module in (rpc_bitcoin, rpc_ethereum):
        assert serve(module)("/", "POST", "[" * 100000)[1]["error"]["code"] == -32700


def test_rpc_ids_starting_with_0x(serve, node):
    """A base64 signature may begin with "0x": it is looked up as given before the prefix is taken off."""
    _commit(node.ledger, 6, "0xab")
    node.hdd_block = node.last_block = 6
    btc, eth = serve(rpc_bitcoin), serve(rpc_ethereum)
    for txid in ("0xab/+6SS", "0x" + "x/+5SS"):
        assert not _rpc(btc, "getrawtransaction", txid, True).get("error"), txid
        assert _rpc(eth, "eth_getTransactionByHash", txid)["result"], txid


def test_rpc_peers_and_received(serve):
    btc = serve(rpc_bitcoin)
    assert _rpc(btc, "getpeerinfo")["result"][0]["startingheight"] == 777
    assert _rpc(btc, "getaddednodeinfo")["result"][0]["connected"] is True
    assert Decimal(str(_rpc(btc, "getreceivedbyaddress", A)["result"])) == 0        # spent 5.05, received nothing
    assert Decimal(str(_rpc(btc, "getreceivedbyaddress", B)["result"])) == 5
    assert Decimal(str(_rpc(btc, "getreceivedbyaddress", C)["result"])) == 25


def test_amounts_are_never_in_scientific_notation(serve):
    empty = "d" * 56
    assert serve(rest_api)("/api/balance/" + empty)[1]["balance"] == "0.00000000"
    assert _rpc(serve(rpc_bitcoin), "getreceivedbyaddress", empty)["result"] == "0.00000000"


# ------------------------------------------------------------------------------------- config.toml types
@pytest.mark.parametrize("kind,given,expected", [
    ("bool", "false", False), ("bool", "True", True), ("bool", 1, True), ("int", "7", 7), ("int", 7, 7),
    ("str", 5658, "5658"), ("str", ["a", "b"], "a,b"), ("list", ["a"], ["a"]), ("list", "a, b", ["a", "b"])])
def test_toml_values_convert(kind, given, expected):
    got = options._coerce_toml("f", "key", kind, given)
    assert got == expected and type(got) is type(expected)


@pytest.mark.parametrize("kind,given", [("bool", "off "), ("bool", 2), ("bool", []), ("int", True), ("int", 1.5),
                                        ("int", "x"), ("str", True), ("list", 5), ("dict", "x")])
def test_toml_values_that_do_not_fit_name_the_key(kind, given):
    with pytest.raises(ValueError, match="somekey"):
        options._coerce_toml("f", "somekey", kind, given)


# ------------------------------------------------------------------------------------- installer
def test_installer_leaves_the_ledger_dir_to_the_service_user():
    text = open(os.path.join(ROOT, "install_node.sh")).read()
    assert subprocess.run(["bash", "-n", os.path.join(ROOT, "install_node.sh")]).returncode == 0
    assert re.search(r'^mkdir -p static\n\[\[ "\$RUN_USER" != "root" \]\] && chown "\$RUN_USER" static', text, re.M)
    assert '"${AS_USER[@]}" "$PYTHON" - "$LEDGER_DIR"' in text


# ------------------------------------------------------------------------------------- browser wallet
def _node(script):
    if shutil.which("node") is None:
        pytest.skip("node is not installed")
    out = subprocess.run(["node", "--input-type=module", "-e", script], capture_output=True, text=True, cwd=ROOT)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_js_repr_matches_cpython():
    texts = ["it's", 'say "x"', "it's \"x\"", "a\\b\n\r\t", "\x00\x1f\x7f\x85\xa0\xad", "​ 　﻿",
             "\U000e0001\U0001f600", "žluť 漢"]
    got = _node("import {pyReprStr} from './web/lib/bismuth-tx.js';"
                "console.log(JSON.stringify(%s.map(pyReprStr)))" % json.dumps(texts))
    assert got == [repr(t) for t in texts]


def test_signed_messages_cannot_be_transactions():
    import bismuth_serialize
    tx = ("1700000000.00", A, B, "1.00000000", "", "")
    message = bismuth_serialize.signature_buffer(*tx).decode()
    got = _node("import {messageBuffer} from './web/wallet/wallet-core.js';"
                "const refused = []; for (const m of [new Uint8Array(3), null, 5])"
                "{ try { messageBuffer(m) } catch(e) { refused.push(1) } }"
                "console.log(JSON.stringify([Buffer.from(messageBuffer(%s)).toString('hex'),"
                "Buffer.from(messageBuffer('ž')).toString('hex'), refused.length]))" % json.dumps(message))
    prefix = b"\x18Bismuth Signed Message:\n"
    assert bytes.fromhex(got[0]) == prefix + b"%d\n" % len(message) + message.encode()
    assert bytes.fromhex(got[1]) == prefix + b"2\n" + "ž".encode()
    assert got[2] == 3
