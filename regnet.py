"""
Regnet specific functions and settings
"""

import base64
import math
import json
import os
import sys
import time
from Cryptodome.Hash import SHA
from Cryptodome.Signature import PKCS1_v1_5
from hashlib import sha224, blake2b
from random import getrandbits

import bismuth_serialize
import connections
import mempool as mp
import mining_heavy3 as mining

# fixed diff for regnet
REGNET_DIFF = 16

# Port + storage paths are env-overridable so SEVERAL regnet nodes can run side by side (the two-node API
# sync harness sets these per process). Defaults are the historical single-node values, so an un-set env is
# byte-for-byte the old behaviour. REGNET_DB is the ledger NAME: the LMDB ledger and the plugin stores are
# named ``<name>-<ledger filename>`` (kvstore.store_path) and the fork-lockin sidecar hangs off it too, so
# regnet NEVER shares a store with a mainnet or testnet node in the same directory, and pointing REGNET_DB
# at a per-instance directory isolates a node's ENTIRE on-disk footprint.
REGNET_PORT = int(os.environ.get("BISMUTH_REGNET_PORT", "3030"))

REGNET_DB = os.environ.get("BISMUTH_REGNET_DB", "static/regmode.db")

REGNET_PEERS = os.environ.get("BISMUTH_REGNET_PEERS", "peers_reg.txt")
REGNET_SUGGESTED_PEERS = REGNET_PEERS


def _store_dirs():
    """Every on-disk store of the regnet chain: the ledger env and the per-ledger plugin stores."""
    import kvstore
    return [kvstore.store_path(REGNET_DB, name) for name in ("blockstore", "tokenindex")]



HASHCOUNT = 10

# Max number of tx to embed per block.
TX_PER_BLOCK = 2


# Do not edit below, it's fed by node.py

ADDRESS = 'This is a fake address placeholder for regtest mode only'
KEY = None
PRIVATE_KEY_READABLE = 'matching priv key'
PUBLIC_KEY_B64ENCODED = 'matching pub key b64'

DIGEST_BLOCK = None

# because of compatibility - huge node refactor wanted.


def generate_one_block(blockhash, mempool_txs, node, db_handler):
    try:
        if not blockhash:
            node.logger.app_log.warning("Bad blockhash")
            return
        diff_hex = math.floor((REGNET_DIFF / 8) - 1)
        mining_condition = blockhash[0:diff_hex]
        while True:
            try_arr = [('%0x' % getrandbits(32)) for i in range(HASHCOUNT)]
            i = 0
            for i in range(100):
                i += 1
                # hf2: a signalling node mines a coinbase nonce that carries the readiness marker
                # (fork.FORK2_SIGNAL). It rides in the PoW nonce itself, so PoW still validates.
                _signal = "hf2" if getattr(node, "fork_signal", False) else ''   # keep signalling so syncing nodes still detect the fork
                # Dual PoW (doc/18-D, bundled into hf2): post-fork the inner hash modernises sha224 ->
                # blake2b, exactly like miner.py and the verifier (mining_heavy3.diffme_heavy3). The
                # generator MUST mirror it or the block it mines fails its own PoW check. Switch on
                # new_pow = next height >= the (single) hf2 fork_height.
                _pfh = getattr(node, "fork_height", None)
                new_pow = _pfh is not None and (getattr(node, "hdd_block", 0) + 1) >= _pfh

                def _inner(s):     # the 224-bit inner digest fed to the Heavy3 anneal (blake2b post-fork)
                    b = s.encode("utf-8")
                    return int.from_bytes(blake2b(b, digest_size=28).digest() if new_pow
                                          else sha224(b).digest(), 'big')

                if new_pow:
                    # doc/41: PoW grinds a BARE nonce (prefix = ADDRESS only). The signal commitment
                    # rides in the public_key slot, NOT the PoW pre-image / openfield.
                    commitment = _signal
                    seed = ""
                    prefix = ADDRESS
                else:
                    # pre-fork: signal + entropy ride in the openfield and ARE the PoW seed (legacy).
                    commitment = ""
                    seed = _signal + ('%0x' % getrandbits(128 - 32))
                    prefix = ADDRESS + seed
                # print("node heavy", node.heavy)
                if node.heavy:
                    possibles = [nonce for nonce in try_arr if
                                 mining_condition in (
                                     mining.anneal3(mining.MMAP, _inner(prefix + nonce + blockhash)))]
                else:
                    possibles = [nonce for nonce in try_arr if
                                 mining_condition in (
                                     mining.anneal3_regnet(mining.MMAP, _inner(prefix + nonce + blockhash)))]
                if possibles:
                    nonce = possibles[0] if new_pow else seed + possibles[0]
                    node.logger.app_log.warning("Generate got a block in {} tries len {}".format(i, len(possibles)))
                    # assemble block with mp data
                    txs = []
                    for i in range(TX_PER_BLOCK):
                        if not len(mempool_txs):
                            break
                        txs.append(mempool_txs.pop(0))
                    block_send = []
                    removal_signature = []
                    for mpdata in txs:
                        transaction = (
                            str(mpdata[0]), str(mpdata[1][:56]), str(mpdata[2][:56]), '%.8f' % float(mpdata[3]),
                            str(mpdata[4]), str(mpdata[5]), str(mpdata[6]),
                            str(mpdata[7]))  # create tuple
                        # node.logger.app_log.warning transaction
                        block_send.append(transaction)  # append tuple to list for each run
                        removal_signature.append(str(mpdata[4]))  # for removal after successful mining
                    # claim reward
                    block_timestamp = '%.2f' % time.time()
                    # consensus rejects a block not strictly newer than its parent (digest: ts <= prev). Fast
                    # back-to-back generation can land two blocks in the same 10 ms, so wait for the next tick.
                    from decimal import Decimal
                    _prev = getattr(node, "last_block_timestamp", None)
                    while _prev is not None and Decimal(block_timestamp) <= Decimal(_prev):
                        time.sleep(0.005)
                        block_timestamp = '%.2f' % time.time()
                    # doc/41: post-fork the coinbase is PoW-authorized (never signed). nonce -> freed
                    # signature slot, the readiness signal (or "") -> freed public_key slot, and
                    # operation+openfield left empty (free-form). Pre-fork: RSA-signed (legacy).
                    if new_pow:
                        block_send.append((str(block_timestamp), str(ADDRESS[:56]), str(ADDRESS[:56]),
                                           '%.8f' % float(0), str(nonce), str(commitment), "", ""))  # doc/41 coinbase
                    else:
                        # frozen 6-field signing buffer via the single consensus authority (byte-identical
                        # to the old inline str((...)).encode())
                        hash = SHA.new(bismuth_serialize.signature_buffer(
                            str(block_timestamp), str(ADDRESS[:56]), str(ADDRESS[:56]),
                            '%.8f' % float(0), "0", str(nonce)))
                        signer = PKCS1_v1_5.new(KEY)
                        signature_enc = base64.b64encode(signer.sign(hash))
                        block_send.append((str(block_timestamp), str(ADDRESS[:56]), str(ADDRESS[:56]), '%.8f' % float(0),
                                           str(signature_enc.decode("utf-8")), str(PUBLIC_KEY_B64ENCODED.decode("utf-8")),
                                           "0", str(nonce)))  # mining reward tx
                    node.logger.app_log.warning("Block to send: {}".format(block_send))
                    # calc hash

                    new_hash = DIGEST_BLOCK(node, [block_send], None, 'regtest',  db_handler)
                    # post block to self or better, send to db to make sure it is. when we add the next one?
                    # use a link to the block digest function
                    # embed at mot TX_PER_BLOCK txs from the mp
                    return new_hash

    except Exception as e:
        node.logger.app_log.warning(e)
        exc_type, exc_obj, exc_tb = sys.exc_info()
        fname = os.path.split(exc_tb.tb_frame.f_code.co_filename)[1]
        node.logger.app_log.warning("{} {} {}".format(exc_type, fname, exc_tb.tb_lineno))


def command(sdef, data, blockhash, node, db_handler):
    try:
        node.logger.app_log.warning("Regnet got command {}".format(data))
        if data == 'regtest_generate':
            how_many = int(connections.receive(sdef))
            node.logger.app_log.warning("regtest_generate {} {}".format(how_many, blockhash))
            mempool_txs = mp.MEMPOOL.transactions()
            for i in range(how_many):
                blockhash = generate_one_block(blockhash, mempool_txs, node, db_handler)
            connections.send(sdef, 'OK')
        elif data == 'regtest_mine':
            # drive the REAL solo miner (miner.py): it builds a block with the pending mempool txs + the
            # hf2 coinbase and mines the dual-algo Heavy3 — the exact
            # code path used on mainnet. This is how we regnet-test the actual miner, not the regnet-only
            # generator above.
            how_many = int(connections.receive(sdef))
            import miner
            for _ in range(how_many):
                miner.generate_block(node, db_handler)
            connections.send(sdef, 'OK')
        elif data == 'regtest_powcheck':
            # verify the DUAL-algo PoW runs both ways inside the node (which has the Heavy3 mmap): the same
            # input under sha224 vs blake2b yields different difficulties across a few samples.
            old_vals, new_vals = [], []
            for n in ("a1", "b2", "c3", "d4"):
                old_vals.append(mining.diffme_heavy3(node.keys.address, n, blockhash, new_pow=False))
                new_vals.append(mining.diffme_heavy3(node.keys.address, n, blockhash, new_pow=True))
            connections.send(sdef, "{}|{}".format(",".join(map(str, old_vals)), ",".join(map(str, new_vals))))
        elif data == 'regtest_rollback':
            # REGNET-ONLY test helper: drive the REAL chain rollback so the reorg path (ledger + all
            # auxiliary stores) is exercised end-to-end. Destructive — hence this dispatcher is regnet-
            # gated and we re-check is_regnet here (defence-in-depth: a rollback command must never be
            # reachable on a live chain).
            below = int(connections.receive(sdef))
            if getattr(node, "is_regnet", False):
                from decimal import Decimal
                import chain_ops
                chain_ops.rollback(node, db_handler, below)
                # reflect the new tip in the node's height pointers (a resync does this in production)
                node.hdd_block = below - 1
                node.last_block = below - 1
                row = db_handler.store.coinbase(below - 1)
                if row:
                    node.last_block_timestamp = Decimal(row[1])
                    node.last_block_hash = row[7]
            connections.send(sdef, 'OK')
    except Exception as e:
        node.logger.app_log.warning(e)
        exc_type, exc_obj, exc_tb = sys.exc_info()
        fname = os.path.split(exc_tb.tb_frame.f_code.co_filename)[1]
        node.logger.app_log.warning("{} {} {}".format(exc_type, fname, exc_tb.tb_lineno))


def init(app_log):
    # Empty peers — unless the multi-node harness seeds them (BISMUTH_REGNET_PEERS_SEED="ip:port,ip:port";
    # together with BISMUTH_REGNET_PEERING=1 the regnet node dials them and answers "hello", so two or more
    # regnet nodes can peer over the real socket protocol — the fork-resolution / reorg harness, doc/47).
    _seed = {}
    for entry in (os.environ.get("BISMUTH_REGNET_PEERS_SEED", "") or "").split(","):
        entry = entry.strip()
        if entry:
            ip, port = entry.rsplit(":", 1)
            _seed[ip.strip()] = port.strip()
    with open(REGNET_PEERS, 'w') as f:
        f.write(json.dumps(_seed))
    with open(REGNET_SUGGESTED_PEERS, 'w') as f:
        f.write(json.dumps(_seed))
    # Regnet starts a FRESH chain at every boot by design. BISMUTH_REGNET_KEEP=1 is a test-only
    # escape (tests/fork_transition_smoke.py) that keeps an existing regnet chain across a restart,
    # so live restart/replay continuity — e.g. the hf2 transition and its lock-in replay — can be
    # exercised against a real node. Default behaviour (no env var / no existing DB) is unchanged.
    if os.environ.get("BISMUTH_REGNET_KEEP") and os.path.isdir(_store_dirs()[0]):
        app_log.warning("Regnet: BISMUTH_REGNET_KEEP set — keeping the existing regnet chain")
        return
    # wipe the previous regnet chain (the node seeds the genesis block into a fresh ledger at startup)
    import shutil
    for remove_me in _store_dirs():
        if os.path.isdir(remove_me):
            shutil.rmtree(remove_me)
    # the fork lock-in sidecar MUST die with the chain it was derived from: a stale lock-in against a
    # freshly-wiped regnet chain is the same chain/lock-in inconsistency as the 2026-06-09 regnet->
    # mainnet bleed, just intra-regnet (the node would boot a brand-new chain with hf2 already
    # "active"). Namespacing keeps this strictly regnet-scoped (fork_lockin-regmode.db.json).
    try:
        import fork as _fork
        _lock = _fork.lockin_path(REGNET_DB)
        if os.path.exists(_lock):
            os.remove(_lock)
    except Exception:
        pass
    # Here, we do not have the keys info yet.
