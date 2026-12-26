# optipoolware.py v 0.397 to be used with Python3.5 or later
# Bismuth pool mining software
# Copyright Hclivess, Maccaspacca 2017, 2018
# for license see LICENSE file
# .

import sys, os
# the node's modules live in the repo root, one level above this file
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import connections, time, options, log, socks, essentials, math
from collections import OrderedDict
from decimal import Decimal
from http.server import BaseHTTPRequestHandler   # miner<->pool is HTTP now
from urllib.parse import quote, urlparse
from Cryptodome.PublicKey import RSA
import threading
import json

import logging
import mining_heavy3 as mining
from api_common import BoundedThreadingHTTPServer, HANDLER_TIMEOUT
import blocktemplate
import pool_store

config = options.Get()
config.read()
port = config.port
node_ip_conf = config.node_ip
#tor_conf = config.tor
debug_level_conf = config.debug_level
version = config.version

# Logger up-front so every line in this module goes through it (no raw print anywhere).
# File log via the node's log factory; a stdout StreamHandler mirrors INFO+ to the console.
app_log = log.log("pool.log", debug_level_conf)
ch = logging.StreamHandler(sys.stdout)
ch.setLevel(logging.INFO)
ch.setFormatter(logging.Formatter('%(asctime)s %(funcName)s(%(lineno)d) %(message)s'))
app_log.addHandler(ch)

if version == "testnet":
    port = "2829"
    m_peer_file = "peers_test.txt"
else:
    m_peer_file = "peers.txt"

app_log.info("Peers file: {}".format(m_peer_file))

key, public_key_readable, private_key_readable, encrypted, unlocked, public_key_hashed, address, keyfile = essentials.keys_load("privkey.der", "pubkey.der")

app_log.info("Pool Address: {}".format(address))

# load config (pool.toml — stdlib tomllib; typed, with defaults)
import tomllib
_pool_cfg = {}
try:
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "pool.toml"), "rb") as _f:
        _pool_cfg = tomllib.load(_f)
except Exception as e:
    app_log.warning("pool.toml not loaded ({}); using defaults".format(e))
mdiff = int(_pool_cfg.get("mine_diff", 65))
min_payout = float(_pool_cfg.get("min_payout", 1))
pool_fee = float(_pool_cfg.get("pool_fee", 0))
alt_fee = float(_pool_cfg.get("alt_fee", 0))
w_time = int(_pool_cfg.get("worker_time", 10))
alt_add = str(_pool_cfg.get("alt_add", "92563981cc1e70d160c176edf368ea4bbc1d8d5ba63aceee99ef6ebd"))
# hf2 pubkey-by-reference (doc/40): a pool pays from ONE RSA address thousands of times, so its ~736-byte
# base64 pubkey on every payout is the single biggest per-tx wire waste. When this is on AND the node
# confirms the pool address is registered (a prior confirmed payout), omit the pubkey (public_key="") and
# let the node resolve it by address. Default OFF + fail-closed: carry inline whenever unsure.
pubkey_by_reference = bool(_pool_cfg.get("pubkey_by_reference", False))

# --- hf2 fork awareness (doc/18-D / doc/39 / doc/41) ----------------------------------------------
# Mirror the node's miner._new_pow + _coinbase_prefix WITHOUT a node object, by reading the node's REST
# fork view (/api/fork). Until the fork activates new_pow stays False so the pool behaves EXACTLY as
# pre-hf2. cb_prefix is the optional "hf2" fork-readiness signal (the node's own fork_signal config flag):
# pre-fork it is folded into the coinbase openfield/nonce; post-fork it rides in the coinbase public_key
# slot (or ""). Nothing else is committed there.
import fork
import urllib.error
import urllib.request

# ALL node communication is over the node's REST API (doc/15) — no legacy socket calls to the node.
# Requires the node started with rest_api=True (reads) + rest_api_write=True (payout + block submit).
REST_PORT = int(getattr(config, "rest_api_port", 5659))
REST_BASE = "http://%s:%d/api" % (node_ip_conf, REST_PORT)


def _node_get(path, timeout=10):
    with urllib.request.urlopen(REST_BASE + path, timeout=timeout) as _r:
        return json.load(_r)


def _node_post(path, body, timeout=15):
    _req = urllib.request.Request(REST_BASE + path, data=json.dumps(body).encode("utf-8"),
                                  headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(_req, timeout=timeout) as _r:
        return json.load(_r)


new_pow = False        # blake2b Heavy3 active for the block being mined?
cb_prefix = ""         # optional fork signal: fork.FORK2_SIGNAL ("hf2") or ""
new_hash = None        # the node's tip hash (set by refresh()); jobs built on another parent are stale
new_diff = None        # current network difficulty (set by refresh())
new_time = 0.0         # timestamp of the node's tip block (set by refresh(); paydb skips payouts while stale)

MAX_SHARE_BODY = 16384      # bytes: a share is a small JSON object; refuse anything larger (memory DoS)
TIP_POLL = 1                # seconds between the cheap tip checks (jobs are rebuilt every worker_time)
JOB_TTL = max(120, 6 * w_time)   # seconds a job stays valid for shares and blocks while its parent is the tip
MAX_JOBS = 64               # upper bound of remembered jobs
MAX_CONNECTIONS = 1024      # concurrent miner connections; many miners may share one address (NAT, Tor exit)
MAX_CONNECTIONS_PER_IP = 256


class _Job:
    """One unit of work: a block template (blocktemplate.Template) and the difficulty a block made from it needs.
    ``seen`` holds the nonces already credited on its work hash."""
    __slots__ = ("template", "diff", "created", "seen")

    def __init__(self, template, diff, seen):
        self.template, self.diff, self.created, self.seen = template, int(diff), time.time(), seen


_jobs = OrderedDict()       # work hash -> _Job, oldest first
_seen = {}                  # work hash -> nonces credited on it. Outlives the jobs: kept until the tip changes,
_seen_parent = None         # because pre-fork every job of a tip has the same work hash
_jobs_lock = threading.Lock()
_wake = threading.Event()   # set to refresh at once (a block was found or refused)
_fork_state = None          # last (fork_height,) the node confirmed; None = never confirmed
_built = 0.0                # when the newest job was built
_difficulty = blocktemplate.NetworkDifficulty()
_bare_parent = None         # after a refused block: build without mempool txs on this parent


def _refresh_fork_state(tip_height):
    """Set new_pow + cb_prefix for the block after ``tip_height`` from the node's REST fork view. Returns
    False while the fork state was never confirmed. A node that is unreachable or still computing keeps the
    last known state: guessing "pre-fork" would hand out work every post-fork node refuses."""
    global new_pow, cb_prefix, _fork_state
    try:
        known, fh = blocktemplate.read_fork_height(_node_get)
        if known:
            _fork_state = (fh,)
    except Exception as e:
        app_log.warning("Could not read the fork state: {}".format(e))
    if _fork_state is None:
        return False
    fh = _fork_state[0]
    new_pow = fh is not None and (int(tip_height) + 1) >= fh
    cb_prefix = fork.FORK2_SIGNAL if getattr(config, "fork_signal", False) else ""
    return True


def _add_job(template, diff):
    """Publish ``template`` as the current work; drop jobs that can no longer be used."""
    global _seen_parent
    now = time.time()
    with _jobs_lock:
        if template.parent_hash != _seen_parent:
            _seen.clear()
            _seen_parent = template.parent_hash
        job = _Job(template, diff, _seen.setdefault(template.work_hash, set()))
        _jobs.pop(template.work_hash, None)      # pre-fork the work hash is the parent: same work, fresher block
        _jobs[template.work_hash] = job
        for h in [h for h, j in _jobs.items()
                  if j.template.parent_hash != template.parent_hash or now - j.created > JOB_TTL]:
            del _jobs[h]
        while len(_jobs) > MAX_JOBS:
            _jobs.popitem(last=False)
    return job


def _usable(job):
    return job.template.parent_hash == new_hash and time.time() - job.created <= JOB_TTL


def _find_job(work_hash):
    with _jobs_lock:
        job = _jobs.get(work_hash)
        return job if job is not None and _usable(job) else None


def _current_job():
    with _jobs_lock:
        job = next(reversed(_jobs.values()), None)
        return job if job is not None and _usable(job) else None


def refresh(force=False):
    """One worker tick: build a new job when the tip moved, worker_time elapsed or ``force``. Returns True
    when a job was built."""
    global new_diff, new_hash, new_time, _built
    st = _node_get("/status")
    now = time.time()
    if not force and st.get("last_block_hash") == new_hash and _current_job() and 0 <= now - _built < w_time:
        return False
    tip = blocktemplate.read_tip(_node_get)
    network = _difficulty.read(_node_get, tip)      # raises -> no new work, tried again at the next tick
    if not _refresh_fork_state(tip.height):
        app_log.warning("The node does not know its fork state yet; no work until it does")
        return False
    if new_hash != tip.hash:
        app_log.warning("New tip {} at height {}".format(tip.hash, tip.height))
    # the TIP BLOCK's timestamp feeds paydb's "node over 5 mins out" guard: the chain's freshness, not a clock.
    # Jobs on an older tip are stale from here.
    new_hash, new_time, new_diff = tip.hash, float(tip.timestamp), math.floor(network)
    template = blocktemplate.build(_node_get, address, tip, new_pow, cb_prefix, with_txs=tip.hash != _bare_parent)
    diff = blocktemplate.required(network, template)
    _add_job(template, diff)
    _built = now
    app_log.warning("New job {}: height {}, difficulty {}, {} tx(s)".format(
        template.work_hash, tip.height + 1, diff, len(template.txs)))
    return True

def percentage(percent, whole):
    return int((percent * whole) / 100)

# the pool's own state (shares / archive / nonce guard): ONE LMDB env, opened once per process
_store = None


def get_store():
    global _store
    if _store is None:
        _store = pool_store.PoolStore(pool_store.DEFAULT_PATH)
        app_log.warning("Pool store open: {}".format(os.path.abspath(pool_store.DEFAULT_PATH)))
    return _store


def checkdb():
    return get_store().has_shares()

# payout processing

PAGE = 500              # rows per /address/{a}/transactions request (the node's maximum)
PAGE_OVERLAP = 20       # rows read again on the next page, so a small reorg between two pages hides nothing
WALK_SPAN = 100         # blocks per /blocks/range request


def _pool_rewards(since, paid_to):
    """Every block reward the pool address earned and has not distributed yet, as {height: Decimal}: those
    above height ``paid_to``, or (before the first recorded payout) those not older than ``since``.
    Pages through the whole address history; raises on any failed read, so a payout never works from a
    partial list."""
    rewards = {}

    def take(row):
        """Count one row; True once it is old enough to stop."""
        height = row.get("block_height")
        if paid_to is not None and height is not None:
            if int(height) <= paid_to:
                return True
        elif float(row.get("timestamp") or 0) < since:
            return True
        reward = Decimal(str(row.get("reward") or 0))
        if reward > 0:
            rewards[int(height) if height is not None else (row.get("signature"), row.get("timestamp"))] = reward
        return False

    offset, lowest = 0, None
    while True:
        r = _node_get("/address/%s/transactions?limit=%d&offset=%d" % (address, PAGE, offset))
        rows = r.get("transactions", [])
        done = False
        for row in rows:                    # newest first
            # before the first payout only reward rows can end the scan: an ordinary tx is stamped by its
            # sender and may be much older than the block that carries it
            stop = take(row) if (float(row.get("reward") or 0) != 0 or paid_to is not None) else False
            done = done or stop
            if row.get("block_height") is not None:
                h = int(row["block_height"])
                lowest = h if lowest is None else min(lowest, h)
        if done or len(rows) < PAGE:
            return rewards
        if r.get("offset") != offset:
            break                           # this node has no paging: walk the blocks instead
        offset += PAGE - PAGE_OVERLAP

    hi = lowest                             # the lowest block may be cut off mid-page: read it again
    while hi is not None and hi > max(0, paid_to or 0):
        lo = max(1, (paid_to or 0) + 1, hi - WALK_SPAN + 1)
        blocks, at = [], lo
        while at <= hi:                     # the node ends a large answer early; `end` says where
            r = _node_get("/blocks/range/%d/%d" % (at, hi), timeout=60)
            blocks += r["blocks"]
            at = max(at, int(r.get("end", hi))) + 1
        if {int(b["block_height"]) for b in blocks} != set(range(lo, hi + 1)):
            raise ValueError("incomplete block range %d..%d" % (lo, hi))
        done = False
        for b in blocks:
            coinbase = b["transactions"][-1]
            if paid_to is None and float(coinbase["timestamp"]) < since:
                done = True
            elif coinbase.get("address") == address:
                take(coinbase)
        if done:
            break
        hi = lo - 1
    return rewards


UNIT = 10 ** 8                  # amounts owed are integers of 1e-8 BIS
CONFIRMATIONS = 30              # blocks on top (the block itself included) before a pre-fork reward is paid out
                                # and before a payout tx is considered final
TX_MAX_AGE = 2 * 3600           # consensus: a block refuses a tx older than its own timestamp minus this ...
TX_MAX_AGE_OLD = 24 * 3600      # ... or this, up to POW_FORK
POW_FORK = fork.POW_FORK


def _payment_fee(next_height, fork_height):
    """Units one payout tx costs. Tracks the node's live base_fee (/api/fee), so post-fork congestion pricing
    (fee_dynamics) is honoured; pre-fork it is the static 0.01 + len(openfield)/100000."""
    try:
        base_fee = (_node_get("/fee") or {}).get("base_fee")
    except Exception:
        base_fee = None                          # -> essentials falls back to the static BASE_FEE
    return int(essentials.fee_calculate("pool", operation="0", block=next_height, base_fee=base_fee,
                                        fork_height=fork_height) * UNIT)


def _fork_view():
    """``(next_height, fork_height, coinbase_maturity)`` from the node; raises while it does not know."""
    r = _node_get("/fork")
    if "fork_height" not in r:
        raise ValueError("the node is still computing its fork state")
    return int(r.get("tip") or 0) + 1, r["fork_height"], int(r.get("coinbase_maturity", essentials.COINBASE_MATURITY))


def payout(payout_threshold,myfee,othfee):
    """One payout run: turn the round into amounts owed, then pay what is owed."""
    app_log.info("Minimum payout is {} Bismuth".format(str(payout_threshold)))
    app_log.info("Current pool fee is {} Percent".format(str(myfee)))
    try:
        distribute(payout_threshold, myfee, othfee)
    except Exception as e:
        app_log.warning("payout: the round was not distributed, trying again later: {}".format(e))
    settle()


def distribute(payout_threshold, myfee, othfee):
    """Share out the block rewards that are final among the shares made up to then, as amounts owed
    (PoolStore.distribute, one transaction). Sends nothing. Raises when the node cannot be read."""
    store = get_store()
    unpaid, snapshot_seq = store.unpaid_snapshot()
    if not unpaid:
        store.close_round()
        return

    #get block threshold: float each, a store of an older version holds numbers and strings
    block_threshold = min(float(r["timestamp"]) for r in unpaid)
    if store.rewards_paid_to() is None and not store.archived():
        block_threshold -= JOB_TTL               # first payout ever: a block is stamped before its share

    # Distribute only what is final: a pre-fork reward is spendable at once but gone after a reorg, a post-fork one
    # cannot be spent until it is coinbase_maturity deep (doc/42). Later rewards wait, WITH the shares made for
    # blocks after mature_to: those miners found them.
    next_height, fork_height, maturity = _fork_view()
    mature_to = next_height - (maturity if fork.is_post_fork(fork_height, next_height) else CONFIRMATIONS)
    by_address = pool_store.unpaid_sum_by_address([r for r in unpaid if pool_store.countable(r, mature_to)])
    shares_total = sum(by_address.values())

    #get eligible blocks (the pool's mined coinbase rewards) from the node REST (never a ledger read)
    rewards = _pool_rewards(block_threshold, store.rewards_paid_to())
    rewards = {h: r for h, r in rewards.items() if isinstance(h, int) and h <= mature_to}
    total = int(sum(rewards.values()) * UNIT)
    myfee, othfee = Decimal(str(myfee)), Decimal(str(othfee))
    reward_total = int(total * (100 - (myfee + othfee)) / 100)       # reduced by the total fees percentage

    if reward_total > 0 and shares_total:
        # the shares an address needs to reach the minimum payout; the others keep theirs for a later run
        shares_threshold = math.floor(payout_threshold / (reward_total / UNIT / shares_total))
        payable = {x: n for x, n in by_address.items() if n > shares_threshold}
        # nobody reached the minimum: pay nothing at all (the fee alone would use these rewards up)
        if payable:
            new_sum = Decimal(str(sum(payable.values())))
            credits = {x: int(reward_total * Decimal(str(n)) / new_sum) for x, n in payable.items()}
            if othfee > 0:                       # a claim of its own: alt_add's shares are untouched by it
                credits[alt_add] = credits.get(alt_add, 0) + int(total * othfee / 100)
            store.distribute(credits, payable, max(rewards), snapshot_seq, mature_to)
            app_log.info("Rewards up to block {} distributed: {}".format(max(rewards), credits))
            return

    # archive paid shares left by an older version + clear the nonce guard
    store.close_round()


def settle():
    """Pay what is owed. Every payout tx is stored before it is first sent, and the very same tx is sent again until
    it is on the chain, so no crash, timeout or lost reply can pay anything twice or lose it."""
    store = get_store()
    try:
        next_height, fork_height, _maturity = _fork_view()
    except Exception as e:
        app_log.warning("payout: could not read the fork state, nothing sent: {}".format(e))
        return
    for seq, row in store.sent():
        try:
            _follow_up(store, seq, row, next_height)
        except Exception as e:
            app_log.warning("payout: could not check the payout to {}: {}".format(row["recipient"], e))
    owed = store.owed()
    fee = _payment_fee(next_height, fork_height) if owed else 0
    for recipient, units in owed.items():
        if units <= fee:                         # e.g. a tiny alt fee: it adds up until it covers the tx fee
            app_log.warning("Payout to {} of {} does not cover the fee {}; deferred".format(recipient, units, fee))
            continue
        try:
            tx = _sign_payment(recipient, units - fee, fork.is_post_fork(fork_height, next_height))
            store.start_payment(recipient, units, tx)
            _send_payment(tx)
        except Exception as e:
            app_log.warning("payout: could not pay {}: {}".format(recipient, e))


def _follow_up(store, seq, row, next_height):
    """What became of a payout tx sent earlier: final -> done, not on the chain -> send it again, unable to ever
    get there -> its amount is owed again."""
    tx = row["tx"]
    # Read BEFORE looking for the tx: once a block that is CONFIRMATIONS deep is newer than the tx may be, no
    # later block can take it, and it was in none before.
    final = next_height - CONFIRMATIONS
    max_age = TX_MAX_AGE if final > POW_FORK else TX_MAX_AGE_OLD
    expired = False
    if time.time() - float(tx[0]) > max_age and final > 0:
        block = _node_get("/block/height/%d" % final)["transactions"]
        expired = float(block[-1]["timestamp"]) > float(tx[0]) + max_age + 1
    found = _find_payment(tx)
    if found is not None:
        if next_height - found >= CONFIRMATIONS:
            store.finish_payment(seq)
            app_log.info("Payout to {} is final in block {}".format(row["recipient"], found))
    elif expired:
        store.finish_payment(seq, returned=True)
        app_log.warning("Payout to {} never confirmed and no longer can; it will be paid by a new transaction".format(
            row["recipient"]))
    else:
        _send_payment(tx)


def _find_payment(tx):
    """The height of the block that holds ``tx``, None when it is in none. Raises when the node did not say."""
    try:
        found = _node_get("/transaction/" + quote(tx[4], safe=""))
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise
    if found.get("signature") != tx[4]:
        raise ValueError("the node returned another transaction")
    return int(found["block_height"])


def _sign_payment(recipient, units, post_fork):
    """A signed 8-field tx paying ``units``, by the shared wallet signer."""
    timestamp = '%.2f' % (time.time() - 5)       # clock-skew margin: the node refuses future txs
    amount = "%d.%08d" % divmod(units, UNIT)
    signed = essentials.sign_rsa(timestamp, address, recipient, amount, "0", "pool", key, public_key_hashed,
                                 post_fork)
    if not signed:
        raise ValueError("signing failed")
    # hf2 pubkey-by-reference (doc/40): omit the pool's RSA pubkey when the node confirms it is registered (a
    # prior confirmed payout). Fail-closed: any uncertainty -> carry it inline.
    pub_field = str(public_key_hashed.decode("utf-8"))
    if pubkey_by_reference:
        try:
            if _node_get("/pubkey/%s" % address).get("registered"):
                pub_field = ""
        except Exception:
            pass
    return (timestamp, str(address), str(recipient), amount, signed[4], pub_field, "0", "pool")


def _send_payment(tx):
    """Submit (again) a stored payout tx. The reply only informs: the tx is final when the chain says so."""
    try:
        reply = _node_post("/transaction", {"transaction": list(tx)})
        # post-hf2 the canonical txid is blake2b(content): prefer the node's over the signature slice
        txid = (reply.get("txids") or [None])[0] or tx[4][:56]
        app_log.info("Payout of {} to {} submitted as {}: {}".format(tx[3], tx[2], txid, reply.get("result")))
    except Exception as e:
        app_log.warning("Payout of {} to {} not submitted, trying again later: {}".format(tx[3], tx[2], e))


def s_test(testString):
    """A payable miner address. Was "56 alnum chars incl. one of a-f", which let non-hex junk through (its
    payouts are rejected by the node yet the shares are marked paid); use the node's own address check, with the
    checksum: nobody can spend from a mistyped address."""
    try:
        return (isinstance(testString, str) and len(testString) <= 128
                and bool(essentials.address_validate(testString, post_fork=True)))
    except Exception:
        return False

def n_test(testString):
    """Is this an acceptable miner nonce?"""
    return blocktemplate.valid_nonce(testString)

PAYOUT_EVERY = 3600     # seconds between two payout runs
SETTLE_EVERY = 600      # seconds between two looks at the payouts still open


def paydb():
    """The payout thread. Nothing that goes wrong in one round may end it."""
    last = time.monotonic()
    while True:
        time.sleep(SETTLE_EVERY)
        try:
            if time.time() - new_time >= 300:
                app_log.warning("Node over 5 mins out...payout delayed")
            elif time.monotonic() - last >= PAYOUT_EVERY:
                last = time.monotonic()
                app_log.warning("Payout running...")
                payout(min_payout,pool_fee,alt_fee)
                app_log.warning("Payout run finished")
            else:
                settle()
        except Exception:
            app_log.exception("The payout run failed")

def worker(poll):
    """Keep the job map current: look at the tip every ``poll`` seconds, or at once when woken."""
    while True:
        try:
            forced = _wake.is_set()
            _wake.clear()
            refresh(forced)
        except Exception as e:
            app_log.warning("Worker: {}".format(e))
        _wake.wait(poll)

"""
if checkdb():
    payout(min_payout,pool_fee,alt_fee)
"""

# RSA key used to sign the coinbase reward tx (imported once)
_signing_key = RSA.importKey(private_key_readable)


def _build_work():
    """The work package handed to a miner, or None while there is no usable job. ``blockhash`` is what goes into
    Heavy3 (hashed suffix and match target): the previous block hash pre-fork, the commitment to the pool's
    block template post-fork. new_pow switches the inner hash sha224 -> blake2b. PRE-fork the miner puts
    cb_prefix (the optional fork signal) in front of the nonce it grinds; POST-fork the signal sits in the
    template, so cb_prefix is "" and the nonce is bare. ``prev_hash`` lets a client see that the tip moved:
    an older job on the same prev_hash is still accepted."""
    job = _current_job()
    if job is None:
        return None
    t = job.template
    return {"blockhash": t.work_hash, "diff": min(mdiff, job.diff), "pool_address": address, "netdiff": job.diff,
            "cb_prefix": t.cb_prefix, "new_pow": t.new_pow, "prev_hash": t.parent_hash,
            "height": t.parent_height + 1}


def _finite_number(v, default=0):
    """A miner-reported number coerced to a finite, non-negative int (anything else -> ``default``)."""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return default
    return int(f) if math.isfinite(f) and 0 <= f < 1e15 else default


def _sign_coinbase(*fields):
    """Pre-fork coinbase: the frozen 6-field buffer signed with the pool wallet (8-field tuple, or False)."""
    return essentials.sign_rsa(*fields, _signing_key, public_key_hashed)


def _submit_block(job, nonce):
    """Finish ``job``'s block with the winning nonce and submit it: node REST POST /api/block (doc/39), socket
    broadcast to the peers as fallback. Returns True when the node accepted it."""
    global _bare_parent
    block_send = [job.template.finish(nonce, sign=_sign_coinbase)]      # the node takes a list of blocks
    try:
        _res = _node_post("/block", {"block": block_send}, timeout=60)
        if _res.get("accepted"):
            app_log.warning("Block submitted via REST /api/block: height={} hash={}".format(
                _res.get("block_height"), _res.get("block_hash")))
            _wake.set()                                  # the tip moved
            return True
        app_log.warning("REST /api/block rejected ({}); falling back to socket broadcast".format(_res.get("reason")))
        # never hand out a template the node refuses; if a mempool tx was the reason, the next one avoids it
        with _jobs_lock:
            _jobs.pop(job.template.work_hash, None)
        _bare_parent = job.template.parent_hash
        _wake.set()
    except Exception as e:
        app_log.warning("REST /api/block unavailable ({}); falling back to socket broadcast".format(e))
    try:
        with open(m_peer_file) as f:
            peer_dict = json.load(f)
        for k, v in peer_dict.items():
            try:
                s = socks.socksocket()
                s.settimeout(0.3)
                s.connect((k, int(v)))
                connections.send(s, "block", 10)
                connections.send(s, block_send, 10)
                app_log.warning("Block submitted to {}".format(k))
            except Exception as e:
                app_log.warning("Could not submit block to {}: {}".format(k, e))
    except Exception as e:
        app_log.warning("Socket broadcast failed: {}".format(e))
    return False


def process_share(miner_address, sh):
    """Validate a miner's share against the job it was made for, record it, and submit the job's block when it
    meets the NETWORK difficulty. The block's timestamp and contents are the pool's own; nothing but the nonce
    comes from the miner. Returns a result dict."""
    if not s_test(miner_address):
        app_log.warning("Bad miner address - using the default (alt_add)")
        miner_address = alt_add

    nonce = str(sh.get("nonce"))
    mine_hash = str(sh.get("blockhash"))
    mrate = _finite_number(sh.get("rate", 0))       # miner-reported stats: stored per share and summed by
    bname = str(sh.get("worker_base", ""))[:64]      # the dashboard, so bound them (a "nan"/"inf" rate or a
    wnum = _finite_number(sh.get("workers", 1))     # huge name broke /api/stats or bloated the store)
    wstr = str(sh.get("worker_num", ""))[:16]
    wname = "{}{}".format(bname, wstr)

    if not n_test(nonce):
        app_log.warning("Bad nonce format from miner")
        return {"accepted": False, "reason": "bad nonce format"}
    # The share must be for a job this pool handed out on the CURRENT tip: a miner-chosen hash would let stale
    # shares be credited, and an empty/short one is cheap to "solve".
    job = _find_job(mine_hash)
    if job is None:
        app_log.warning("Stale or foreign blockhash from miner: {}".format(mine_hash[:64]))
        return {"accepted": False, "reason": "stale or wrong blockhash"}
    app_log.warning("Solution from {}: nonce={} claimed_diff={}".format(miner_address, nonce, str(sh.get("sdiff"))[:16]))

    # Validate with the SAME function the node consensus uses. Pre-fork the nonce includes the miner's cb_prefix
    # (it IS the coinbase openfield); post-fork it is bare.
    real_diff = mining.diffme_heavy3(address, nonce, mine_hash, new_pow=job.template.new_pow,
                                     pattern=job.template.parent_hash)
    diff_shares = min(job.diff, mdiff)
    reply = {"accepted": False, "block_found": False, "real_diff": real_diff, "duplicate": False,
             "share_diff": diff_shares}
    if real_diff < diff_shares:
        app_log.warning("Difficulty requirement not satisfied for anything")
        return reply

    # One credit per (job, nonce). The stored guard survives a pool restart but is cleared every payout run;
    # the job's own set covers the time until the tip changes.
    share_key = mine_hash + ":" + nonce
    rec = {"address": str(miner_address), "shares": 1, "timestamp": '%.2f' % time.time(), "paid": "0",
           "rate": str(mrate), "name": bname, "workers": str(wnum), "subname": wname,
           "height": job.template.parent_height + 1}
    with _jobs_lock:
        duplicate = nonce in job.seen
        job.seen.add(nonce)
    if duplicate or not get_store().record_share(share_key, rec):
        app_log.warning("Miner trying to reuse a share, ignored")
        reply["duplicate"] = True
        return reply
    reply["accepted"] = True

    if real_diff >= job.diff:
        app_log.warning("Network difficulty met -- submitting block")
        reply["block_found"] = True
        reply["block_accepted"] = _submit_block(job, nonce)
    return reply


def _make_pool_handler():
    class PoolHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = HANDLER_TIMEOUT                 # a silent client does not keep its thread

        def log_message(self, *a):
            pass

        def _send(self, code, obj):
            body = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            parts = [p for p in urlparse(self.path).path.split("/") if p]
            if parts == ["work"]:                 # was the socket 'getwork' command
                work = _build_work()
                if work is None:
                    self._send(503, {"error": "no work yet: waiting for the node"})
                else:
                    self._send(200, work)
            else:
                self._send(404, {"error": "not found"})

        def do_POST(self):
            parts = [p for p in urlparse(self.path).path.split("/") if p]
            if parts != ["share"]:                # was the socket 'block' command (miner submitting a share)
                self._send(404, {"error": "not found"})
                return
            try:
                n = int(self.headers.get("Content-Length") or 0)
                if n > MAX_SHARE_BODY:
                    self.close_connection = True
                    self._send(413, {"error": "share too large"})
                    return
                sh = json.loads(self.rfile.read(n) or b"{}") if n > 0 else {}
                if not isinstance(sh, dict):
                    self._send(400, {"error": "share must be a JSON object"})
                    return
                self._send(200, process_share(str(sh.get("miner_address", "")), sh))
            except Exception as e:
                app_log.error("Share processing error: {}".format(e))
                self._send(500, {"error": str(e)})

    return PoolHandler


if __name__ == "__main__":

    mining.mining_open()

    try:
        background_thread = threading.Thread(target=paydb)
        background_thread.daemon = True
        background_thread.start()

        worker_thread = threading.Thread(target=worker, args=(TIP_POLL,))
        worker_thread.daemon = True
        worker_thread.start()
        app_log.warning("Starting up background tasks....")
        time.sleep(10)

        try:
            pool_port = int(sys.argv[1])
        except Exception:
            pool_port = 8525

        HOST, PORT = "0.0.0.0", pool_port

        # Bind + serve in the MAIN thread so Ctrl-C / SIGTERM shut the pool down cleanly. The old pattern
        # (serve_forever in a daemon thread + server_thread.join()) blocked the main thread in join(),
        # which swallowed Ctrl-C — the README "won't stop with Ctrl-C on Windows" known-issue.
        server = BoundedThreadingHTTPServer((HOST, PORT), _make_pool_handler(), MAX_CONNECTIONS,
                                            MAX_CONNECTIONS_PER_IP)
        ip, port = server.server_address
        app_log.warning("Pool server listening on {}:{}".format(ip, port))
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            app_log.warning("Ctrl-C received — shutting down pool...")
        finally:
            server.shutdown()
            server.server_close()
    finally:
        mining.mining_close()
