"""Review-2 (P2P networking) regression tests for the Peers manager.

HERMETIC: no node subprocess, no real sockets (probes are stubbed), peer files live in tmp_path.

  * ban reset: Peers.banlist aliased config.banlist, so every ban mutated the config list and the
    "resetting banlist" recovery (`banlist[:] = config.banlist`) was a no-op — a banned peer stayed
    banned until restart.
  * allowed: is_allowed did a SUBSTRING test against the comma-separated `allowed` string, so
    2.168.0.1 was granted privileged commands when 192.168.0.10 was allowed.
  * peersync: a peer list that arrives as a JSON array/number (receive() returns parsed JSON) raised
    TypeError/AttributeError out of peersync and dropped the sync connection.
  * peersync: the number of gossiped peers probed per message was unbounded (a peer could make us dial
    an arbitrary number of ip:ports and pin the worker thread for hours).
"""
import json
import threading
import types

import peers_storage
import peershandler


class _Log:
    def info(self, *a, **k):
        pass

    def warning(self, *a, **k):
        pass


def _config(**over):
    cfg = dict(banlist=["127.1.2.3"], whitelist=["127.0.0.1"], ban_threshold=30, accept_peers=True,
               regnet=False, testnet=False, version="mainnet0021", version_allow=["mainnet0021"],
               port="5658", node_ip="127.0.0.1", allowed="127.0.0.1,192.168.0.10",
               nodes_ban_reset=5, thread_limit=24)
    cfg.update(over)
    return types.SimpleNamespace(**cfg)


def _peers(**over):
    node = types.SimpleNamespace(IS_STOPPING=False, tor_manager=None)
    return peershandler.Peers(_Log(), config=_config(**over), node=node)


def test_ban_does_not_mutate_config_banlist():
    p = _peers(ban_threshold=2)
    assert p.warning(None, "9.9.9.9", "test", 2) is True
    assert p.is_banned("9.9.9.9")
    assert p.config.banlist == ["127.1.2.3"], "a runtime ban leaked into the configured banlist"


def test_client_loop_ban_reset_actually_unbans(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    p = _peers(ban_threshold=2)
    monkeypatch.setattr(peershandler.Peers, "peers_test", lambda *a, **k: None)
    p.startup_time -= 100                       # past the 15s reset grace; pool is empty (< nodes_ban_reset)
    p.warning(None, "9.9.9.9", "test", 2)
    assert p.is_banned("9.9.9.9")
    p.client_loop(p.node, this_target=lambda *a: None)
    assert not p.is_banned("9.9.9.9"), "banlist reset was a no-op"
    assert p.is_banned("127.1.2.3"), "the configured ban must survive the reset"


def test_is_allowed_is_not_a_substring_match():
    p = _peers(allowed="127.0.0.1,192.168.0.10")
    assert p.is_allowed("192.168.0.10", "keygen")
    assert p.is_allowed("127.0.0.1", "keygen")
    for impostor in ("2.168.0.1", "92.168.0.10", "27.0.0.1", "7.0.0.1"):
        assert not p.is_allowed(impostor, "keygen"), impostor


def test_is_allowed_any_still_works():
    p = _peers(allowed="127.0.0.1, any")
    assert p.is_allowed("8.8.8.8", "addlist")
    assert p.is_allowed("127.0.0.1", "keygen") and not p.is_allowed("8.8.8.8", "keygen")     # a private key
    p = _peers(allowed=["127.0.0.1", "any"])     # a TOML list form
    assert p.is_allowed("8.8.8.8", "addlist")
    p = _peers(allowed=["127.0.0.1"])
    assert not p.is_allowed("27.0.0.1", "keygen")


def test_peersync_ignores_non_string_non_dict_payload():
    p = _peers()
    for bad in (["10.0.0.5", "5658"], 5, None, 1.5):
        assert p.peersync(bad) == 0, bad


def test_peersync_bounds_the_number_of_probes(monkeypatch):
    p = _peers()
    probed = []
    lock = threading.Lock()

    def fake_probe(self, ip, port, strict):
        with lock:
            probed.append(ip)
        return False

    monkeypatch.setattr(peers_storage.PeersStorageMixin, "_probe_peer", fake_probe)
    flood = {f"10.{i // 65536}.{(i // 256) % 256}.{i % 256}": "5658" for i in range(5000)}
    assert p.peersync(json.dumps(flood)) == 0
    assert 0 < len(probed) <= peers_storage.PEERSYNC_PROBE_MAX
