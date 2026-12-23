"""
The CUDA miner's source (gpuminer/bis.cu) compiled for the CPU and compared with the consensus function
mining_heavy3.diffme_heavy3: both inner hashes (sha224, blake2b) and both block-hash lengths (56 and 64
characters). tests/gpu_shim/cuda_runtime.h stands in for CUDA. This proves the kernels' arithmetic, the message
layout, the matching and the host class; not nvcc's code generation or a GPU's speed.
"""
import ctypes
import hashlib
import os
import random
import re
import shutil
import struct
import subprocess
import time

import pytest

from _pow_patterns import draw_hash
import mining_heavy3 as mh

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GPU = os.path.join(ROOT, "gpuminer")
CXX = shutil.which("g++") or shutil.which("clang++")
pytestmark = pytest.mark.skipif(CXX is None, reason="no C++ compiler")

BIN_SIZE = 1 << 20
CASES = [(np, n) for np in (False, True) for n in (56, 64)]
IDS = ["%s-%d" % ("blake2b" if np else "sha224", n) for np, n in CASES]

HARNESS = r'''
int shim_devices = 1, shim_fail = 0;
static thread_local std::string ret;
static Job job(const char* a, const char* h, const char* c, const char* p, int np) {
        Job j; j.address = a; j.blockhash = h; j.condition = c; j.cb_prefix = p; j.new_pow = np != 0; return j;
}
extern "C" {
void shim_set(int devices, int fail) { shim_devices = devices; shim_fail = fail; }
void annealed(const char* a, const char* n, const char* h, int np, uint32_t th, const uint32_t* map, uint32_t* out) {
        Launch l = MakeLaunch(job(a, h, "0", "", np), n);
        if (np) innerBlake2b28(l, th, out); else innerSha224(l, th, out);
        anneal3(map, out);
}
/* run threads [0, count) one by one, flag the ones that report a match */
void scan(const char* a, const char* n, const char* h, const char* c, int np, uint32_t count, const uint32_t* map, uint8_t* hit) {
        Launch l = MakeLaunch(job(a, h, c, "", np), n);
        blockDim.x = 512;
        for (uint32_t t = 0; t < count; t++) {
                blockIdx.x = t / 512; threadIdx.x = t % 512;
                uint32_t found = NOT_FOUND;
                if (np) heavy3_blake2b(l, map, &found); else heavy3_sha224(l, map, &found);
                hit[t] = found == t;
        }
}
void nonce_of(const char* n, uint32_t th, char* out) { strcpy(out, NonceFromThreadId(n, th).c_str()); }
const char* bis_new(const char* file, BisCuda** out) {
        try { *out = new BisCuda(file); return ""; } catch (const std::exception& e) { ret = e.what(); return ret.c_str(); }
}
void bis_free(BisCuda* b) { delete b; }
const char* bis_update(BisCuda* b, const char* a, const char* h, const char* c, int np, const char* p) {
        try { b->Update(a, h, c, np != 0, p); return ""; } catch (const std::exception& e) { ret = e.what(); return ret.c_str(); }
}
const char* bis_get(BisCuda* b) { ret = b->ValidNoncesGet(); return ret.c_str(); }
uint64_t bis_hashes(BisCuda* b) { return b->GetNumerOfHashesSinceLastCall(); }
}
'''


@pytest.fixture(scope="module")
def lib(tmp_path_factory):
    d = tmp_path_factory.mktemp("cuda")
    src = open(os.path.join(GPU, "bis.cu")).read()
    src, launches = re.subn(r"(\w+)<<<\s*(\w+)\s*,\s*(\w+)\s*>>>\s*\(", r"SHIM_LAUNCH(\1, \2, \3, ", src)
    assert launches == 2
    (d / "bis.cpp").write_text(src + HARNESS)
    out = str(d / "bis.so")
    subprocess.run([CXX, "-std=c++11", "-O2", "-Wall", "-Wno-unknown-pragmas", "-Wno-attributes", "-Werror", "-shared",
                    "-fPIC", "-pthread", "-DBIN_SIZE=%d" % BIN_SIZE, "-DN_BLOCKS=8", "-I", os.path.join(ROOT, "tests", "gpu_shim"),
                    "-I", GPU, str(d / "bis.cpp"), "-o", out], check=True)
    so = ctypes.CDLL(out)
    for f in ("bis_new", "bis_update", "bis_get"):
        getattr(so, f).restype = ctypes.c_char_p
    so.bis_hashes.restype = ctypes.c_uint64
    for f in ("bis_free", "bis_update", "bis_get", "bis_hashes"):
        getattr(so, f).argtypes = [ctypes.c_void_p] + ([ctypes.c_char_p] * 3 + [ctypes.c_int, ctypes.c_char_p]
                                                       if f == "bis_update" else [])
    return so


@pytest.fixture()
def fake_map(monkeypatch):
    data = random.Random(7).randbytes(BIN_SIZE)
    for k, v in dict(MMAP=data, RND_LEN=BIN_SIZE // 4, heavy=True, is_regnet=False).items():
        monkeypatch.setattr(mh, k, v)
    return data


def _hex(rnd, n):
    return "".join(rnd.choice("0123456789abcdef") for _ in range(n))


def _nonce(lib, nonce, th):
    buf = ctypes.create_string_buffer(33)
    lib.nonce_of(nonce.encode(), th, buf)
    return buf.value.decode()


@pytest.mark.parametrize("new_pow,hash_len", CASES, ids=IDS)
def test_annealed_hash_is_the_consensus_one(lib, fake_map, new_pow, hash_len):
    rnd = random.Random(hash_len + new_pow)
    for _ in range(400):
        addr, nonce, bh, th = _hex(rnd, 56), _hex(rnd, 32), _hex(rnd, hash_len), rnd.randrange(1 << 24)
        out = (ctypes.c_uint32 * 7)()
        lib.annealed(addr.encode(), nonce.encode(), bh.encode(), new_pow, th, fake_map, out)
        full = _nonce(lib, nonce, th)
        assert full[:24] == nonce[:24] and full[30:] == nonce[30:]
        data = (addr + full + bh).encode()
        raw = hashlib.blake2b(data, digest_size=28).digest() if new_pow else hashlib.sha224(data).digest()
        assert "".join("%08x" % w for w in out) == mh.anneal3(fake_map, int.from_bytes(raw, "big"))


def test_every_thread_tries_its_own_nonce(lib):
    base = "f" * 32
    assert len({_nonce(lib, base, t) for t in range(0, 1 << 24, 4099)}) == len(range(0, 1 << 24, 4099))
    assert _nonce(lib, base, 0x543210) == "f" * 24 + "012345" + "ff"


@pytest.mark.parametrize("new_pow,hash_len", CASES, ids=IDS)
@pytest.mark.parametrize("chars", [1, 2, 3, 4])
def test_kernel_reports_exactly_the_matching_threads(lib, fake_map, new_pow, hash_len, chars):
    rnd = random.Random(chars * 100 + hash_len + new_pow)
    count, hits = 1 << 15, 0
    addr, nonce, prev = _hex(rnd, 56), _hex(rnd, 32), draw_hash(rnd, hash_len)
    bh = _hex(rnd, hash_len) if new_pow else prev           # post-fork the work is over another hash
    hit = (ctypes.c_uint8 * count)()
    lib.scan(addr.encode(), nonce.encode(), bh.encode(), prev[:chars].encode(), new_pow, count, fake_map, hit)
    for t in range(0, count, 1 if chars > 2 else 13):
        full = _nonce(lib, nonce, t)
        diff = mh.diffme_heavy3(addr, full, bh, new_pow=new_pow, pattern=prev)
        # 8 bits of difficulty are one hex character (see draw_hash)
        assert bool(hit[t]) == (diff >= 8 * chars), (t, diff)
        hits += hit[t]
    assert hits > 3


@pytest.mark.parametrize("chars", range(1, 21))
def test_condition_is_found_at_every_position_and_only_whole(lib, fake_map, chars):
    """Conditions cut out of a real annealed hash, at every place they can be at; longer than 16 characters is
    cut to what the GPU compares, and one wrong character is no match."""
    rnd = random.Random(chars)
    addr, nonce, bh = _hex(rnd, 56), _hex(rnd, 32), _hex(rnd, 64)
    out = (ctypes.c_uint32 * 7)()
    lib.annealed(addr.encode(), nonce.encode(), bh.encode(), 1, 0, fake_map, out)
    res = "".join("%08x" % w for w in out)
    hit = (ctypes.c_uint8 * 1)()

    def match(cond):
        lib.scan(addr.encode(), nonce.encode(), bh.encode(), cond[:16].encode(), 1, 1, fake_map, hit)
        return bool(hit[0])

    for start in range(56 - chars + 1):
        cond = res[start:start + chars]
        assert match(cond), start
        i = rnd.randrange(min(chars, 16))
        wrong = cond[:i] + "%x" % (int(cond[i], 16) ^ 1) + cond[i + 1:]
        assert match(wrong) == (wrong[:16] in res)
    # zeros shifted in behind the last character are not part of the hash
    tail = res[-1] + "0" * 7
    assert match(tail) == (tail in res)


# --- the host class, with its device thread ---------------------------------------------------------------
@pytest.fixture()
def bis(lib, fake_map, tmp_path):
    (tmp_path / "map.bin").write_bytes(fake_map)
    b = ctypes.c_void_p()
    lib.shim_set(1, 0)
    assert lib.bis_new(str(tmp_path / "map.bin").encode(), ctypes.byref(b)) == b""
    yield b
    lib.bis_free(b)
    lib.shim_set(1, 0)


def _collect(lib, bis, want, seconds=20):
    lines, end = [], time.time() + seconds
    while len(lines) < want and time.time() < end:
        lines += lib.bis_get(bis).decode().splitlines()
        time.sleep(0.02)
    return [l.split(" ") for l in lines]


def test_miner_class_end_to_end(lib, bis, fake_map):
    rnd = random.Random(1)
    addr = _hex(rnd, 56)
    time.sleep(0.1)
    assert lib.bis_hashes(bis) == 0                         # nothing to do before the first Update
    jobs = {}
    for new_pow, n in CASES:
        prev = _hex(rnd, n)
        bh = _hex(rnd, n) if new_pow else prev
        prefix = "" if new_pow else "hf2"
        jobs[bh] = (new_pow, prefix, prev)
        assert lib.bis_update(bis, addr.encode(), bh.encode(), prev[:3].encode(), new_pow, prefix.encode()) == b""
        found = []
        while len(found) < 5:
            got = _collect(lib, bis, 1)
            assert got, "the device thread finds nothing"
            for nonce, h in got:                            # tagged with the hash it was found for
                np, pre, pat = jobs[h]
                assert len(nonce) == 32 and nonce.startswith(pre)
                assert mh.diffme_heavy3(addr, nonce, h, new_pow=np, pattern=pat) >= 24
                found += [nonce] if h == bh else []
        assert len(set(found)) == len(found)
    assert lib.bis_hashes(bis) >= 4096


def test_unusable_input_is_refused(lib, bis):
    a, h = b"a" * 56, b"b" * 64
    assert lib.bis_update(bis, a[:55], h, b"b", 1, b"")
    assert lib.bis_update(bis, a, h[:60], b"b", 1, b"")
    assert lib.bis_update(bis, a, h, b"", 1, b"")
    assert lib.bis_update(bis, a, h, b"xy", 1, b"")
    assert lib.bis_update(bis, a, h[:56], b"b", 0, b"c" * 25)
    assert lib.bis_update(bis, a, h, b"b", 1, b"") == b""


def test_bad_map_file_and_no_gpu(lib, tmp_path):
    b = ctypes.c_void_p()
    assert b"Could not open" in lib.bis_new(str(tmp_path / "none").encode(), ctypes.byref(b))
    (tmp_path / "short").write_bytes(struct.pack("I", 1))
    assert b"wrong size" in lib.bis_new(str(tmp_path / "short").encode(), ctypes.byref(b))
    lib.shim_set(0, 0)
    assert b"No CUDA device" in lib.bis_new(b"x", ctypes.byref(b))
    lib.shim_set(1, 0)


def test_device_failure_is_reported_not_fatal(lib, bis):
    lib.shim_set(1, 1)
    a, h = b"a" * 56, b"b" * 64
    lib.bis_update(bis, a, h, b"b", 1, b"")
    end = time.time() + 5
    while not lib.bis_update(bis, a, h, b"b", 1, b"") and time.time() < end:
        time.sleep(0.02)
    assert b"failed" in lib.bis_update(bis, a, h, b"b", 1, b"")


def test_one_failed_device_does_not_stop_the_others(lib, fake_map, tmp_path):
    """The others get every new job (and Update raises only when no device is left)."""
    (tmp_path / "map.bin").write_bytes(fake_map)
    rnd, addr, b = random.Random(5), b"a" * 56, ctypes.c_void_p()
    lib.shim_set(2, 0b10)
    assert lib.bis_new(str(tmp_path / "map.bin").encode(), ctypes.byref(b)) == b""
    try:
        for _ in range(3):
            bh, end = _hex(rnd, 64), time.time() + 20
            assert lib.bis_update(b, addr, bh.encode(), bh[:2].encode(), 1, b"") == b""
            while bh not in [h for _, h in _collect(lib, b, 1, 1)]:
                assert time.time() < end, "the working device did not get the job"
            time.sleep(0.05)
        lib.shim_set(2, 0b11)
        end = time.time() + 5
        while not lib.bis_update(b, addr, bh.encode(), b"b", 1, b"") and time.time() < end:
            time.sleep(0.02)
        assert b"failed" in lib.bis_update(b, addr, bh.encode(), b"b", 1, b"")
    finally:
        lib.bis_free(b)
        lib.shim_set(1, 0)
