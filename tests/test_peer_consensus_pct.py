"""consensus_percentage is the share of peer opinions backing the consensus height, whoever reported last."""
import types

import peershandler


class _Log:
    def info(self, *a, **k):
        pass
    warning = error = info


def _peers():
    cfg = types.SimpleNamespace(banlist=[], whitelist=["127.0.0.1"], ban_threshold=30, accept_peers=True, regnet=False,
                                testnet=False, version="mainnet0021", version_allow=["mainnet0021"], port="5658",
                                node_ip="127.0.0.1", allowed="any", nodes_ban_reset=5, thread_limit=64)
    return peershandler.Peers(_Log(), config=cfg, node=types.SimpleNamespace())


def test_percentage_ignores_who_reported_last():
    p = _peers()
    for ip, h in (("1.1.1.1", 100), ("2.2.2.2", 100), ("3.3.3.3", 100), ("4.4.4.4", 90)):
        p.consensus_add(ip, h, None, 100)
    assert p.consensus == 100 and p.consensus_percentage == 75      # was 25: the last reporter's own share


def test_removal_recomputes_and_empties():
    p = _peers()
    p.consensus_add("1.1.1.1", 100, None, 100)
    p.consensus_add("2.2.2.2", 90, None, 100)
    p.consensus_add("3.3.3.3", 100, None, 100)
    p.consensus_remove("2.2.2.2")
    assert (p.consensus, p.consensus_percentage) == (100, 100)
    p.consensus_remove("1.1.1.1")
    p.consensus_remove("3.3.3.3")
    assert (p.consensus, p.consensus_percentage) == (None, 0)


def test_height_above_consensus_is_not_punished():
    p = _peers()
    for i in range(5):
        p.consensus_add(f"1.1.1.{i}", 100, None, 100)
    for _ in range(50):
        p.consensus_add("9.9.9.9", 5000, None, 100)
    assert not p.is_banned("9.9.9.9")
    assert p.reputation("9.9.9.9") >= 0
    assert p.consensus == 100 and p.consensus_max == 5000
