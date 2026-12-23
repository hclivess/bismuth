"""
Optipoolware share validation + signing, hermetic (no node, no heavy file).

* process_share rejects a share whose blockhash is not the CURRENT work hash (stale/foreign/empty) —
  an empty blockhash used to hang mining_heavy3.diffme_heavy3 and stale shares were credited.
* post-fork the work package carries cb_prefix="" (doc/41 bare-nonce rule).
* the payout + pre-fork coinbase now sign via essentials.sign_rsa: byte-identical to the old inline
  PKCS#1 v1.5 / SHA-1 signing.

The pool module reads config/keys/log from the working directory at import, so it is imported inside a
temp dir with a throwaway 1024-bit wallet; its node REST calls are monkeypatched.
Run with: python3 -m pytest tests/test_pool_share_validation.py -v
"""
import base64
import hashlib
import importlib
import json
import logging
import os
import shutil
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
POOL = os.path.join(ROOT, "pool")
for _p in (ROOT, POOL):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from Cryptodome.Hash import SHA  # noqa: E402
from Cryptodome.PublicKey import RSA  # noqa: E402
from Cryptodome.Signature import PKCS1_v1_5  # noqa: E402

import bismuth_serialize  # noqa: E402
import mining_heavy3 as mh  # noqa: E402

TIP = hashlib.sha224(b"pool-tip").hexdigest()


@pytest.fixture
def pool(tmp_path, monkeypatch):
    saved_mh = (mh.heavy, mh.is_regnet, mh.MMAP, mh.RND_LEN)
    root_log = logging.getLogger()
    saved_handlers = list(root_log.handlers)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BISMUTH_IGNORE_CONFIG_CUSTOM", "1")
    shutil.copy(os.path.join(ROOT, "config.toml.example"), tmp_path / "config.toml")
    key = RSA.generate(1024)
    pub = key.publickey().exportKey().decode("utf-8")
    with open(tmp_path / "wallet.der", "w") as f:
        json.dump({"Private Key": key.exportKey().decode("utf-8"), "Public Key": pub,
                   "Address": hashlib.sha224(pub.encode("utf-8")).hexdigest()}, f)
    sys.modules.pop("optipoolware", None)
    mod = importlib.import_module("optipoolware")
    mh.heavy, mh.is_regnet = False, True          # regnet fake anneal: no 1 GB junction file
    mod.new_hash = TIP
    mod.new_diff = 10_000                         # unreachable -> never builds/submits a block
    mod.mdiff = 1
    posted = []
    monkeypatch.setattr(mod, "_node_post", lambda path, body, timeout=15: posted.append((path, body)) or {"accepted": True})
    mod._posted = posted
    try:
        yield mod
    finally:
        try:
            if mod._store is not None:
                mod._store.close()
        except Exception:
            pass
        sys.modules.pop("optipoolware", None)
        for h in list(root_log.handlers):
            if h not in saved_handlers:
                root_log.removeHandler(h)
        mh.heavy, mh.is_regnet, mh.MMAP, mh.RND_LEN = saved_mh


MINER = "b" * 56


def _share(nonce, blockhash=TIP):
    return {"block_timestamp": "1700000000.00", "nonce": nonce, "blockhash": blockhash, "sdiff": 1,
            "rate": 0, "worker_base": "w", "workers": 1, "worker_num": "1"}


@pytest.mark.parametrize("bh", ["", "0", "ab", TIP[:-1], hashlib.sha224(b"stale").hexdigest(), "None"])
def test_share_with_wrong_blockhash_rejected(pool, bh):
    res = pool.process_share(MINER, _share("abc123", bh))
    assert res["accepted"] is False and "blockhash" in res["reason"]
    assert not pool.get_store().has_shares()


def test_share_rejected_before_any_work(pool):
    pool.new_hash = None
    res = pool.process_share(MINER, _share("abc123", ""))
    assert res["accepted"] is False


def test_bad_nonce_rejected(pool):
    assert pool.process_share(MINER, _share("x" * 200))["accepted"] is False
    assert pool.process_share(MINER, _share(""))["accepted"] is False


def test_current_share_credited_once(pool):
    nonce = next("%xa" % i for i in range(1000)
                 if mh.diffme_heavy3(pool.address, "%xa" % i, TIP) >= 1)
    res = pool.process_share(MINER, _share(nonce))
    assert res["accepted"] is True and res["block_found"] is False
    dup = pool.process_share(MINER, _share(nonce))
    assert dup["accepted"] is False and dup["duplicate"] is True


def test_work_cb_prefix_is_bare_post_fork(pool):
    pool.cb_prefix = "hf2"
    pool.new_pow = False
    assert pool._build_work()["cb_prefix"] == "hf2"
    pool.new_pow = True
    w = pool._build_work()
    assert w["cb_prefix"] == "" and w["new_pow"] is True and w["blockhash"] == TIP


def _old_inline_sig(key, fields):
    h = SHA.new(bismuth_serialize.signature_buffer(*fields))
    return base64.b64encode(PKCS1_v1_5.new(key).sign(h)).decode("utf-8")


def _coinbase(posted):
    path, body = posted[0]
    assert path == "/block"
    blk = body["block"]
    if blk and isinstance(blk[0], list):      # the pool wraps a tx list as a list of lists (one block)
        blk = blk[0]
    return blk[-1]


def test_coinbase_signing_byte_identical_pre_fork(pool, monkeypatch):
    """Force block_found pre-fork and check the submitted coinbase equals the old inline construction."""
    pool.new_pow = False
    pool.new_diff = 0
    monkeypatch.setattr(pool, "_node_get", lambda path, timeout=10: {"transactions": []})
    nonce = "abc123"
    pool.process_share(MINER, _share(nonce))
    cb = _coinbase(pool._posted)
    a = pool.address[:56]
    old_sig = _old_inline_sig(pool._signing_key, ("1700000000.00", a, a, "0.00000000", "0", nonce))
    assert tuple(cb) == ("1700000000.00", a, a, "0.00000000", old_sig,
                         pool.public_key_hashed.decode("utf-8"), "0", nonce)


def test_coinbase_post_fork_unsigned_layout(pool, monkeypatch):
    pool.new_pow = True
    pool.cb_prefix = "hf2"
    pool.new_diff = 0
    monkeypatch.setattr(pool, "_node_get", lambda path, timeout=10: {"transactions": []})
    pool.process_share(MINER, _share("abc123"))
    cb = _coinbase(pool._posted)
    a = pool.address[:56]
    assert tuple(cb) == ("1700000000.00", a, a, "0.00000000", "abc123", "hf2", "", "")


def test_payout_signing_byte_identical(pool, monkeypatch):
    def fake_get(path, timeout=10):
        if path == "/fee":
            return {"base_fee": 0.01}
        if path.startswith("/address/"):
            return {"transactions": [{"reward": "10", "timestamp": "9999999999"}]}
        return {}
    monkeypatch.setattr(pool, "_node_get", fake_get)
    pool.get_store().add_share({"address": MINER, "shares": 1, "timestamp": "1.00", "paid": "0",
                                "rate": "0", "name": "w", "workers": "1", "subname": "w1"})
    pool.payout(0.00000001, 0, 0)
    txs = [b["transaction"] for p, b in pool._posted if p == "/transaction"]
    assert len(txs) == 1
    ts, addr, rcpt, amount, sig, pubf, op, of = txs[0]
    assert (addr, rcpt, op, of) == (pool.address, MINER, "0", "pool")
    assert sig == _old_inline_sig(pool.key, (ts, addr, rcpt, amount, op, of))
    assert pubf == pool.public_key_hashed.decode("utf-8")
