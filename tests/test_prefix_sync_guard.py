"""The trusted (assume-valid) prefix skips proof-of-work, so a syncing node could be fed free garbage up to
the first checkpoint and then halt there for good. Guarded by: a source gate (the peer must know the next
checkpoint block), and on a mismatch a ban plus a MEASURED rollback instead of a permanent halt.

Hermetic: python3 -m pytest tests/test_prefix_sync_guard.py
"""
import threading
import types

import pytest

import chain_ops
import fork_resolution as fr
import validation_exceptions as ve

CP = 100


class _Peers:
    def __init__(self):
        self.warned, self.penalized = [], []

    def warning(self, sdef, ip, msg, n):
        self.warned.append(ip)

    def penalize(self, ip, points, reason=""):
        self.penalized.append((ip, points))

    def is_banned(self, ip):
        return any(i == ip for i, _ in self.penalized)


def _node(tip=50, **kw):
    log = types.SimpleNamespace(lines=[])
    log.warning = log.info = log.error = log.lines.append
    n = types.SimpleNamespace(is_mainnet=False, is_regnet=True, is_testnet=False, checkpoints={CP: "cp"},
                              assume_valid_height=CP, last_block=tip, last_block_hash="x%d" % tip, port=1,
                              peers=_Peers(), logger=types.SimpleNamespace(app_log=log), IS_STOPPING=False,
                              fork_lock=threading.Lock(), db_lock=threading.Lock(), tor=False)
    n.__dict__.update(kw)
    return n


@pytest.fixture
def net(monkeypatch):
    """Peers as {ip: chain}, chain = {height: hash}; a None chain is dead."""
    chains, dials = {}, []

    class Link:
        def __init__(self, host, port, proxy=None):
            dials.append(host)
            self.chain = chains.get(host)
            self.alive = self.chain is not None

        def knows(self, height, block_hash):
            return self.chain.get(height) == block_hash

        def close(self):
            pass
    monkeypatch.setattr(fr, "PeerLink", Link)
    monkeypatch.setattr(fr, "candidate_peers", lambda node, first_ip=None, min_height=0, limit=8:
                        [(ip, 1) for ip in ([first_ip] if first_ip else list(chains))][:limit])
    monkeypatch.setattr(fr, "invalidate", lambda node: None)
    return types.SimpleNamespace(chains=chains, dials=dials)


def _chain(split, tip=200):
    """Canonical at every height; ours (``x``) up to ``split``."""
    c = {h: ("x%d" % h if h <= split else "c%d" % h) for h in range(1, tip + 1)}
    c[CP] = "cp"
    return c


# ---- the source gate -----------------------------------------------------------------------------
def test_gate_is_inert_outside_the_trusted_prefix(net):
    assert chain_ops.prefix_source_ok(_node(tip=CP), "p", 200, 1) is True
    assert chain_ops.prefix_source_ok(_node(checkpoints={}), "p", 200, 1) is True
    assert chain_ops.prefix_source_ok(_node(assume_valid_height=0), "p", 200, 1) is True
    assert net.dials == []


def test_gate_is_tri_state_and_cached(net):
    net.chains.update(good=_chain(50), evil={1: "x1"}, dead=None)
    node = _node()
    for _ in range(3):
        assert chain_ops.prefix_source_ok(node, "good", 200, 1) is True
        assert chain_ops.prefix_source_ok(node, "evil", 200) is False
        assert chain_ops.prefix_source_ok(node, "dead", 200, 1) is False
    assert sorted(net.dials) == ["dead", "evil", "good"]          # one probe each
    assert node.peers.warned == ["evil"]                          # silence is no strike


def test_a_peer_still_below_the_checkpoint_is_not_struck(net):
    net.chains["young"] = {1: "x1"}
    node = _node()
    assert chain_ops.prefix_source_ok(node, "young", CP - 1, 1) is False
    assert node.peers.warned == []


# ---- the mismatch --------------------------------------------------------------------------------
def test_mismatch_rejects_bans_and_starts_recovery(monkeypatch):
    started = []
    monkeypatch.setattr(chain_ops, "start_prefix_recovery", started.append)
    node = _node(tip=CP - 1)
    assert ve.check_checkpoint(node, CP, "cp", "p") is True
    assert ve.check_checkpoint(node, CP - 1, "whatever", "p") is False
    assert not started and not node.peers.penalized
    with pytest.raises(ValueError, match="MISMATCH"):
        ve.check_checkpoint(node, CP, "bad", "p")
    assert started == [node] and node.peers.is_banned("p")


@pytest.fixture
def recovery(monkeypatch, net):
    def make(tip=CP - 1, **kw):
        node = _node(tip=tip, **kw)

        def roll(n, db_handler, height):
            assert n.db_lock.locked()
            n.last_block, n.last_block_hash = height, "x%d" % height
        monkeypatch.setattr(chain_ops, "_roll_to_locked", roll)
        monkeypatch.setattr(chain_ops, "_our_hash_at_factory", lambda db: lambda h: "x%d" % h)
        monkeypatch.setattr(chain_ops.essentials, "checkpoint_set", lambda n: None)
        return node
    return make


def test_recovery_rolls_back_to_the_measured_ancestor(net, recovery):
    net.chains.update(a=_chain(37), b=_chain(37), short={1: "x1"})
    node = recovery()
    assert chain_ops.recover_prefix(node, None) is True
    assert node.last_block == 37
    assert not node.db_lock.locked() and not node.fork_lock.locked()


def test_one_fake_checkpoint_block_costs_an_honest_prefix_nothing(net, recovery):
    net.chains.update(a=_chain(CP - 1), b=_chain(CP - 1), liar=_chain(1))
    node = recovery()
    assert chain_ops.recover_prefix(node, None) is True and node.last_block == CP - 1


def test_recovery_never_goes_below_a_passed_checkpoint(net, recovery):
    cps = {40: "x40", CP: "cp"}
    net.chains.update(a=_chain(20), b=_chain(20))
    node = recovery(checkpoints=cps)
    chain_ops.recover_prefix(node, None)
    assert node.last_block == 40


def test_recovery_waits_when_nobody_answers(net, recovery):
    net.chains.update(dead=None, banned=_chain(5))
    node = recovery()
    node.peers.penalized.append(("banned", 1))
    assert chain_ops.recover_prefix(node, None) is False and node.last_block == CP - 1
    assert not node.fork_lock.locked()


def test_recovery_loop_retries_until_settled(monkeypatch):
    outcomes = [False, RuntimeError("x"), True]

    def one(node, db):
        r = outcomes.pop(0)
        if isinstance(r, Exception):
            raise r
        return r
    monkeypatch.setattr(chain_ops, "recover_prefix", one)
    monkeypatch.setattr(chain_ops, "PREFIX_RETRY_S", 0)
    monkeypatch.setattr("dbhandler.DbHandler.for_node", staticmethod(lambda node: None))
    node = _node()
    t = chain_ops.start_prefix_recovery(node)
    t.join(5)
    assert not t.is_alive() and outcomes == []
