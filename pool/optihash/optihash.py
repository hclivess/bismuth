# optihash.py v 0.40 to be used with Python3.5 or better
# Optimized CPU-miner for Optipoolware based pool mining only
# Copyright Hclivess, Primedigger, Maccaspacca, SylvainDeaure 2017
# .

import time, sys, os, logging
from multiprocessing import Event, Process, freeze_support, Queue
from random import getrandbits
from hashlib import sha224, blake2b   # hf2: dual-algo Heavy3 inner hash (sha224 pre-fork, blake2b post-fork)

# The miner talks to the pool over HTTP (pool/poolclient.py, shared with the GPU miners) and needs the node's
# `mining_heavy3` (the Heavy3 PoW); both are found in-repo. A standalone miner keeps mining_heavy3,
# poolclient.py and the Heavy3 binary alongside the executable.
_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
for _p in (_ROOT, os.path.join(_ROOT, "pool")):
    if _p not in sys.path:
        sys.path.insert(0, _p)
import mining_heavy3 as mining
import poolclient

__version__ = '0.4.0'

# load config (miner.toml — stdlib tomllib; typed, resolved next to this script)
import tomllib
with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "miner.toml"), "rb") as _f:
    _mc = tomllib.load(_f)
port = _mc["port"]
mining_ip_conf = _mc["mining_ip"]
mining_threads_conf = _mc["mining_threads"]
tor_conf = int(_mc.get("tor", 0))
self_address = _mc["miner_address"]
nonce_time = max(1, min(int(_mc["nonce_time"]), 60))    # longer rounds would miss a falling difficulty
mname = _mc["miner_name"]
hashcount = int(_mc["hashcount"])
# load config

# Logger (no raw print anywhere). Console output for the miner; worker processes inherit this on fork,
# and re-run this on spawn (Windows), so every process logs consistently.
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
app_log = logging.getLogger("optihash")

# NOTE: the old standalone diffme() + bin_convert_orig() were removed — they were dead (their only call
# sites were commented out) and hardcoded sha224, a post-hf2 wrong-algo footgun. The authoritative diff
# check is mining_heavy3.diffme_heavy3(..., new_pow=) (the SAME function the node consensus uses).


def miner(q, work, hq, thr, dh, stop=None):
    """Mine ``work`` for nonce_time seconds, or until ``stop`` (an Event) is set because the tip moved."""
    process_mmap = False
    if not mining.RND_LEN:
        mining.mining_open()
        process_mmap = True
    client = _client(thr)
    h1 = 0
    try:
        tries = 0
        try_arr = [('%0x' % getrandbits(32)) for i in range(nonce_time*hashcount)]
        mining_condition = poolclient.prefilter(work)
        # The Heavy3 inner hash: sha224 pre-fork, blake2b (28-byte digest) post-fork. Chosen once so the hot
        # pre-filter below stays branch-free. Mirrors mining_heavy3.diffme_heavy3.
        _pow_digest = (lambda b: blake2b(b, digest_size=28).digest()) if work.new_pow else \
            (lambda b: sha224(b).digest())
        timeout = time.time() + nonce_time
        while time.time() < timeout and not (stop and stop.is_set()):
            try:
                t1 = time.time()
                tries = tries + 1
                # generate the "address" of a random backyard that we will sample in this try; pre-fork the
                # pool's cb_prefix (the fork signal) goes in front, as part of the coinbase openfield
                seed = work.cb_prefix + ('%0x' % getrandbits(128-32))
                # this part won't change, so concat once only
                prefix = work.address + seed
                # This is where the actual hashing takes place
                possibles = [nonce for nonce in try_arr if
                             mining_condition in (mining.anneal3(mining.MMAP, int.from_bytes(
                                 _pow_digest((prefix + nonce + work.blockhash).encode("utf-8")), 'big')))]
                h1 = int(len(try_arr) / max(time.time() - t1, 1e-6) / 1000)
                for nonce in possibles:
                    nonce = seed + nonce
                    xdiffx = poolclient.share_diff(work, nonce)      # full-precision recheck
                    if xdiffx < work.diff or not poolclient.valid_nonce(nonce):
                        continue
                    app_log.info("Thread {} solved work in {} cycles ({} kh/s)".format(q, tries, h1))
                    tries = 0
                    try:
                        app_log.info("Pool reply: {}".format(client.submit(work, nonce, xdiffx, rate=dh, worker=q)))
                    except Exception as e:
                        app_log.error("Could not submit solution to pool: {}".format(e))
            except Exception as e:
                # don't re-raise: a stray iteration error must not kill the worker for the rest of the round
                app_log.warning("Worker iteration error: {}".format(e))
                time.sleep(0.1)
    finally:
        hq.put(h1)
        if process_mmap:
            mining.mining_close()


def _client(thr):
    return poolclient.PoolClient(mining_ip_conf, port, self_address, mname, workers=thr, tor=tor_conf == 1)


def _wait(client, work, seconds, stop):
    """Sleep out the round, but stop the workers as soon as the pool's tip has moved."""
    end = time.time() + seconds
    while time.time() < end:
        time.sleep(min(poolclient.POLL, max(0.0, end - time.time())))
        try:
            if client.get_work().prev_hash != work.prev_hash:
                stop.set()
                return
        except Exception as e:
            app_log.warning("Could not poll the pool: {}".format(e))


def runit(rounds=None):
    """Fetch work, mine it in mining_threads processes, repeat (``rounds`` times; forever by default)."""
    dh = 0
    hq = Queue()
    thr = int(mining_threads_conf)
    client = _client(thr)

    while rounds is None or rounds > 0:
        rounds = rounds and rounds - 1
        try:
            work = client.get_work()
            stop = Event()
            procs = []
            for q in range(thr):
                p = Process(target=miner, args=(str(q + 1), work, hq, thr, dh, stop))
                p.daemon = True
                p.start()
                procs.append(p)
            app_log.info("{} miners searching for solutions at difficulty {} and condition {}".format(
                thr, work.diff, poolclient.prefilter(work)))

            _wait(client, work, nonce_time, stop)

            # timeout-bounded so a dead/exited worker that never put a rate can't block runit() forever
            results = []
            for _ in procs:
                try:
                    results.append(int(hq.get(timeout=5)))
                except Exception:
                    results.append(0)
            for p in procs:
                p.join(timeout=5)
                p.terminate()
            dh = sum(results)
            app_log.info("Current total hash rate is {} kh/s".format(str(dh)))

        except Exception as e:
            app_log.error("Unable to reach pool ({}); check your connection or IP settings".format(e))
            time.sleep(1)


if __name__ == '__main__':
    freeze_support()  # must be this line, don't move ahead

    mining.mining_open()
    try:
        runit()
    finally:
        mining.mining_close()
