"""
Heavy3 PoW scoring bounds + the solo miner's win condition.

* mining_heavy3.diffme_heavy3 must TERMINATE for an empty/short block hash (the old unbounded while-loop
  spun forever once the whole condition matched -> a pool DoS), while returning byte-for-byte the SAME
  score as the original algorithm for every real 56/64-char hash.
* miner.mine_nonce must only return a nonce that check_block would accept: its hex-prefix pre-filter
  proves ~diff-8 bits, so a win is confirmed with diffme_heavy3 >= the required difficulty.

Hermetic: no node, no 1 GB heavy file (a small in-memory junction table / the regnet fake anneal).
Run with: python3 -m pytest tests/test_miner_pow_bounds.py -v
"""
import os
import random
import sys
import threading
import types
from decimal import Decimal
from hashlib import blake2b, sha224

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import mining_heavy3 as mh  # noqa: E402


@pytest.fixture
def heavy_state():
    """Snapshot/restore the mining_heavy3 module globals the tests flip."""
    saved = (mh.heavy, mh.is_regnet, mh.MMAP, mh.RND_LEN)
    try:
        yield
    finally:
        mh.heavy, mh.is_regnet, mh.MMAP, mh.RND_LEN = saved


def _use_fake_junction(seed=7, size=1 << 20):
    """Real anneal3 over a small deterministic junction table (instead of the 1 GB heavy3a.bin)."""
    rnd = random.Random(seed)
    mh.MMAP = bytes(rnd.getrandbits(8) for _ in range(size))
    mh.RND_LEN = size // 4
    mh.heavy = True
    mh.is_regnet = False


def _use_regnet_anneal():
    mh.heavy = False
    mh.is_regnet = True


def _reference_diffme(pool_address, nonce, db_block_hash, new_pow=False):
    """The ORIGINAL (pre-bound) diffme_heavy3, verbatim apart from the name."""
    diff = 1
    diff_result = 0
    _data = (pool_address + nonce + db_block_hash).encode("utf-8")
    raw = blake2b(_data, digest_size=28).digest() if new_pow else sha224(_data).digest()
    hash224 = int.from_bytes(raw, 'big')
    if mh.heavy or (not mh.is_regnet):
        annealed_sha = mh.anneal3(mh.MMAP, hash224)
    else:
        annealed_sha = mh.anneal3_regnet(mh.MMAP, hash224)
    bin_annealed_sha = mh.bin_convert(annealed_sha)
    mining_condition = mh.bin_convert(db_block_hash)
    while mining_condition[:diff] in bin_annealed_sha:
        diff_result = diff
        diff += 1
    return diff_result


def _call_with_timeout(fn, *a, timeout=5.0, **kw):
    out = {}

    def run():
        out["v"] = fn(*a, **kw)

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(timeout)
    assert not t.is_alive(), "diffme_heavy3 did not terminate"
    return out["v"]


ADDR = "a" * 56


@pytest.mark.parametrize("anneal", ["junction", "regnet"])
@pytest.mark.parametrize("bad_hash", ["", "0", "a", "ab"])
def test_diffme_terminates_on_empty_and_short_hash(heavy_state, anneal, bad_hash):
    _use_fake_junction() if anneal == "junction" else _use_regnet_anneal()
    for new_pow in (False, True):
        for i in range(32):
            v = _call_with_timeout(mh.diffme_heavy3, ADDR, "%x" % i, bad_hash, new_pow=new_pow)
            assert 0 <= v <= 8 * len(bad_hash)
    assert _call_with_timeout(mh.diffme_heavy3, ADDR, "1", "") == 0


def test_diffme_full_condition_match_is_capped(heavy_state):
    """A db_block_hash that is a substring of the annealed hash used to loop forever; now it scores its
    full bit length."""
    _use_regnet_anneal()
    nonce = "beef"
    # every 1-char hash that appears in its annealed hex (the old loop never exited for these)
    hits = 0
    for c in "0123456789abcdef":
        annealed = mh.anneal3_regnet(None, int.from_bytes(sha224((ADDR + nonce + c).encode()).digest(), "big"))
        if c in annealed:
            hits += 1
            assert _call_with_timeout(mh.diffme_heavy3, ADDR, nonce, c) == 8
    assert hits > 0


@pytest.mark.parametrize("anneal", ["junction", "regnet"])
@pytest.mark.parametrize("hash_len", [56, 64])
def test_diffme_unchanged_for_full_length_hashes(heavy_state, anneal, hash_len):
    _use_fake_junction() if anneal == "junction" else _use_regnet_anneal()
    rnd = random.Random(hash_len)
    for i in range(300):
        bh = "%0*x" % (hash_len, rnd.getrandbits(4 * hash_len))
        nonce = "%x" % rnd.getrandbits(64)
        for new_pow in (False, True):
            assert mh.diffme_heavy3(ADDR, nonce, bh, new_pow=new_pow) == \
                _reference_diffme(ADDR, nonce, bh, new_pow=new_pow)


def test_diffme_known_vector(heavy_state):
    """Pin one concrete value (regnet anneal: no junction file) so any scoring change is visible."""
    _use_regnet_anneal()
    bh = sha224(b"bismuth").hexdigest()
    got = [mh.diffme_heavy3(ADDR, "%x" % i, bh) for i in range(64)]
    assert got == [_reference_diffme(ADDR, "%x" % i, bh) for i in range(64)]
    assert max(got) >= 8


def _reference_threshold(diff0, ts, parent_ts):
    """check_block's requirement as it was spelled out before mining_heavy3.required_difficulty existed."""
    from quantizer import quantize_ten
    if Decimal(ts) <= parent_ts + 180:
        return int(diff0)
    gap = Decimal(ts) - parent_ts
    dropped = quantize_ten(diff0) + quantize_ten(1) - quantize_ten(gap / Decimal(180))
    if Decimal(ts) > parent_ts + 360:
        dropped = quantize_ten(diff0) - quantize_ten(1) - quantize_ten(10 * (gap - 360) / Decimal(180))
    return min(int(diff0), int(max(dropped, 50)))


@pytest.mark.parametrize("diff0", [49, 50.5, 60, 99.9999999, 111.25])
def test_required_difficulty_is_what_check_block_accepts(heavy_state, monkeypatch, capsys, diff0):
    """The external miners (pool/) use required_difficulty; consensus must accept exactly from there on."""
    mh.is_regnet = False
    parent = Decimal("1700000000.10")
    for gap in ("0.01", "180", "180.01", "359.99", "360", "360.01", "361", "500.5", "1500", "86400"):
        ts = parent + Decimal(gap)
        need = mh.required_difficulty(diff0, str(ts), str(parent))
        assert need == _reference_threshold(diff0, str(ts), parent)
        for got in (need - 1, need):
            monkeypatch.setattr(mh, "diffme_heavy3", lambda *a, **k: got)
            if got < need:
                with pytest.raises(ValueError):
                    mh.check_block(5, "a", "b", "c", diff0, str(ts), ts, parent)
            else:
                assert mh.check_block(5, "a", "b", "c", diff0, str(ts), ts, parent) == diff0


# ---------------------------------------------------------------- miner.mine_nonce win condition

class _Log:
    def warning(self, *a, **k):
        pass

    info = warning


def _fake_node(blockhash, regnet_mode, fork_height=None):
    n = types.SimpleNamespace()
    n.last_block_hash = blockhash
    n.last_block = 10
    n.fork_height = fork_height
    n.is_regnet = regnet_mode
    n.heavy = False
    n.IS_STOPPING = False
    n.keys = types.SimpleNamespace(address=ADDR)
    n.logger = types.SimpleNamespace(app_log=_Log())
    return n


def _work(blockhash, template):
    """The hash the PoW covers: the parent hash pre-fork, the whole block post-fork."""
    import bismuth_serialize
    return blockhash if template is None else bismuth_serialize.mining_hash_v2(template, blockhash)


@pytest.fixture
def miner_mod(heavy_state, monkeypatch):
    _use_regnet_anneal()        # both the pre-filter (node.heavy False) and diffme use the fake anneal
    import miner
    return miner


@pytest.mark.parametrize("fork_height", [None, 0])
def test_mine_nonce_regnet_result_meets_check_block(miner_mod, fork_height):
    import regnet
    bh = sha224(b"tip").hexdigest()
    node = _fake_node(bh, True, fork_height)
    new_pow = fork_height is not None
    for _ in range(5):
        found = miner_mod.mine_nonce(node, None)
        assert found is not None
        blockhash, mined, template = found
        assert blockhash == bh
        assert mh.diffme_heavy3(ADDR, mined, _work(bh, template), new_pow=new_pow, pattern=bh) >= regnet.REGNET_DIFF - 8


@pytest.mark.parametrize("fork_height", [None, 0])
def test_mine_nonce_mainnet_requires_full_difficulty(miner_mod, monkeypatch, fork_height):
    """diff=24 -> the hex pre-filter checks only 2 chars (16 bits); the result must still score >= 24."""
    fake = types.ModuleType("difficulty")
    fake.difficulty = lambda node, db: (24.0, 0, 0, 0)
    monkeypatch.setitem(sys.modules, "difficulty", fake)
    bh = sha224(b"mainnet-tip").hexdigest()
    node = _fake_node(bh, False, fork_height)
    new_pow = fork_height is not None
    assert miner_mod._required_diff(node, None) == 24
    for _ in range(3):
        found = miner_mod.mine_nonce(node, None)
        assert found is not None
        assert mh.diffme_heavy3(ADDR, found[1], _work(bh, found[2]), new_pow=new_pow, pattern=bh) >= 24
    # and the gate matters: the pre-filter alone accepts nonces that check_block would reject
    weak = 0
    for i in range(3000):
        n = "%x" % i
        raw = blake2b((ADDR + n + bh).encode(), digest_size=28).digest() if new_pow \
            else sha224((ADDR + n + bh).encode()).digest()
        if bh[:2] in mh.anneal3_regnet(None, int.from_bytes(raw, "big")) and \
                mh.diffme_heavy3(ADDR, n, bh, new_pow=new_pow) < 24:
            weak += 1
    assert weak > 0
