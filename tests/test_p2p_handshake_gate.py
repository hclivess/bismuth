"""Inbound P2P gate: sync/gossip commands need a `version` handshake, clients that never send one still work, and
inbound/outbound share one thread budget."""
import threading

import pytest

import node as node_mod
import peershandler
from test_review2_net_handlers import _make_node, _run_inbound, _Script, _Sock


@pytest.mark.parametrize("command", sorted(node_mod.HANDSHAKE_COMMANDS))
def test_state_changing_commands_need_a_handshake(monkeypatch, command):
    n, _db = _make_node(monkeypatch)
    sock, script = _Sock(), _Script([command, "x"])
    _run_inbound(monkeypatch, script, sock)
    assert script.sent == [] and sock.closed
    assert script.items == ["x"], "the payload was read before the refusal"
    assert not n.peers.is_banned(sock.ip)


def test_handshaked_peer_is_served(monkeypatch):
    n, _db = _make_node(monkeypatch)
    script = _Script(["version", "mainnet0021", "sendsync"])
    _run_inbound(monkeypatch, script, _Sock())
    assert script.sent == ["ok", "sync"]


def test_wrong_version_does_not_open_the_gate(monkeypatch):
    n, _db = _make_node(monkeypatch)
    script = _Script(["version", "other", "sendsync"])
    _run_inbound(monkeypatch, script, _Sock())
    assert script.sent == ["notok"]


def test_whitelisted_client_is_exempt(monkeypatch):
    n, _db = _make_node(monkeypatch)
    script = _Script(["sendsync"])
    _run_inbound(monkeypatch, script, _Sock("127.0.0.1"))
    assert script.sent == ["sync"]


def test_clients_without_version_keep_working(monkeypatch):
    n, _db = _make_node(monkeypatch)
    script = _Script(["getversion", "listlim", 5])
    _run_inbound(monkeypatch, script, _Sock())
    assert script.sent == ["mainnet0021", []]


@pytest.mark.parametrize("handshake,counted", [([], False), (["version", "mainnet0021"], True)])
def test_height_only_counts_after_a_handshake(monkeypatch, handshake, counted):
    n, _db = _make_node(monkeypatch)
    seen = []

    def peek():
        seen.append(dict(n.peers.peer_opinion_dict))
        return "getversion"
    script = _Script(handshake + ["blockheight", 1500, peek])
    _run_inbound(monkeypatch, script, _Sock())
    assert 1000 in script.sent                      # answered either way (deployed possession probes)
    assert bool(seen[0]) is counted


def test_both_directions_share_one_budget():
    stop = threading.Event()
    base = peershandler.p2p_thread_count()

    def run(name):
        t = threading.Thread(target=stop.wait, name=name, daemon=True)
        t.start()
        return t
    threads = [run("in_1.1.1.1") for _ in range(3)] + [run("out_2.2.2.2_5658") for _ in range(3)]
    threads += [run("rest-1") for _ in range(20)]    # other services do not eat the budget
    try:
        assert peershandler.p2p_thread_count() == base + 6
        assert peershandler.inbound_slot_free((base + 6) * 1.5)
        assert not peershandler.inbound_slot_free(base + 6)
        assert peershandler.outbound_slot_free(base + 7)      # 1/3 of the budget is left to dial out
        assert not peershandler.outbound_slot_free(base + 6)  # and dialing stops at the limit, not at 3x
    finally:
        stop.set()
        for t in threads:
            t.join()
