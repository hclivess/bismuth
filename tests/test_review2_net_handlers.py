"""Review-2 (P2P networking) regression tests for the inbound handler (node.py) and the outbound worker
(worker.py).

HERMETIC: no node subprocess, no real sockets, no ledger. The handler/worker run against a stub node, a
real Peers manager, scripted send/receive (monkeypatched into the module namespace) and a stub DbHandler.

  * A peer that gets banned (by this connection's own strike, or by another thread) ended the command
    loop WITHOUT the cleanup the exception path does: its height opinion stayed in peer_opinion_dict
    (a banned height-liar kept steering consensus_max — which gates syncing and orphans mined blocks)
    and, outbound, its ip:port stayed in connection_pool (inflating outbound_count and making
    can_connect_to refuse that peer until restart) with the socket left open.
  * A peer banned by the 'peer_ip' plugin filter was "disconnected" but the handler went on (recorded it
    as a discovery candidate and entered the command loop on the closed socket).
  * listlim/listlimjson/addlistlim/addlistlimjson passed a peer-chosen row limit straight to the ledger;
    with the default allowed="...,any" any internet peer could ask for 10**9 rows and make the node
    materialise the whole ledger in memory.
"""
import threading
import types

import pytest

import node as node_mod
import peershandler
import worker as worker_mod


class _Log:
    def info(self, *a, **k):
        pass

    def warning(self, *a, **k):
        pass

    error = warning


class _Script:
    """Scripted receive(): pops items; a callable item is called (side effect) and its result returned."""

    def __init__(self, items):
        self.items = list(items)
        self.sent = []

    def receive(self, sdef, *a, **k):
        if not self.items:
            raise RuntimeError("Socket EOF (script exhausted)")
        item = self.items.pop(0)
        return item() if callable(item) else item

    def send(self, sdef, data, *a, **k):
        self.sent.append(data)


class _Sock:
    def __init__(self, ip="203.0.113.7"):
        self.ip = ip
        self.closed = False

    def getpeername(self):
        return (self.ip, 40000)

    def close(self):
        self.closed = True

    # socks.socksocket surface (worker)
    def setproxy(self, *a, **k):
        pass

    def settimeout(self, *a):
        pass

    def connect(self, *a):
        pass


class _Db:
    def __init__(self):
        self.limits = []

    def block_height_from_hash(self, h):
        return None

    def latest_rows(self, limit):
        self.limits.append(int(limit))
        return []

    def address_rows(self, address, limit=None):
        self.limits.append(limit)
        return []

    def close(self):
        pass


class _Plugins:
    def execute_filter_hook(self, name, data, *a, **k):
        if name == "peer_ip" and data.get("ip") in _Plugins.ban:
            data["ip"] = "banned"
        return data

    def execute_action_hook(self, *a, **k):
        pass

    def peer_command_handler(self, data):
        return None

    ban = set()


def _make_node(monkeypatch, ban_threshold=30):
    cfg = types.SimpleNamespace(banlist=[], whitelist=["127.0.0.1"], ban_threshold=ban_threshold,
                                accept_peers=True, regnet=False, testnet=False, version="mainnet0021",
                                version_allow=["mainnet0021"], port="5658", node_ip="127.0.0.1",
                                allowed="127.0.0.1,any", nodes_ban_reset=5, thread_limit=1000)
    n = types.SimpleNamespace(IS_STOPPING=False, thread_limit=1000, version="mainnet0021",
                              version_allow=["mainnet0021"], is_regnet=False, regnet_peering=False,
                              db_lock=threading.Lock(), pause=0, syncing=[], hdd_block=1000,
                              hdd_hash="ab" * 28, egress=True, fork_resolution="measured", debug=False,
                              tor_manager=None, logger=types.SimpleNamespace(app_log=_Log()),
                              plugin_manager=_Plugins())
    n.peers = peershandler.Peers(n.logger.app_log, config=cfg, node=n)
    db = _Db()
    monkeypatch.setattr(node_mod.dbhandler.DbHandler, "for_node", staticmethod(lambda _n: db), raising=False)
    monkeypatch.setattr(node_mod, "node", n, raising=False)
    monkeypatch.setattr(node_mod, "extra_commands", {}, raising=False)
    monkeypatch.setattr(worker_mod, "node", n, raising=False)
    return n, db


def _run_inbound(monkeypatch, script, sock):
    monkeypatch.setattr(node_mod, "receive", script.receive)
    monkeypatch.setattr(node_mod, "send", script.send)
    h = object.__new__(node_mod.ThreadedTCPRequestHandler)
    h.request = sock
    h.handle()


def test_inbound_ban_break_removes_consensus_opinion(monkeypatch):
    n, _db = _make_node(monkeypatch, ban_threshold=2)
    sock = _Sock()
    # blockheight 999 (< ours) -> they send a hash we don't know -> "Forked" strike(2) -> banned -> break
    script = _Script(["blockheight", 999, "cd" * 28])
    _run_inbound(monkeypatch, script, sock)
    assert n.peers.is_banned(sock.ip)
    assert sock.ip not in n.peers.peer_opinion_dict, "a banned peer's height stayed in consensus"


def test_inbound_ban_by_other_thread_removes_consensus_opinion(monkeypatch):
    n, _db = _make_node(monkeypatch)
    sock = _Sock()

    def ban_then_cmd():
        n.peers.banlist.append(sock.ip)       # banned concurrently (e.g. by its outbound connection)
        return "getversion"

    script = _Script(["blockheight", 1500, ban_then_cmd])
    _run_inbound(monkeypatch, script, sock)
    assert sock.ip not in n.peers.peer_opinion_dict


def test_inbound_plugin_banned_peer_is_not_served(monkeypatch):
    n, _db = _make_node(monkeypatch)
    sock = _Sock("198.51.100.9")
    monkeypatch.setattr(_Plugins, "ban", {sock.ip})
    script = _Script(["getversion"])
    _run_inbound(monkeypatch, script, sock)
    assert sock.closed
    assert script.sent == [], "a plugin-banned peer was served"
    assert sock.ip not in n.peers._inbound_candidates


@pytest.mark.parametrize("cmd,args", [
    ("listlim", [10 ** 9]),
    ("listlimjson", [10 ** 9]),
    ("addlistlim", ["addr", 10 ** 9]),
    ("addlistlimjson", ["addr", 10 ** 9]),
])
def test_inbound_list_limits_are_capped(monkeypatch, cmd, args):
    n, db = _make_node(monkeypatch)
    script = _Script([cmd] + args)
    _run_inbound(monkeypatch, script, _Sock())
    assert db.limits and db.limits[0] <= node_mod.LIST_LIMIT_MAX
    assert script.sent == [[]]


def test_inbound_small_list_limit_unchanged(monkeypatch):
    n, db = _make_node(monkeypatch)
    _run_inbound(monkeypatch, _Script(["addlistlim", "addr", 25]), _Sock())
    assert db.limits == [25]


def test_worker_loop_exit_on_ban_cleans_up(monkeypatch):
    n, _db = _make_node(monkeypatch)
    host, port = "203.0.113.20", 5658
    sock = _Sock(host)
    monkeypatch.setattr(worker_mod, "socks", types.SimpleNamespace(socksocket=lambda: sock, PROXY_TYPE_SOCKS5=2))

    def ban_then_noop():
        n.peers.banlist.append(host)          # banned by another thread mid-session
        return "hyperlane"

    # handshake: version ok, getversion; then one sync round (peer at 1500 > ours) to register an opinion
    script = _Script(["ok", "mainnet0021", "sync", 1500, ban_then_noop])
    monkeypatch.setattr(worker_mod, "receive", script.receive)
    monkeypatch.setattr(worker_mod, "send", script.send)
    worker_mod.worker(host, port, n)
    assert f"{host}:{port}" not in n.peers.connection_pool, "stale outbound pool entry after ban"
    assert host not in n.peers.peer_opinion_dict
    assert sock.closed


@pytest.mark.parametrize("raw", [0, -1])
def test_inbound_nonpositive_list_limit_is_not_unlimited(monkeypatch, raw):
    # DbHandler.address_rows treats a falsy limit as "no limit"; 0/-1 must not bypass the cap
    n, db = _make_node(monkeypatch)
    _run_inbound(monkeypatch, _Script(["addlistlim", "addr", raw]), _Sock())
    assert db.limits and 1 <= db.limits[0] <= node_mod.LIST_LIMIT_MAX
