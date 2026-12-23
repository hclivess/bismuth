"""
The work client shared by the external miners (pool/poolclient.py), the CPU pool miner and the CUDA miner's host
code: against the real pool HTTP handler and tests/_fake_node.py, with stand-in GPU code (regnet anneal, no 1 GB
file, no GPU).
"""
import importlib.util
import os
import queue
import random
import sys
import threading
import time
import types
from http.server import ThreadingHTTPServer

import pytest

from _fake_node import FakeNode, mempool_row
from test_pool_jobs import attach
from test_pool_share_validation import MINER, pool  # noqa: F401  (fixture)
import mining_heavy3 as mh
import poolclient
from poolclient import Miner, PoolClient, SoloClient, Work

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ADDR = "c" * 56
FORKS = pytest.mark.parametrize("fork_height", [None, 1], ids=["pre", "post"])


@pytest.fixture()
def full_map(pool, monkeypatch):
    """The mainnet anneal, over a small random map."""
    data = random.Random(7).randbytes(1 << 20)
    for k, v in dict(MMAP=data, RND_LEN=1 << 18, heavy=True, is_regnet=False).items():
        monkeypatch.setattr(mh, k, v)


def _load(name, *path):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, *path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def sign(ts, addr, rcpt, amount, op, openfield):
    return (str(ts), addr, rcpt, "0.00000000", "S" * 684, "pub", str(op), openfield)


def nonces(work, need=None, count=1):
    """Nonces of at least ``need`` difficulty (default: a block)."""
    need = work.netdiff if need is None else need
    out = []
    for i in range(100000):
        n = work.cb_prefix + "%xa" % i
        if poolclient.share_diff(work, n) >= need:
            out.append(n)
            if len(out) == count:
                return out


class Backend:
    """A GPU that finds what the test puts in ``found``."""
    def __init__(self):
        self.updates, self.found = [], []

    def update(self, work):
        self.updates.append(work)

    def candidates(self, timeout):
        found, self.found = self.found, []
        return found

    def hashes(self):
        return 0


@pytest.fixture()
def pool_server(pool, monkeypatch):
    """start(**FakeNode args) -> (node, client) with the pool's real HTTP handler in between."""
    servers = []

    def start(**kw):
        node = attach(pool, monkeypatch, **kw)
        pool.refresh()
        srv = ThreadingHTTPServer(("127.0.0.1", 0), pool._make_pool_handler())
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        servers.append(srv)
        return node, PoolClient("127.0.0.1", srv.server_address[1], MINER, "rig")
    yield start
    for s in servers:
        s.shutdown()


@pytest.fixture()
def solo(pool):  # noqa: F811  (the pool fixture switches Heavy3 to the regnet anneal)
    servers = []

    def start(signer=sign, signal="", **kw):
        node = FakeNode(**kw)
        srv, port = node.serve()
        servers.append(srv)
        return node, SoloClient("127.0.0.1", port, ADDR, signer, signal=signal)
    yield start
    for s in servers:
        s.shutdown()


# --- parsing ---------------------------------------------------------------------------------------------------
GOOD = {"blockhash": "ab" * 28, "diff": 50, "netdiff": 60, "pool_address": ADDR, "cb_prefix": "hf2", "new_pow": False}


@pytest.mark.parametrize("bad", ["", "ab" * 27, "AB" * 28, "zz" * 32, "ab" * 28 + "\n"])
def test_malformed_work_is_refused(bad):
    assert poolclient.parse_work(GOOD).cb_prefix == "hf2"
    with pytest.raises(ValueError):
        poolclient.parse_work(dict(GOOD, blockhash=bad))


def test_prefilter_is_necessary_and_no_stricter(full_map):
    for new_pow, n in ((False, 56), (True, 64)):
        for diff in (8, 12, 16):
            bh = "%0*x" % (n, 3 ** 150 % 16 ** n)
            work = Work(bh, diff, 60, ADDR, "", new_pow, "7e" * 32 if new_pow else bh, 0)
            for nonce in nonces(work, count=2, need=diff):
                annealed = _annealed(work, nonce)
                assert poolclient.prefilter(work) in annealed
    assert poolclient.prefilter(work._replace(diff=200), 16) == work.prev_hash[:16]


def _annealed(work, nonce):
    import hashlib
    data = (work.address + nonce + work.blockhash).encode()
    raw = hashlib.blake2b(data, digest_size=28).digest() if work.new_pow else hashlib.sha224(data).digest()
    return mh.anneal3(mh.MMAP, int.from_bytes(raw, "big"))


def test_tor_is_never_silently_skipped(monkeypatch):
    calls = []

    def refuse(dest, *a, **kw):
        calls.append((dest, kw["proxy_addr"], kw["proxy_port"]))
        raise OSError("no proxy")
    monkeypatch.setitem(sys.modules, "socks", types.SimpleNamespace(create_connection=refuse, SOCKS5=2))
    with pytest.raises(OSError):
        PoolClient("pool.example", 8525, MINER, "x", tor=True).get_work()
    assert calls == [(("pool.example", 8525), "127.0.0.1", 9050)]
    assert not PoolClient("127.0.0.1", 8525, MINER, "x", tor=True).http.tor
    monkeypatch.setitem(sys.modules, "socks", None)             # PySocks not installed
    with pytest.raises(ImportError):
        PoolClient("pool.example", 8525, MINER, "x", tor=True)


# --- pool ------------------------------------------------------------------------------------------------------
@FORKS
def test_pool_share_becomes_a_block(pool_server, fork_height):
    node, client = pool_server(fork_height=fork_height, diff=8)
    node.mempool = [mempool_row(1)]
    miner, gpu = Miner(client, Backend()), None
    gpu = miner.backend
    assert miner.refresh() and not miner.refresh() and len(gpu.updates) == 1
    work = gpu.updates[0]
    assert work.new_pow is bool(fork_height) and work.address != MINER
    gpu.found = [(work.blockhash, nonces(work)[0])]
    miner.step(0)
    assert miner.accepted == 1 and len(node.accepted) == 1 and miner._wake.is_set()


def test_duplicate_weak_and_unknown_candidates_are_not_sent(full_map):
    work, sent = Work("5a" * 32, 16, 60, ADDR, "", True, "7e" * 32, 1), []
    miner = Miner(types.SimpleNamespace(get_work=lambda: work, submit=lambda w, n, d, **kw: sent.append(n) or
                                        {"accepted": True}), Backend())
    miner.refresh()
    good = nonces(work, need=work.diff)[0]
    weak = next(n for n in ("%xa" % i for i in range(1000)) if poolclient.share_diff(work, n) < work.diff)
    miner.backend.found = [(work.blockhash, good), (work.blockhash, good), (work.blockhash, weak), ("0" * 64, good)]
    miner.step(0)
    assert sent == [good] and miner.accepted == 1


def test_older_jobs_count_until_the_tip_moves(solo):
    node, client = solo(fork_height=1, diff=8)
    miner = Miner(client, Backend())
    miner.refresh()
    first = miner.work
    client._built = -1e9                                        # due for a rebuild, with another transaction
    node.mempool = [mempool_row(1)]
    assert miner.refresh() and miner.work.blockhash != first.blockhash
    a, b = nonces(first, count=2)
    assert miner.handle(first.blockhash, a)["accepted"] and len(node.accepted[0]) == 1
    miner.refresh()                                             # the tip has moved
    assert miner.work.prev_hash == node.tip_hash and miner.handle(first.blockhash, b) is None


def test_an_error_does_not_lose_a_candidate(pool_server, monkeypatch):
    node, client = pool_server(fork_height=1, diff=8)
    miner = Miner(client, Backend())
    miner.refresh()
    a, b = nonces(miner.work, count=2)
    seen = []

    def submit(w, n, d, **kw):
        seen.append(n)
        if n == a:
            raise OSError("connection reset")
        return {"accepted": True}
    client.submit = submit
    miner.backend.found = [(miner.work.blockhash, a), (miner.work.blockhash, b)]
    miner.step(0)
    assert seen == [a, b] and miner.accepted == 1
    miner.step(0)
    assert seen == [a, b]                                       # not at once
    clock = time.monotonic() + poolclient.POLL + 1
    monkeypatch.setattr(poolclient.time, "monotonic", lambda: clock)
    client.submit = lambda w, n, d, **kw: seen.append(n) or {"accepted": True}
    miner.step(0)
    miner.step(0)
    assert seen == [a, b, a] and miner.accepted == 2


def test_a_backend_that_refuses_a_job_is_given_it_again(full_map):
    work, backend = Work("5a" * 32, 16, 60, ADDR, "", True, "7e" * 32, 1), Backend()
    miner = Miner(types.SimpleNamespace(get_work=lambda: work), backend)
    monkey, backend.update = backend.update, lambda w: 1 / 0
    with pytest.raises(ZeroDivisionError):
        miner.refresh()
    backend.update = monkey
    assert miner.refresh() and backend.updates == [work]


def test_a_lost_reply_is_sent_again(monkeypatch):
    monkeypatch.setattr(poolclient.time, "sleep", lambda s: None)
    client, tries = PoolClient("127.0.0.1", 1, MINER, "x"), []

    def request(*a):
        tries.append(a)
        if len(tries) < 3:
            raise ConnectionResetError
        return {"accepted": True}
    client.http.request = request
    assert client.submit(poolclient.parse_work(GOOD), "aa", 50) == {"accepted": True} and len(tries) == 3


# --- solo -----------------------------------------------------------------------------------------------------
@FORKS
def test_solo_blocks_are_accepted_and_the_tip_followed(solo, fork_height):
    node, client = solo(fork_height=fork_height, diff=8, signal="hf2")
    node.mempool = [mempool_row(1), mempool_row(2)]
    for height in (11, 12):
        work = client.get_work()
        assert work.height == height and work.new_pow is bool(fork_height)
        assert client.submit(work, nonces(work)[0], 8)["accepted"]
        node.mempool = []
    assert [len(b) for b in node.accepted] == [3, 1]
    coinbase = node.accepted[0][-1]
    assert coinbase[5] == "hf2" if fork_height else coinbase[7].startswith("hf2")


def test_solo_uses_the_emergency_drop(solo, monkeypatch):
    node, client = solo(fork_height=1, diff=100.7)
    now = float(node.tip_txs[-1]["timestamp"]) + 1000
    monkeypatch.setattr(poolclient.time, "time", lambda: now)
    assert client.get_work().netdiff == 64


def test_solo_crosses_the_fork(solo):
    node, client = solo(fork_height=12, diff=8)
    for new_pow in (False, True):
        work = client.get_work()
        assert work.new_pow is new_pow and client.submit(work, nonces(work)[0], 8)["accepted"]


def test_solo_refused_block_falls_back_to_a_bare_template(solo):
    node, client = solo(fork_height=1, diff=8)
    node.mempool = [mempool_row(1, openfield="poison")]
    work = client.get_work()
    assert not client.submit(work, nonces(work)[0], 8)["accepted"]
    again = client.get_work()
    assert again.blockhash != work.blockhash and client.submit(again, nonces(again)[0], 8)["accepted"]
    assert len(node.accepted[0]) == 1
    assert client.submit(work, "aa", 8) == {"accepted": False, "reason": "stale job"}


def test_solo_waits_while_the_fork_state_is_unknown_and_needs_a_key_before_the_fork(solo):
    node, client = solo(signer=None, fork_height=1, diff=8)
    node.computing = True
    with pytest.raises(ValueError, match="fork state"):
        client.get_work()
    node.computing = False
    work = client.get_work()                                    # post-fork no key is needed
    assert client.submit(work, nonces(work)[0], 8)["accepted"]
    node, client = solo(signer=None, diff=8)
    with pytest.raises(ValueError, match="wallet"):
        client.get_work()


# --- the CPU pool miner -----------------------------------------------------------------------------------------
@FORKS
def test_cpu_miner_mines_for_the_pool(pool_server, pool, full_map, monkeypatch, fork_height):
    node, client = pool_server(fork_height=fork_height, diff=20)
    monkeypatch.setattr(pool, "mdiff", 20)
    pool.refresh(force=True)
    cpu = _load("cpu_optihash", "pool", "optihash", "optihash.py")
    for k, v in dict(port=client.http.port, mining_ip_conf="127.0.0.1", self_address=MINER, nonce_time=20,
                     hashcount=100, tor_conf=0).items():
        monkeypatch.setattr(cpu, k, v)
    stop, hq = threading.Event(), queue.Queue()
    work = client.get_work()
    t = threading.Thread(target=cpu.miner, args=("1", work, hq, 1, 0, stop), daemon=True)
    t.start()
    threading.Thread(target=lambda: (pool._wake.wait(30), pool.refresh()), daemon=True).start()   # pool.worker
    cpu._wait(client, work, 20, stop)                           # returns as soon as the tip has moved
    assert stop.is_set() and node.accepted
    t.join(5)
    assert not t.is_alive() and hq.get(timeout=1) >= 0


def test_cpu_miner_rounds_are_short():
    """A long nonce_time would keep the miner on an old tip."""
    src = open(os.path.join(ROOT, "pool", "optihash", "optihash.py")).read()
    assert "nonce_time = max(1, min(int(" in src and ", 60))" in src


# --- the CUDA miner's host code ---------------------------------------------------------------------------------
class FakeBis:
    """bis.BisCuda, finding nonces with the Python functions."""
    def __init__(self):
        self.job = None

    def Update(self, address, blockhash, condition, new_pow=False, cb_prefix=""):
        assert len(address) == 56 and type(new_pow) is bool and (new_pow or blockhash.startswith(condition))
        # 8 bits per character: this GPU only knows the condition, not the whole previous hash
        self.job = Work(blockhash, 4 * len(condition), 4 * len(condition), address, cb_prefix, new_pow, condition, 0)

    def ValidNoncesGet(self):
        return "".join("%s %s\n" % (n, self.job.blockhash) for n in nonces(self.job, count=2)) if self.job else ""

    def GetNumerOfHashesSinceLastCall(self):
        return 5


@pytest.fixture()
def cuda(monkeypatch):
    monkeypatch.syspath_prepend(os.path.join(ROOT, "gpuminer"))
    return _load("cuda_optihash", "gpuminer", "optihash.py")


@FORKS
def test_cuda_host_mines_for_the_pool(cuda, pool_server, fork_height):
    node, client = pool_server(fork_height=fork_height, diff=8)
    miner = Miner(client, cuda.CudaBackend(FakeBis()))
    assert miner.backend.candidates(0) == []
    miner.refresh()
    miner.step(0)
    assert miner.accepted >= 1 and node.accepted and miner.backend.hashes() == 5


def test_cuda_settings(cuda, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    cfg = {"mining_ip": "127.0.0.1", "port": "8525", "miner_address": MINER, "miner_name": "rig", "tor": 0}
    client = cuda.make_client(cfg)
    assert isinstance(client, PoolClient) and client.http.port == 8525 and client.miner_address == MINER
    client = cuda.make_client(dict(cfg, solo=1))
    assert isinstance(client, SoloClient) and client.http.port == 5659 and client.address == MINER
    assert client.signal == "" and client.sign is None
    (tmp_path / "wallet.der").write_text("x")
    monkeypatch.setattr(poolclient, "load_signer", lambda w: (ADDR, sign))
    client = cuda.make_client(dict(cfg, solo=1, node_port=1234, fork_signal=1))
    assert (client.address, client.sign, client.signal, client.http.port) == (ADDR, sign, "hf2", 1234)


def test_load_signer_makes_a_valid_coinbase(tmp_path, monkeypatch):
    """A throwaway wallet: the pre-fork coinbase it signs is one the node would verify."""
    import base64
    from Cryptodome.Hash import SHA
    from Cryptodome.PublicKey import RSA
    from Cryptodome.Signature import PKCS1_v1_5
    wallet = str(tmp_path / "wallet.der")
    monkeypatch.chdir(tmp_path)
    _make_wallet(wallet)
    address, signer = poolclient.load_signer(wallet)
    tx = signer("1700000001.00", address, address, 0, "0", "abc")
    signed = str((tx[0], tx[1], tx[2], tx[3], tx[6], tx[7])).encode("utf-8")
    key = RSA.importKey(base64.b64decode(tx[5]))
    assert PKCS1_v1_5.new(key).verify(SHA.new(signed), base64.b64decode(tx[4]))


def _make_wallet(path):
    import hashlib
    import json
    from Cryptodome.PublicKey import RSA
    key = RSA.generate(1024)
    pub = key.publickey().exportKey().decode()
    with open(path, "w") as f:
        json.dump({"Private Key": key.exportKey().decode(), "Public Key": pub,
                   "Address": hashlib.sha224(pub.encode()).hexdigest()}, f)
