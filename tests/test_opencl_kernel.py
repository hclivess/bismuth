"""
The OpenCL miner without a GPU or pyopencl: kernels/heavy3.cl compiled as C and compared with
mining_heavy3.diffme_heavy3 (both inner hashes, 56- and 64-character block hashes), and the host code
(gpuminer/opencl_alt/clminer.py, miner.py) driving that same kernel through a stand-in pyopencl. This proves the
arithmetic, the argument layout and the host logic; not a vendor's OpenCL compiler or a GPU's speed.
(gpuminer/opencl_alt/tests/ runs the kernel on a real OpenCL runtime such as pocl where one is installed.)
"""
import ctypes
import hashlib
import importlib.util
import os
import random
import shutil
import subprocess
import sys
import types

import numpy as np
import pytest

from _fake_node import FakeNode
from _pow_patterns import draw_hash, off_boundary
import mining_heavy3 as mh

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.append(os.path.join(ROOT, "pool"))
import poolclient  # noqa: E402

OCL = os.path.join(ROOT, "gpuminer", "opencl_alt")
CC = shutil.which("gcc") or shutil.which("clang")
pytestmark = pytest.mark.skipif(CC is None, reason="no C compiler")

MAP_SIZE = 1 << 20
CASES = [(np_, n) for np_ in (False, True) for n in (56, 64)]
IDS = ["%s-%d" % ("blake2b" if p else "sha224", n) for p, n in CASES]
ADDR = "c" * 56

SHIM = '''
#include <stddef.h>
typedef unsigned char uchar; typedef unsigned int uint; typedef unsigned long ulong;
#define __kernel
#define __global
#define __constant const
static __thread size_t shim_gid;
static size_t get_global_id(uint d) { (void)d; return shim_gid; }
static uint atomic_inc(volatile uint *p) { return __sync_fetch_and_add(p, 1); }
'''
RUN = '''
void run_mine(size_t n, const uchar *a, uint b, const uchar *c, uint d, ulong e, uint f, const uchar *g, uint h,
              const uchar *i, uint j, uint k, uint l, uint m, volatile uint *o, ulong *p, uint *q, uint r) {
    for (shim_gid = 0; shim_gid < n; shim_gid++) mine_heavy3(a, b, c, d, e, f, g, h, i, j, k, l, m, o, p, q, r);
}
'''


@pytest.fixture(scope="module")
def run_mine(tmp_path_factory):
    d = tmp_path_factory.mktemp("ocl")
    (d / "k.c").write_text(SHIM + open(os.path.join(OCL, "kernels", "heavy3.cl")).read() + RUN)
    subprocess.run([CC, "-std=gnu99", "-O2", "-Wall", "-Wextra", "-Werror", "-Wno-sign-compare", "-shared", "-fPIC",
                    str(d / "k.c"), "-o", str(d / "k.so")], check=True)
    f = ctypes.CDLL(str(d / "k.so")).run_mine
    P, U, L = ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint64
    f.argtypes, f.restype = [ctypes.c_size_t, P, U, P, U, L, U, P, U, P, U, U, U, U, P, P, P, U], None
    return f


@pytest.fixture()
def fake_map(monkeypatch):
    data = random.Random(7).randbytes(MAP_SIZE)
    for k, v in dict(MMAP=data, RND_LEN=MAP_SIZE // 4, heavy=True, is_regnet=False).items():
        monkeypatch.setattr(mh, k, v)
    return data


def _ptr(a):
    return a.ctypes.data


# --- a pyopencl whose only device runs the compiled kernel ---------------------------------------------------
class _Device:
    def __init__(self, name="cpu", alloc=1 << 40):
        self.name, self.max_mem_alloc_size, self.max_work_group_size = name, alloc, 4


def fake_pyopencl(run_mine, devices):
    cl = types.ModuleType("pyopencl")

    class Buffer:
        def __init__(self, ctx, flags, size=0, hostbuf=None):
            self.a = np.zeros(size, np.uint8) if hostbuf is None else \
                np.frombuffer(memoryview(hostbuf).tobytes(), np.uint8)

    class Kernel:
        def __init__(self, prog, name):
            assert name == "mine_heavy3"

        def __call__(self, queue, gsize, lsize, *args):
            types_ = [Buffer, np.uint32, Buffer, np.uint32, np.uint64, np.uint32, Buffer, np.uint32, Buffer] + \
                [np.uint32] * 4 + [Buffer] * 3 + [np.uint32]
            assert [type(a) for a in args] == types_      # OpenCL takes scalars by exact width
            run_mine(gsize[0], *[_ptr(a.a) if isinstance(a, Buffer) else int(a) for a in args])

    def enqueue_copy(queue, dst, src):
        if isinstance(dst, Buffer):
            dst.a[:] = np.frombuffer(src.tobytes(), np.uint8)
        else:
            dst.view(np.uint8)[:] = src.a[:dst.nbytes]

    cl.Buffer, cl.Kernel, cl.enqueue_copy = Buffer, Kernel, enqueue_copy
    cl.mem_flags = types.SimpleNamespace(READ_ONLY=1, READ_WRITE=2, COPY_HOST_PTR=4)
    cl.device_type = types.SimpleNamespace(GPU=4)
    cl.context_properties = types.SimpleNamespace(PLATFORM=1)
    cl.Context = lambda **kw: "ctx"
    cl.CommandQueue = lambda ctx, dev: "queue"
    cl.Program = lambda ctx, src: types.SimpleNamespace(build=lambda: "program")

    def no_gpu(device_type):
        raise RuntimeError("CL_DEVICE_NOT_FOUND")
    cl.get_platforms = lambda: [types.SimpleNamespace(get_devices=no_gpu),
                                types.SimpleNamespace(get_devices=lambda device_type: devices)]
    return cl


def _load(name, monkeypatch=None, cl=None):
    if cl:
        monkeypatch.setitem(sys.modules, "pyopencl", cl)
    spec = importlib.util.spec_from_file_location("ocl_" + name, os.path.join(OCL, name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def clminer(run_mine, fake_map, monkeypatch):
    return _load("clminer", monkeypatch, fake_pyopencl(run_mine, [_Device("a"), _Device("b")]))


def _config(**kw):
    return types.SimpleNamespace(**dict(dict(opencl_disable_device_conf=[], opencl_hash_count_conf=16,
                                             opencl_thread_multiplier_conf=2), **kw))


def _work(rnd, new_pow, hash_len, diff, cb_prefix=""):
    prev = draw_hash(rnd, hash_len)
    bh = "%0*x" % (hash_len, rnd.getrandbits(4 * hash_len)) if new_pow else prev
    return poolclient.Work(bh, diff, 60, ADDR, cb_prefix, new_pow, prev, 1)


def _annealed(work, nonce):
    data = (work.address + nonce + work.blockhash).encode()
    raw = hashlib.blake2b(data, digest_size=28).digest() if work.new_pow else hashlib.sha224(data).digest()
    return mh.anneal3(mh.MMAP, int.from_bytes(raw, "big"))


# --- the kernel ------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("new_pow,hash_len", CASES, ids=IDS)
@pytest.mark.parametrize("diff,cb_prefix", [(5, ""), (8, "hf2"), (16, "hf2"), (17, ""), (23, "")])
def test_kernel_finds_exactly_the_consensus_winners(clminer, new_pow, hash_len, diff, cb_prefix):
    dev = clminer.oclDevice(1, "p", _Device(), None)
    dev.setupCL(16, 2)
    work = _work(random.Random(diff + hash_len + new_pow), new_pow, hash_len, diff, cb_prefix)
    found, unfiltered, wanted, _ = _mine(dev, work)
    assert unfiltered == wanted and wanted
    # one whole character is the least the filter asks for: below 8 bits it drops some winners
    assert found == wanted if diff >= 8 else set(found) <= set(wanted) and len(found) >= 0.8 * len(wanted)


@pytest.mark.parametrize("new_pow", [False, True])
def test_the_filter_skips_only_matches_off_a_character_boundary(clminer, new_pow):
    dev = clminer.oclDevice(1, "p", _Device(), None)
    dev.setupCL(16, 2)
    bh = "0c" + "5a" * 27                                       # 0x30 0x63...: also matches inside other characters
    assert off_boundary(bh)
    work = poolclient.Work("7e" * 28 if new_pow else bh, 8, 60, ADDR, "", new_pow, bh, 1)
    found, unfiltered, wanted, skipped = _mine(dev, work)
    assert unfiltered == wanted and set(found) < set(wanted)
    assert not any(poolclient.prefilter(work) in a for a in skipped)


def _mine(dev, work):
    """(nonces the kernel finds, the same without its filter, the consensus winners, annealed hashes it skipped)"""
    diff, cb_prefix = work.diff, work.cb_prefix
    base, n = 0xa123456789abc000, {5: 40, 8: 150, 16: 600, 17: 600}.get(diff, 9000)
    before, after = dev.prepare(work)
    found = dev.launch((before, after), base, n)
    unfiltered = dev.launch((before, after[:7] + (np.uint32(0),) + after[8:]), base, n)
    wanted = [base + i for i in range(n) if mh.diffme_heavy3(
        ADDR, cb_prefix + "%016x" % (base + i), work.blockhash, new_pow=work.new_pow,
        pattern=work.prev_hash) >= diff]
    skipped = [_annealed(work, cb_prefix + "%016x" % n) for n in set(wanted) - set(found)]
    return found, unfiltered, wanted, skipped


def test_result_overflow_is_bounded(clminer):
    dev = clminer.oclDevice(1, "p", _Device(), None)
    dev.setupCL(16, 2)
    assert len(dev.launch(dev.prepare(_work(random.Random(1), True, 64, 1)), 0xa << 60, 1000)) == clminer.MAX_FOUND


# --- the host ----------------------------------------------------------------------------------------------------
def test_devices_are_found_and_can_be_disabled(clminer):
    backend = clminer.ocl(_config(opencl_disable_device_conf=[0]))
    backend.setupCL()
    assert [d.getName() for d in backend.devices_] == ["b"]
    with pytest.raises(RuntimeError, match="No usable"):
        clminer.ocl(_config(opencl_disable_device_conf=[0, 1])).setupCL()


def test_a_device_that_cannot_hold_the_map_is_reported(clminer):
    with pytest.raises(RuntimeError, match="buffers"):
        clminer.oclDevice(1, "p", _Device(alloc=1000), None).setupCL(16, 2)


@pytest.mark.parametrize("fork_height", [None, 1], ids=["pre", "post"])
def test_solo_mines_blocks_the_node_accepts(clminer, fork_height, monkeypatch):
    node = FakeNode(fork_height=fork_height, diff=24)
    srv, port = node.serve()
    monkeypatch.setattr(poolclient, "POLL", 0.1)

    def sign(ts, addr, rcpt, amount, op, openfield):
        return (str(ts), addr, rcpt, "0.00000000", "S" * 684, "pub", str(op), openfield)
    client = poolclient.SoloClient("127.0.0.1", port, ADDR, sign, signal="hf2")
    backend = clminer.ocl(_config())
    backend.setupCL()
    try:
        miner = poolclient.Miner(client, backend)
        for want in (1, 2):                             # the second one on the tip the first one made
            miner.refresh()
            for _ in range(200):
                miner.step(0.2)
                if len(node.accepted) >= want:
                    break
            assert len(node.accepted) == want
        assert backend.hashes() > 0 and len(node.posts) == want     # the node never saw a bad block
    finally:
        backend.stop()
        srv.shutdown()


def test_new_work_replaces_the_old_and_results_name_their_job(clminer):
    backend = clminer.ocl(_config(opencl_disable_device_conf=[1]))
    backend.setupCL()
    rnd = random.Random(3)
    a, b = _work(rnd, False, 56, 16, "hf2"), _work(rnd, True, 64, 16)
    try:
        for work in (a, b):
            backend.update(work)
            while not any(h == work.blockhash for h, _ in backend.candidates(5)):
                pass
        for h, nonce in backend.candidates(5):
            assert h == b.blockhash and poolclient.valid_nonce(nonce) and poolclient.share_diff(b, nonce) >= 16
    finally:
        backend.stop()


def test_dead_devices_are_not_ignored(clminer, monkeypatch):
    backend = clminer.ocl(_config())
    backend.setupCL()
    for d in backend.devices_:
        monkeypatch.setattr(d, "launch", lambda *a: 1 / 0)
    backend.update(_work(random.Random(3), True, 64, 16))
    for d in backend.devices_:
        d.thread_.join(5)
    with pytest.raises(RuntimeError, match="failed"):
        backend.update(_work(random.Random(4), True, 64, 16))


# --- miner.py: settings -> client -------------------------------------------------------------------------------
def _settings(**kw):
    return types.SimpleNamespace(**dict(dict(tor_conf=0, pool_conf=0, pool_ip_conf="127.0.0.1", port="5658",
                                             node_ip_conf="127.0.0.1", version_conf="mainnet0016"), **kw))


def test_client_from_the_settings(monkeypatch, tmp_path):
    m = _load("miner")
    wallet = tmp_path / "wallet.der"
    with pytest.raises(SystemExit):
        m.make_client(_settings(), str(wallet))
    wallet.write_text("x")
    monkeypatch.setattr(poolclient, "load_signer", lambda w: (ADDR, None))
    solo = m.make_client(_settings(), str(wallet))
    assert isinstance(solo, poolclient.SoloClient) and solo.http.port == 5659 and solo.address == ADDR
    assert m.make_client(_settings(version_conf="testnet"), str(wallet)).http.port == 2830
    pool = m.make_client(_settings(pool_conf=1), str(wallet))
    assert isinstance(pool, poolclient.PoolClient) and pool.http.port == 8525 and pool.miner_address == ADDR
    pool = m.make_client(_settings(pool_conf=1, pool_ip_conf="pool.example:9000"), str(wallet))
    assert (pool.http.host, pool.http.port) == ("pool.example", 9000)
