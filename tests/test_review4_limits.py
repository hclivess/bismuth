"""
What one request may cost the node: REST block ranges, the socket balance commands, fork-resolution replies.

Run with: python3 -m pytest tests/test_review4_limits.py -v
"""
import socket
import threading
import time
from types import SimpleNamespace

import pytest

import api_sync
import apihandler_address
import connections
import fork_resolution
import rest_api
import rest_client
from test_review3_api import _commit, node, serve  # noqa: F401  (fixtures)


@pytest.fixture
def chain(serve, node):  # noqa: F811
    for h in range((node.ledger.tip() or 0) + 1, 31):
        _commit(node.ledger, h)
    node.last_block = 30
    return serve(rest_api).port


def test_block_range_ends_early_and_clients_continue(chain, monkeypatch):
    whole = rest_client.fetch_range("127.0.0.1", chain, 1, 30)
    assert [b["block_height"] for b in whole] == list(range(1, 31))
    monkeypatch.setattr(rest_api, "RANGE_BYTES", 5000)
    first = rest_client._get_json("http://127.0.0.1:%d/api/blocks/range/1/30" % chain)
    assert 1 <= first["end"] < 30 and first["blocks"][-1]["block_height"] == first["end"]
    assert rest_client.fetch_range("127.0.0.1", chain, 1, 30) == whole
    part = rest_client.fetch_sync_range("127.0.0.1", chain, 1, 30)
    assert part and part[-1]["block_height"] == first["end"]
    monkeypatch.setattr(rest_api, "RANGE_BYTES", 1)             # a block larger than the budget is still served
    assert [b["block_height"] for b in rest_client.fetch_range("127.0.0.1", chain, 1, 3)] == [1, 2, 3]


@pytest.mark.parametrize("heights,taken", [([1, 2, 3, 4], 4), ([1, 2, 4], 2), ([2, 3], None), ([], None),
                                           ([1, 1, 3], None), ([1, 2, 3, 4, 5], None)])
def test_segment_is_the_unbroken_run(monkeypatch, heights, taken):
    monkeypatch.setattr(rest_client, "is_rest_capable", lambda *a, **k: True)
    monkeypatch.setattr(rest_client, "fetch_headers",
                        lambda *a, **k: [{"block_height": h, "block_hash": "h%d" % h} for h in range(1, 5)])
    monkeypatch.setattr(rest_client, "parallel_fetch_sync", lambda *a, **k: [
        {"block_height": h, "block_hash": "h%d" % h, "transactions": [h]} for h in heights])
    got = api_sync.sync_segment("x", 1, 1, 4)
    assert (got and len(got)) == taken


def test_segment_from_another_branch_is_not_ours_to_digest(monkeypatch):
    monkeypatch.setattr(rest_client, "is_rest_capable", lambda *a, **k: True)
    monkeypatch.setattr(rest_client, "fetch_headers", lambda host, port, start, end, **k: [
        {"block_height": h, "block_hash": "h%d" % h} for h in range(start, end + 1)])
    monkeypatch.setattr(rest_client, "parallel_fetch_sync", lambda host, port, start, end, **k: [
        {"block_height": h, "block_hash": "h%d" % h, "transactions": [h]} for h in range(start, end + 1)])
    assert api_sync.sync_segment("x", 1, 5, 7, parent_hash="h4") == [[5], [6], [7]]
    assert api_sync.sync_segment("x", 1, 5, 7, parent_hash="ours") is None


def _drip(sock, payload, pause):
    try:
        sock.sendall(str(len(payload)).zfill(10).encode())
        for i in range(len(payload)):
            sock.sendall(payload[i:i + 1])
            time.sleep(pause)
    except OSError:
        pass


def test_a_dripping_peer_cannot_hold_the_fork_resolution(monkeypatch):
    monkeypatch.setattr(fork_resolution, "REPLY_MAX_S", 1)
    ours, theirs = socket.socketpair()
    link = fork_resolution.PeerLink.__new__(fork_resolution.PeerLink)
    link.sock, link.timeout, link.non_answers = ours, 5, 0
    threading.Thread(target=_drip, args=(theirs, b'"' + b"x" * 200 + b'"', 0.05), daemon=True).start()
    t0 = time.monotonic()
    assert link.knows(1, "aa") is None and not link.alive       # no answer: evidence of nothing
    assert time.monotonic() - t0 < 4
    theirs.close()


@pytest.mark.parametrize("addresses,minconf", [(["a"] * (apihandler_address.MAX_ADDRESSES + 1), 1), ("abc", 1),
                                               (["a"], apihandler_address.MAX_MINCONF + 1)])
def test_balance_commands_refuse_costly_questions(addresses, minconf):
    ours, theirs = socket.socketpair()
    connections.send(theirs, addresses)
    connections.send(theirs, minconf)
    with pytest.raises(ValueError):
        apihandler_address._receive_query(ours)
    connections.send(theirs, ["a", "b"])
    connections.send(theirs, 0)
    assert apihandler_address._receive_query(ours) == (["a", "b"], 1)
    ours.close()
    theirs.close()


def test_announcements_are_looked_up_once_per_block():
    import dbhandler
    rows, calls = [], []
    store = SimpleNamespace(tip=lambda: len(rows), generation=0,
                            address_rows=lambda *a, **k: calls.append(1) or list(reversed(rows)))
    db = dbhandler.DbHandler.__new__(dbhandler.DbHandler)
    db.store = store
    n = SimpleNamespace(genesis="g")
    assert db.annget(n) == "No announcement" and db.annverget(n) == "?" and len(calls) == 1
    for op, text in (("ann", "old"), ("ann", "new"), ("annver", "9")):
        rows.append((1, "0", "g", "g", 0, "s", "p", "h", 0, 0, op, text))
    assert db.annget(n) == "new" and db.annverget(n) == "9" and len(calls) == 2
