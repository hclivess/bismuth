"""
miner.py — a real solo miner for Bismuth (mainnet + regnet).

It assembles a full block — the pending mempool transactions plus a coinbase carrying the optional hf2
fork-readiness signal (pre-fork: an RSA-signed coinbase with signal+nonce in the openfield; post-fork,
doc/41: a PoW-authorized coinbase with the nonce in the signature slot and the signal, or "", in the
public_key slot) — then mines the Heavy3 proof-of-work and digests it. The PoW is DUAL-ALGO: today's sha224-anneal, or the modernised
blake2b-anneal once hf2 activates (the PoW swap is BUNDLED into the single hf2 fork, doc/18-D); the
switch is `block_height >= node.fork_height` (see fork.py / mining_heavy3.diffme_heavy3). Post-fork the work
is computed over the finished block template (bismuth_serialize.mining_hash_v2), so the block is assembled
BEFORE mining; pre-fork only the previous hash is covered and it is assembled after.

The GPU nonce-finders in gpuminer/ (CUDA bis.cu, OpenCL heavy3.cl) solve the same PoW; this module is
the block-builder / orchestrator they (or this CPU loop) feed into. Enable solo mining with `mine=True`
and a funded wallet; opt into signalling with `fork_signal=True` (which asserts blake2b readiness too).
"""
import base64
import math
import time
from hashlib import blake2b, sha224
from random import getrandbits

from Cryptodome.Hash import SHA
from Cryptodome.Signature import PKCS1_v1_5

import bismuth_serialize
import block_limits
import fork
import mempool as mp
import mining_heavy3 as mining
import regnet

HASHCOUNT = 256          # nonce candidates tried per mining attempt before re-reading the tip
MAX_TX_PER_BLOCK = 1000  # cap on mempool txs embedded in one block
TEMPLATE_REFRESH = 10    # seconds a post-fork block template is mined on before it is rebuilt


def _coinbase_prefix(node):
    """The FIXED part of the coinbase openfield: the fork-readiness signal.
    The mined nonce is appended to it. The node's detection SEARCHES for its marker (hf2), so the
    concatenation order is not fragile."""
    sig = ""
    if getattr(node, "fork_signal", False):
        sig += fork.FORK2_SIGNAL                      # "hf2": whole-bundle readiness (incl. blake2b PoW)
    return sig


def _new_pow(node):
    """Has the modernised (blake2b) Heavy3 activated for the block we're about to mine?
    The PoW swap rides the single hf2 fork, so this gates on the same fork_height as everything else."""
    fh = getattr(node, "fork_height", None)
    return fh is not None and (node.last_block + 1) >= fh


def _required_diff(node, db_handler, diff=None):
    """The difficulty the mined nonce must satisfy — matched to what check_block validates.
    ``diff`` is an already-computed difficulty(node, db_handler)[0], to avoid recomputing it."""
    if node.is_regnet:
        return regnet.REGNET_DIFF - 8                 # mirrors mining_heavy3.check_block's regnet branch
    if diff is None:
        from difficulty import difficulty
        diff = difficulty(node, db_handler)[0]
    return int(diff)


def _build_template(node):
    """Post-fork block candidate: the pending txs that fit a block, then the coinbase with an EMPTY nonce slot.
    The PoW commits to all of it (bismuth_serialize.mining_hash_v2), so it is built before mining."""
    from decimal import Decimal
    # consensus wants a block strictly newer than its parent, and never in the future
    prev = getattr(node, "last_block_timestamp", None)
    ts = '%.2f' % time.time()
    while prev is not None and Decimal(ts) <= Decimal(prev) and not node.IS_STOPPING:
        time.sleep(0.005)
        ts = '%.2f' % time.time()
    addr = str(node.keys.address[:56])
    # doc/41: the coinbase is PoW-authorized (never signed). Signature slot = nonce, public_key slot = the
    # optional "hf2" signal, operation + openfield = free miner data (left empty).
    coinbase = (ts, addr, addr, '%.8f' % 0.0, "", _coinbase_prefix(node), "", "")
    return block_limits.select(_mempool_txs(), MAX_TX_PER_BLOCK) + [coinbase]


def _mempool_txs():
    """The pooled txs as 8-field wire tuples (the amount is already the exact '%.8f' string)."""
    if mp.MEMPOOL is None:
        return []
    return [(str(m[0]), str(m[1][:56]), str(m[2][:56]), str(m[3]), str(m[4]), str(m[5]), str(m[6]), str(m[7]))
            for m in mp.MEMPOOL.transactions()]


def _target(blockhash, diff):
    """Hex prefix of the previous block hash the pre-filter looks for (see mine_nonce)."""
    return blockhash[0:max(1, int(math.floor((diff / 8) - 1)))]


def mine_nonce(node, db_handler):
    """Search for a winning nonce on the current tip. NO db_lock held (pure computation).
    Returns (blockhash, nonce, template) or None; ``template`` is None pre-fork, where the PoW covers only
    the previous hash and the block is built afterwards."""
    blockhash = node.last_block_hash
    if not blockhash:
        return None
    address = node.keys.address
    new_pow = _new_pow(node)
    # Cheap pre-filter: the difficulty's hex-prefix of the previous hash must appear as a substring of the
    # annealed hash. That proves only ~(diff - 8) bits, so a hit is then CONFIRMED with the exact consensus
    # measure check_block applies (mining_heavy3.diffme_heavy3 >= the required difficulty) before it wins.
    if node.is_regnet:
        diff = regnet.REGNET_DIFF
    else:
        from difficulty import difficulty
        diff = difficulty(node, db_handler)[0]
    required = _required_diff(node, db_handler, diff)
    anneal = mining.anneal3 if node.heavy else mining.anneal3_regnet
    # The hash the work is over: the previous block hash pre-fork, the commitment to the whole block post-fork.
    template, work_hash, built = None, blockhash, time.time()
    if new_pow:
        template = _build_template(node)
        work_hash = bismuth_serialize.mining_hash_v2(template, blockhash)
    target = _target(blockhash, diff)
    # doc/41: post-fork the PoW grinds a BARE nonce. Pre-fork the mined value is the coinbase openfield =
    # prefix(signal) + nonce.
    prefix = "" if new_pow else _coinbase_prefix(node)
    attempts = 0
    while not node.IS_STOPPING:
        for _ in range(HASHCOUNT):
            attempts += 1
            mined = prefix + ('%0x' % getrandbits(64))
            data = (address + mined + work_hash).encode("utf-8")
            raw = blake2b(data, digest_size=28).digest() if new_pow else sha224(data).digest()
            if target in str(anneal(mining.MMAP, int.from_bytes(raw, 'big'))) and \
                    mining.diffme_heavy3(address, mined, work_hash, new_pow=new_pow, pattern=blockhash) >= required:
                return blockhash, mined, template
        if node.last_block_hash != blockhash:     # tip advanced while mining -> abandon, caller re-mines
            return None
        if attempts > 400000:                     # safety cap so a command never hangs
            node.logger.app_log.warning(f"Miner: NO nonce in {attempts} (target={target!r} heavy={node.heavy})")
            return None
        if new_pow and time.time() - built > TEMPLATE_REFRESH:   # pick up new txs and a fresh timestamp
            template, built = _build_template(node), time.time()
            work_hash = bismuth_serialize.mining_hash_v2(template, blockhash)
    return None


def _build_block(node, mined, template=None):
    """Assemble [pending mempool txs..., coinbase] in the exact shape the digester expects from what
    mine_nonce returned: post-fork the mined ``template`` with the nonce put into its coinbase; pre-fork a
    signed coinbase whose openfield is ``mined`` (prefix+nonce)."""
    if template is not None:
        coinbase = template[-1]
        return template[:-1] + [coinbase[:4] + (str(mined),) + coinbase[5:]]
    block_send = _mempool_txs()[:MAX_TX_PER_BLOCK]
    ts = '%.2f' % time.time()
    addr = node.keys.address
    # The signed pre-image is the frozen 6-field signing buffer (byte-identical to the old inline
    # str((...)).encode()), sourced from the single consensus authority instead of re-spelled here.
    h = SHA.new(bismuth_serialize.signature_buffer(
        str(ts), str(addr[:56]), str(addr[:56]), '%.8f' % 0.0, "0", str(mined)))
    sig_field = base64.b64encode(PKCS1_v1_5.new(node.keys.key).sign(h)).decode("utf-8")
    pub = node.keys.public_key_b64encoded
    pub = pub.decode("utf-8") if isinstance(pub, (bytes, bytearray)) else str(pub)
    block_send.append((str(ts), str(addr[:56]), str(addr[:56]), '%.8f' % 0.0,
                       str(sig_field), str(pub), "0", str(mined)))   # the coinbase (pre-fork, signed)
    return block_send


def generate_block(node, db_handler):
    """Mine ONE block on the tip and digest it (serialised with sync via db_lock). Returns the new block
    hash, or None if no nonce was found or the tip moved while mining."""
    from digest import digest_block
    found = mine_nonce(node, db_handler)              # slow part, no lock
    if found is None:
        return None
    blockhash, nonce, template = found
    if node.last_block_hash != blockhash:             # tip advanced while we mined -> discard, re-mine
        return None
    block_send = _build_block(node, nonce, template)
    # digest_block acquires db_lock itself if free, or SKIPS if a sync digest already holds it (in which
    # case the mining_loop just re-mines). So we must NOT hold the lock here.
    return digest_block(node, [block_send], None, "miner", db_handler)


def mining_loop(node, db_handler):
    """Solo-mining loop: mine block after block until the node stops."""
    node.logger.app_log.warning("Status: solo miner started (mine=True)")
    while not node.IS_STOPPING:
        try:
            # doc/35: skip a round while the peer-difficulty divergence detector has paused mining (opt-in).
            # A wrong LOCAL difficulty — in EITHER direction — makes our mined blocks orphan-bound, so we
            # mustn't burn work at the configured difficulty() until a CLEAN peer-quorum reading clears it.
            if getattr(node, "mining_paused", False):
                time.sleep(1)
                continue
            if node.db_lock.locked():                 # sync in progress; don't fight it
                time.sleep(0.2)
                continue
            if generate_block(node, db_handler):
                node.logger.app_log.warning(f"Miner: block accepted, tip now {node.last_block}")
            else:
                time.sleep(0.05)
        except Exception as e:
            node.logger.app_log.warning(f"Miner loop error: {type(e).__name__}: {e}")
            time.sleep(1)
