"""Block templates for external miners: the pool (optipoolware.py) and the GPU solo miners (poolclient.py).

Post-fork (hf2, doc/41) the PoW is computed over ``bismuth_serialize.mining_hash_v2`` of the finished block, so
the block is assembled BEFORE mining and only the nonce is filled in afterwards. Pre-fork the PoW covers the
previous block hash alone; the block is finished (timestamp, RSA-signed coinbase) once a nonce is found.

Everything the builder needs comes from the node's REST API through a ``get(path)`` callable.
"""
import os
import re
import sys
import time
from collections import namedtuple
from decimal import Decimal

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import bismuth_serialize  # noqa: E402
import block_limits  # noqa: E402
import mining_heavy3  # noqa: E402

MAX_TX_PREFORK = 1000        # same cap as miner.MAX_TX_PER_BLOCK
CENT = Decimal("0.01")
_TS = re.compile(r"[0-9]+\.[0-9]{2}\Z")
_NONCE = re.compile(r"[0-9A-Za-z]{1,128}\Z")

Tip = namedtuple("Tip", "height hash timestamp signatures")


def valid_nonce(nonce):
    """The nonce format the pool accepts: 1..128 ASCII letters/digits with at least one of a-f."""
    return isinstance(nonce, str) and bool(_NONCE.match(nonce)) and bool(re.search("[abcdef]", nonce))


def wire_tx(d):
    """A /api/mempool row -> the canonical 8-field tx tuple (exact decimals, never a float)."""
    ts = str(d["timestamp"])
    if not _TS.match(ts):
        ts = "%.2f" % Decimal(ts)
    return (ts, str(d["address"])[:56], str(d["recipient"])[:56], "%.8f" % Decimal(str(d["amount"])),
            str(d["signature"]), str(d["public_key"]), str(d["operation"]), str(d["openfield"]))


def next_timestamp(parent_ts, now=None):
    """The block timestamp: our clock, but always strictly newer than the parent's."""
    ts = Decimal("%.2f" % (time.time() if now is None else now))
    if parent_ts is not None:
        ts = max(ts, Decimal(str(parent_ts)).quantize(CENT) + CENT)
    return "%.2f" % ts


def read_tip(get):
    """The node's tip: height, hash, its (coinbase) timestamp and the signatures it already contains.
    Raises when the tip moved between the two reads; the caller just retries."""
    st = get("/status")
    height, tip_hash = int(st["blocks"]), st["last_block_hash"]
    if not tip_hash:
        raise ValueError("the node has no tip yet")
    txs = get("/block/height/%d" % height).get("transactions") or []
    if not txs:
        raise ValueError("the node did not return block %d" % height)
    if txs[-1].get("block_hash", tip_hash) != tip_hash:
        raise ValueError("the tip moved while it was read")
    return Tip(height, tip_hash, str(txs[-1]["timestamp"]), frozenset(str(t.get("signature")) for t in txs))


class NetworkDifficulty:
    """Reads the difficulty a block on a given tip has to meet from the node."""
    WAIT = 30        # seconds a difficulty the node computed for another block is refused on a new tip

    def __init__(self):
        self._late = None                    # (tip hash, since when) while the node's value is for another block

    def read(self, get, tip):
        """The unrounded difficulty of the block after ``tip`` (``required`` turns it into what a block needs).
        Raises while the node still reports the one computed for another block. A node that rolled back computes
        it only with its next block, so after WAIT seconds on one tip the old value is taken: mining at it beats
        not mining at all."""
        d = get("/difficulty")
        if d.get("difficulty") is None:
            raise ValueError("the node has no difficulty yet")
        if d.get("block_height") is None or int(d["block_height"]) != tip.height:
            now = time.monotonic()
            if self._late is None or self._late[0] != tip.hash:
                self._late = (tip.hash, now)
            if now - self._late[1] < self.WAIT:
                raise ValueError("the node has no difficulty for block %d yet" % (tip.height + 1))
        else:
            self._late = None
        return float(d["difficulty"])


def required(difficulty, template):
    """The difficulty a block made from ``template`` needs, by the node's own rule: stamped more than 180 s after
    its parent it needs less."""
    return mining_heavy3.required_difficulty(difficulty, template.timestamp, template.parent_ts)


def read_fork_height(get):
    """``(known, fork_height)``. ``known`` is False while the node is still computing its fork state: that is
    not the same as "no fork", and must never be taken for pre-fork."""
    r = get("/fork")
    if "fork_height" not in r:
        return False, None
    fh = r["fork_height"]
    return True, None if fh is None else int(fh)


class Template:
    """One block candidate on one parent. ``work_hash`` is what goes into Heavy3 (hashed suffix and match
    target): the commitment to this very block post-fork, the previous block hash pre-fork."""

    def __init__(self, address, txs, parent_hash, parent_height, parent_ts, new_pow, signal="", now=None):
        self.address = str(address)[:56]
        self.parent_hash, self.parent_height, self.parent_ts = parent_hash, int(parent_height), parent_ts
        self.new_pow, self.signal = bool(new_pow), str(signal or "")
        self.txs = block_limits.select(txs, block_limits.MAX_BLOCK_TXS - 1 if new_pow else MAX_TX_PREFORK)
        self.timestamp = next_timestamp(parent_ts, now)
        self.work_hash = bismuth_serialize.mining_hash_v2(self.txs + [self._coinbase("")], parent_hash) \
            if new_pow else parent_hash

    @property
    def cb_prefix(self):
        """What a miner puts in front of its nonce: the fork signal pre-fork, nothing post-fork (it sits in
        the coinbase there and is part of ``work_hash``)."""
        return "" if self.new_pow else self.signal

    def _coinbase(self, nonce):
        a = self.address
        return (self.timestamp, a, a, "0.00000000", str(nonce), self.signal, "", "")   # doc/41, unsigned

    def finish(self, nonce, sign=None, now=None):
        """The complete block (a list of 8-field tuples, coinbase last). Pre-fork ``sign(timestamp, address,
        recipient, amount, operation, openfield)`` returns the RSA-signed coinbase tuple."""
        if self.new_pow:
            return self.txs + [self._coinbase(nonce)]
        a = self.address
        coinbase = sign(next_timestamp(self.parent_ts, now), a, a, 0, "0", str(nonce)) if sign else None
        if not coinbase:
            raise ValueError("coinbase signing failed")
        return self.txs + [tuple(coinbase)]


def build(get, address, tip, new_pow, signal="", with_txs=True):
    """A template on ``tip`` from the node's mempool. Txs the tip block already contains are left out (the
    node may not have purged its mempool yet)."""
    rows = (get("/mempool").get("transactions") or []) if with_txs else []
    txs = [t for t in map(wire_tx, rows) if t[4] not in tip.signatures]
    return Template(address, txs, tip.hash, tip.height, tip.timestamp, new_pow, signal)
