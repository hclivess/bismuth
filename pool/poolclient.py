"""Work source shared by every external miner: the CPU pool miner (pool/optihash) and the GPU miners
(gpuminer/optihash.py CUDA, gpuminer/opencl_alt OpenCL).

``PoolClient`` speaks the pool's HTTP protocol (GET /work, POST /share); ``SoloClient`` offers the same two calls
over a node's REST API, building the block itself (blocktemplate.py). ``Miner`` drives a GPU backend: it polls
for work, keeps the jobs of the current tip, re-checks every candidate with the consensus function and submits.

A pool-only miner needs just this file and mining_heavy3.py; solo mode also needs blocktemplate.py and the
repo root.
"""
import http.client
import json
import logging
import os
import sys
import threading
import time
from collections import OrderedDict, namedtuple

_HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (_HERE, os.path.dirname(_HERE)):
    if _p not in sys.path:
        sys.path.append(_p)

log = logging.getLogger("poolclient")

POLL = 2             # seconds between two looks at the pool / the node
JOB_REFRESH = 10     # solo: seconds after which the block template is rebuilt
MAX_JOBS = 64
TOR_PROXY = ("127.0.0.1", 9050)

# blockhash: the hashed suffix; prev_hash: the previous block hash, whose leading bits the result must contain
# (both are the same hash pre-fork); diff: what to submit; netdiff: a block.
Work = namedtuple("Work", "blockhash diff netdiff address cb_prefix new_pow prev_hash height")


class Refused(RuntimeError):
    """The server answered, and the answer is no."""


def parse_work(d):
    """A pool's /work reply -> Work. Raises on anything a miner could not mine."""
    new_pow = bool(d.get("new_pow", False))
    blockhash = str(d["blockhash"])
    if len(blockhash) not in (56, 64) or set(blockhash) - set("0123456789abcdef"):
        raise ValueError("the pool sent a malformed blockhash: %r" % blockhash[:80])
    prev_hash = str(d.get("prev_hash") or blockhash)
    if len(prev_hash) not in (56, 64) or set(prev_hash) - set("0123456789abcdef"):
        raise ValueError("the pool sent a malformed prev_hash: %r" % prev_hash[:80])
    # post-fork (doc/41) the nonce is bare; the signal is part of the block the hash commits to
    return Work(blockhash, int(d["diff"]), int(d["netdiff"]), str(d["pool_address"]),
                "" if new_pow else str(d.get("cb_prefix") or ""), new_pow,
                prev_hash, int(d.get("height") or 0))


def prefilter(work, max_chars=56):
    """The leading hex characters of the previous hash to look for in the annealed one: 8 bits of difficulty are one
    character. A filter only, ``share_diff`` decides. (The rule also counts bit matches that do not start on a
    character boundary; those are possible for few hashes, all but unknown at real difficulties, and skipped.)"""
    return work.prev_hash[:min(max_chars, max(1, work.diff // 8))]


def share_diff(work, nonce):
    """The nonce's real difficulty, by the function the node and the pool use."""
    import mining_heavy3
    return mining_heavy3.diffme_heavy3(work.address, nonce, work.blockhash, new_pow=work.new_pow,
                                       pattern=work.prev_hash)


def valid_nonce(nonce):
    """The pool's nonce format (blocktemplate.valid_nonce): it wants at least one of a-f."""
    return 0 < len(nonce) <= 128 and nonce.isascii() and nonce.isalnum() and any(c in "abcdef" for c in nonce)


def _is_local(host):
    return host == "localhost" or host == "::1" or host.startswith("127.")


class _Http:
    """JSON over HTTP to one server, through the local Tor proxy when asked (never for a local server)."""

    def __init__(self, host, port, tor=False):
        self.host, self.port = str(host), int(port)
        self.tor = bool(tor) and not _is_local(self.host)
        if self.tor:
            import socks                     # PySocks; missing = fail now rather than connect in the clear
            self._socks = socks

    def request(self, method, path, body=None, timeout=10):
        conn = http.client.HTTPConnection(self.host, self.port, timeout=timeout)
        try:
            if self.tor:
                socks = self._socks
                conn.sock = socks.create_connection((self.host, self.port), timeout, proxy_type=socks.SOCKS5,
                                                    proxy_addr=TOR_PROXY[0], proxy_port=TOR_PROXY[1])
            data = None if body is None else json.dumps(body).encode("utf-8")
            conn.request(method, path, body=data, headers={"Content-Type": "application/json"} if data else {})
            resp = conn.getresponse()
            raw = resp.read()
            if resp.status != 200:
                raise Refused("%s %s: HTTP %d %s" % (method, path, resp.status,
                                                     raw[:200].decode("utf-8", "replace")))
            return json.loads(raw)
        finally:
            conn.close()

    def post_retry(self, path, body, timeout=10):
        """POST something that is safe to send twice, trying again when the connection fails."""
        for attempt in (1, 2, 3):
            try:
                return self.request("POST", path, body, timeout)
            except (OSError, http.client.HTTPException):
                if attempt == 3:
                    raise
                time.sleep(0.5 * attempt)


class PoolClient:
    def __init__(self, host, port, miner_address, name, workers=1, tor=False):
        self.http = _Http(host, port, tor)
        self.miner_address, self.name, self.workers = miner_address, name, workers

    def get_work(self):
        return parse_work(self.http.request("GET", "/work"))

    def submit(self, work, nonce, real_diff, rate=0, worker="1"):
        """Submit one share; the pool's reply dict (it credits a nonce once, so a retry is harmless)."""
        share = {"miner_address": self.miner_address, "block_timestamp": "%.2f" % time.time(), "nonce": nonce,
                 "blockhash": work.blockhash, "netdiff": work.netdiff, "sdiff": real_diff, "rate": rate,
                 "worker_base": self.name, "workers": self.workers, "worker_num": str(worker)}
        return self.http.post_retry("/share", share)


class SoloClient:
    """Mine for ``address`` on a node's REST API (needs ``rest_api_write = true`` there for POST /api/block).

    ``sign(timestamp, address, recipient, amount, operation, openfield)`` RSA-signs the pre-fork coinbase;
    post-fork the coinbase is unsigned and no key is needed."""

    def __init__(self, host, port, address, sign=None, signal="", tor=False):
        import blocktemplate
        self._bt = blocktemplate
        self.http = _Http(host, port, tor)
        self.address, self.sign, self.signal = address, sign, signal
        self._lock = threading.Lock()
        self._jobs = OrderedDict()           # blockhash -> (Work, Template), newest last, one tip only
        self._built = 0.0
        self._difficulty = blocktemplate.NetworkDifficulty()
        self._bare_parent = None             # after a refused block: no mempool txs on this parent

    def _get(self, path):
        return self.http.request("GET", "/api" + path)

    def get_work(self):
        tip_hash = self._get("/status").get("last_block_hash")
        with self._lock:
            if self._jobs:
                work = next(reversed(self._jobs.values()))[0]
                if work.prev_hash == tip_hash and time.monotonic() - self._built < JOB_REFRESH:
                    return work
        tip = self._bt.read_tip(self._get)
        known, fork_height = self._bt.read_fork_height(self._get)
        if not known:
            raise ValueError("the node is still computing its fork state")
        new_pow = fork_height is not None and tip.height + 1 >= fork_height
        if not new_pow and self.sign is None:
            raise ValueError("solo mining before the fork needs an unencrypted RSA wallet to sign the coinbase")
        network = self._difficulty.read(self._get, tip)
        template = self._bt.build(self._get, self.address, tip, new_pow, self.signal,
                                  with_txs=tip.hash != self._bare_parent)
        diff = self._bt.required(network, template)
        work = Work(template.work_hash, diff, diff, template.address, template.cb_prefix, new_pow, tip.hash,
                    tip.height + 1)
        with self._lock:
            if self._jobs and next(iter(self._jobs.values()))[0].prev_hash != tip.hash:
                self._jobs.clear()
            self._jobs.pop(work.blockhash, None)
            self._jobs[work.blockhash] = (work, template)
            while len(self._jobs) > MAX_JOBS:
                self._jobs.popitem(last=False)
            self._built = time.monotonic()
        return work

    def submit(self, work, nonce, real_diff, rate=0, worker="1"):
        with self._lock:
            template = self._jobs.get(work.blockhash, (None, None))[1]
        if template is None:
            return {"accepted": False, "reason": "stale job"}
        block = template.finish(nonce, sign=self.sign)
        reply = self.http.post_retry("/api/block", {"block": [block]}, timeout=60)
        with self._lock:
            if reply.get("accepted"):
                self._jobs.clear()           # the tip moved
            else:
                self._jobs.pop(work.blockhash, None)
                self._bare_parent, self._built = template.parent_hash, 0.0
        return reply


def load_signer(wallet_file):
    """``(address, sign)`` from an RSA wallet.der; ``sign`` is None when the wallet is encrypted."""
    import essentials
    import wallet_helpers
    key, _pub, _priv, _enc, unlocked, pub_b64, address, _file = wallet_helpers.keys_load_new(wallet_file)
    if not unlocked:
        return address, None
    return address, lambda *fields: essentials.sign_rsa(*fields, key, pub_b64)


class Miner:
    """Runs a GPU backend against a client.

    The backend provides ``update(work)`` (mine this from now on), ``candidates(timeout)`` (a list of
    ``(blockhash, nonce)`` found since the last call) and ``hashes()`` (hashes done since the last call)."""

    def __init__(self, client, backend, report_every=10):
        self.client, self.backend, self.report_every = client, backend, report_every
        self.running = True
        self.rate = 0                        # kh/s, as the pool's statistics expect it
        self.accepted = self.rejected = 0
        self.work = None
        self._jobs, self._lock, self._wake = OrderedDict(), threading.Lock(), threading.Event()
        self._sent = set()
        self._retry = []                     # (when, blockhash, nonce) of solutions that could not be submitted

    def refresh(self):
        """Ask for work; hand anything new to the backend. True when the job changed."""
        work = self.client.get_work()
        if work == self.work:
            return False
        with self._lock:
            if self.work is None or work.prev_hash != self.work.prev_hash:
                self._jobs.clear()           # jobs on an old tip are worthless; older ones on this tip are not
                self._sent.clear()
                log.info("New block %s: height %s, share difficulty %s, network %s, %s", work.prev_hash[:10],
                         work.height, work.diff, work.netdiff, "blake2b" if work.new_pow else "sha224")
            self._jobs[work.blockhash] = work
            while len(self._jobs) > MAX_JOBS:
                self._jobs.popitem(last=False)
        self.backend.update(work)
        self.work = work                     # only now: a backend that failed gets this work again
        return True

    def _poll(self):
        while self.running:
            try:
                self.refresh()
            except Exception as e:
                log.error("Could not get work: %s", e)
            self._wake.wait(POLL)
            self._wake.clear()

    def handle(self, blockhash, nonce):
        """Check one candidate and submit it when it is good enough. Returns the reply, or None if not sent."""
        with self._lock:
            work = self._jobs.get(blockhash)
        if work is None or (blockhash, nonce) in self._sent:
            return None
        real = share_diff(work, nonce)
        if real < work.diff or not valid_nonce(nonce):
            log.debug("Candidate %s has difficulty %s < %s", nonce, real, work.diff)
            return None
        self._sent.add((blockhash, nonce))
        try:
            return self._submit(work, nonce, real)
        except Exception:
            self._sent.discard((blockhash, nonce))
            self._retry.append((time.monotonic() + POLL, blockhash, nonce))     # dropped once its job is gone
            raise

    def _submit(self, work, nonce, real):
        log.info("Solution found: difficulty %s (share %s, network %s)", real, work.diff, work.netdiff)
        reply = self.client.submit(work, nonce, real, rate=self.rate)
        if reply.get("accepted"):
            self.accepted += 1
            log.info("Accepted: %s", reply)
        else:
            self.rejected += 1
            log.warning("Rejected: %s", reply)
        if real >= work.netdiff or not reply.get("accepted"):
            self._wake.set()                 # a new block, or we are behind: look for new work now
        return reply

    def step(self, timeout=0.25):
        now = time.monotonic()
        due = [r[1:] for r in self._retry if r[0] <= now]
        self._retry = [r for r in self._retry if r[0] > now]
        for blockhash, nonce in due + list(self.backend.candidates(timeout)):
            try:
                self.handle(blockhash, nonce)
            except Exception as e:
                log.error("Could not submit: %s", e)

    def run(self):
        threading.Thread(target=self._poll, daemon=True).start()
        last = time.monotonic()
        while self.running:
            self.step()
            now = time.monotonic()
            if now - last >= self.report_every:
                hashes = self.backend.hashes()
                self.rate, last = int(hashes / (now - last) / 1000), now
                log.info("%.2f Mh/s, %d accepted, %d rejected", self.rate / 1000, self.accepted, self.rejected)

    def stop(self):
        self.running = False
        self._wake.set()
