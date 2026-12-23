"""Hard-fork scheduling and activation-height bookkeeping (doc/18).

Holds the signal-activated (miner-activated) hf2 scheduler plus the ``Fork`` object with the legacy
POW_FORK reward-era constants. Upgraded miners stamp ``FORK2_SIGNAL`` into their coinbase (the openfield
pre-fork; the coinbase ``public_key`` slot post-fork, doc/41); every node counts it from the SAME chain, so
the activation height is computed identically network-wide (deterministic — no off-chain peer survey).
When ``FORK2_WINDOW`` consecutive blocks signal, the fork LOCKS IN at the height closing that window and
activates at the next ``FORK2_BOUNDARY`` multiple strictly above lock-in + ``FORK2_BURY``.

The helpers here only READ the chain. The consensus rules switch elsewhere on the single gate
``is_post_fork(node.fork_height, height)`` (== ``height >= fork_height``); hf2 is ONE fork on ONE height.
"""

FORK2_SIGNAL = "hf2"      # marker upgraded miners place in their coinbase openfield
FORK2_WINDOW = 1000       # consecutive all-signalled blocks required to lock in
FORK2_BOUNDARY = 1000     # activate on the next multiple of this (the "next round-1000 block")
FORK2_BURY = 30           # >= rollback_depth: blocks between lock-in and activation (reorg safety)


def has_fork_signal(openfield):
    """Does a coinbase openfield carry the fork-readiness marker?"""
    return bool(openfield) and FORK2_SIGNAL in str(openfield)


# NOTE: the Heavy3 PoW modernisation (sha224 -> blake2b, doc/18-D) is BUNDLED INTO hf2: one signal,
# one activation height. Stamping "hf2" therefore asserts readiness for the WHOLE bundle, including
# mining/validating the blake2b Heavy3 from the activation height. (It briefly had its own "pow2"
# signal; that was folded into hf2 on 2026-06-12 — stale "pow2" sidecar keys are simply ignored.)


# NOTE: the node once carried a decentralized-apps (RISC-V) contract VM behind a second activation
# height. It was never activated and has been REMOVED. `vm:` operations, if any appear, are stored as
# ordinary inert transaction data and never execute.


def next_fork_boundary(height, boundary=FORK2_BOUNDARY):
    """The next multiple of ``boundary`` STRICTLY above ``height``."""
    return ((int(height) // boundary) + 1) * boundary


def is_post_fork(fork_height, height):
    """THE hf2 gate: True iff ``height`` is at/after the known activation height. ``fork_height`` None (not
    locked in) or ``height`` None (legacy caller) -> False (pre-fork rules). Every consensus/admission site
    uses this one predicate so the boundary (inclusive at ``fork_height``) can never drift between sites."""
    return fork_height is not None and height is not None and int(height) >= int(fork_height)


def scan_lockin(read_signal, start, end, run=0, window=FORK2_WINDOW):
    """Forward-scan heights [start, end], continuing a consecutive-signal ``run`` carried in from the
    blocks below ``start``. Returns ``(lock_in, run)``: ``lock_in`` is the first height whose run reaches
    ``window`` (None if none), ``run`` the consecutive count at the last height scanned. Resuming from a
    saved (height, run) pair is therefore exactly equivalent to scanning from genesis."""
    run = int(run)
    for h in range(int(start), int(end) + 1):
        if read_signal(h):
            run += 1
            if run >= window:
                return h, run
        else:
            run = 0                                 # a gap resets the consecutive count
    return None, run


def dynamic_fork_height(read_signal, tip,
                        window=FORK2_WINDOW, boundary=FORK2_BOUNDARY, bury=FORK2_BURY,
                        floor=1):
    """Deterministically derive the activation height from the on-chain signal, or None if not locked.

    ``read_signal(height) -> bool``  : did the coinbase at ``height`` carry the marker?
    Lock-in is the EARLIEST height ``H`` in confirmed history that closes a run of ``window`` consecutive
    signalled blocks (scanning FORWARD from ``floor``); the fork then activates at the next ``boundary``
    multiple strictly above ``H + bury``.

    Scanning forward makes the result a pure function of confirmed history, INDEPENDENT of the current tip:
    a signalling gap that appears AFTER the first completed window cannot move the lock-in."""
    if tip is None or tip < window:
        return None
    lock_in, _run = scan_lockin(read_signal, max(1, int(floor)), int(tip), 0, window)
    return None if lock_in is None else next_fork_boundary(lock_in + bury, boundary)


# Restart-resume checkpoint for the forward scan (A7). The digester persists (height, block hash, run) a
# margin below the tip; a restart re-verifies the hash (which chains the whole prefix) and resumes from
# there instead of rescanning the chain from genesis. A stale checkpoint (reorg below it) just falls back
# to the full scan, so the margin only affects speed, never the answer.
SCAN_CHECKPOINT_MARGIN = 1000     # keep the checkpoint this far below the tip (well past normal reorgs)
SCAN_CHECKPOINT_EVERY = 1000      # refresh it once the tip has moved this far past it


def resume_lockin_scan(read_signal, read_hash, tip, state, window=FORK2_WINDOW,
                       margin=SCAN_CHECKPOINT_MARGIN):
    """Forward lock-in scan to ``tip`` that RESUMES from a persisted checkpoint ``state``
    ({"h": height, "hash": block hash at height, "run": signal run at height}) when its hash still matches
    the chain, else from genesis. Returns ``(lock_in, new_state)``; ``lock_in`` is identical to what a
    from-genesis ``dynamic_fork_height`` scan finds (None if not locked). ``new_state`` is the checkpoint to
    persist (``tip - margin`` when no lock-in), or the (still valid) old one."""
    if tip is None:
        return None, state
    tip = int(tip)
    start, run = 1, 0
    if isinstance(state, dict):
        try:
            c, c_hash, c_run = int(state["h"]), state["hash"], int(state["run"])
            if 1 <= c <= tip and c_run < window and c_hash and read_hash(c) == c_hash:
                start, run = c + 1, c_run
            else:
                state = None
        except Exception:
            state = None
    else:
        state = None
    cp = tip - int(margin)
    if cp >= start:
        lock_in, run = scan_lockin(read_signal, start, cp, run, window)
        if lock_in is not None:
            return lock_in, state
        h_cp = read_hash(cp)
        if h_cp:
            state = {"h": cp, "hash": h_cp, "run": run}
        start = cp + 1
    lock_in, _run = scan_lockin(read_signal, start, tip, run, window)
    return lock_in, state


# --- Persisted lock-in (consensus determinism) -----------------------------------------------------
# Once locked in, the activation height is a FACT about confirmed history, not a per-run recomputation.
# We write it to a tiny sidecar (next to the ledger) the moment it's first determined so a restart or a
# resync REPLAYS the same height instead of re-deriving one that a later signalling gap could perturb.
# The reader is forward-scanning (tip-independent) so the persisted value should always agree, but the
# sidecar makes it authoritative and removes any dependence on which heights are still on disk.
import block_store
import json as _json
import os as _os

def lockin_path(ledger_path):
    """The sidecar path: alongside the ledger DB and NAMESPACED BY LEDGER FILENAME
    (``fork_lockin-<ledger file>.json``), holding {"hf2": <height>}; an absent key = not yet
    locked. Unknown/legacy keys (e.g. the retired "pow2") are ignored by the reader.

    The namespacing is load-bearing: mainnet (ledger.db) and regnet (regmode.db) share one
    static/ directory, and the earlier shared ``fork_lockin.json`` let a regnet test run hand a
    restarting MAINNET node its regnet lock-in ({"hf2": 10}) — silently activating LWMA difficulty
    and dynamic fees against the live chain (2026-06-09 incident). The legacy shared file is now
    ignored entirely."""
    base = _os.path.basename(ledger_path) or "ledger.db"
    return _os.path.join(_os.path.dirname(ledger_path) or ".", "fork_lockin-%s.json" % base)


def _read_sidecar(ledger_path):
    try:
        with open(lockin_path(ledger_path), "r") as fh:
            data = _json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_sidecar(ledger_path, data):
    """Atomic (temp file + fsync + replace) so a crash can never leave a half-written sidecar."""
    path = lockin_path(ledger_path)
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        _json.dump(data, fh)
        fh.flush()
        _os.fsync(fh.fileno())
    _os.replace(tmp, path)


def load_locked_height(ledger_path, key):
    """Return the persisted activation height for ``key`` ('hf2'), or None if never locked.
    Tolerant: a missing/corrupt sidecar simply means "not locked yet" (the chain re-derives it)."""
    try:
        v = _read_sidecar(ledger_path).get(key)
        return int(v) if v is not None else None
    except Exception:
        return None


def load_lockin_height(ledger_path, key):
    """The lock-in height (the block that CLOSED the signalling window) recorded with a chain-derived
    activation height, or None (not locked, or the height came from an operator pin / an older sidecar)."""
    try:
        v = _read_sidecar(ledger_path).get(key + "_lockin")
        return int(v) if v is not None else None
    except Exception:
        return None


def save_locked_height(ledger_path, key, height, lock_in=None):
    """Persist ``height`` for ``key`` ONCE (first writer wins): never overwrite an already-stored value,
    so the locked height can't drift across restarts. ``lock_in`` (chain-derived locks only) records the
    height that closed the window, so a rollback below it can be detected (see ``clear_locked_height``).
    Best-effort + atomic."""
    if height is None:
        return
    try:
        data = _read_sidecar(ledger_path)
        if data.get(key) is not None:               # already locked -> immutable, leave it
            return
        data[key] = int(height)
        if lock_in is not None:
            data[key + "_lockin"] = int(lock_in)
        _write_sidecar(ledger_path, data)
    except Exception:
        pass                                         # persistence is best-effort; the chain still re-derives


def clear_locked_height(ledger_path, key):
    """Drop a CHAIN-DERIVED lock (``key`` + its lock-in height). The ONLY sanctioned overwrite of the
    first-writer-wins value: used when a rollback removed the very block that closed the signalling window,
    so the lock is no longer supported by the chain and must be re-derived from it (A8)."""
    try:
        data = _read_sidecar(ledger_path)
        data.pop(key, None)
        data.pop(key + "_lockin", None)
        _write_sidecar(ledger_path, data)
    except Exception:
        pass


def load_scan_state(ledger_path, key):
    """The persisted forward-scan checkpoint for ``key`` ({"h", "hash", "run"}) or None."""
    v = _read_sidecar(ledger_path).get(key + "_scan")
    return v if isinstance(v, dict) else None


def save_scan_state(ledger_path, key, state):
    """Persist the forward-scan checkpoint (mutable progress, unlike the lock itself). Best-effort."""
    if not isinstance(state, dict):
        return
    try:
        data = _read_sidecar(ledger_path)
        if data.get(key + "_scan") == state:
            return
        data[key + "_scan"] = state
        _write_sidecar(ledger_path, data)
    except Exception:
        pass


def lockin_at_tip(read_signal, tip, window=FORK2_WINDOW, boundary=FORK2_BOUNDARY, bury=FORK2_BURY):
    """O(window) hot-path check: does a full window CLOSE exactly at ``tip``? Returns the activation
    height if the trailing ``window`` blocks [tip-window+1 .. tip] are ALL signalled, else None.

    For a chain digested block-by-block this fires at the FIRST tip whose trailing window is full, which
    is exactly the first window completion in history — so it agrees with ``dynamic_fork_height`` but
    costs a constant ``window`` reads instead of rescanning the whole chain every block. (A node that
    resyncs PAST a completion relies on the persisted sidecar / a one-time full ``dynamic_fork_height``
    catch-up, not this.)"""
    if tip is None or tip < window:
        return None
    for h in range(int(tip) - int(window) + 1, int(tip) + 1):
        if not read_signal(h):
            return None
    return next_fork_boundary(int(tip) + bury, boundary)     # lock_in == tip (window closes here)


def db_fork_signal_reader(db_handler):
    """A read_signal(height) backed by the ledger: the coinbase (the block's last row) openfield."""
    store = block_store.as_ledger(db_handler)

    def read(height):
        openfield = store.last_openfield(int(height))
        return has_fork_signal(openfield) if openfield is not None else False
    return read


def db_block_hash_reader(db_handler):
    """A read_hash(height) backed by the ledger (the scan checkpoint's prefix-integrity check)."""
    store = block_store.as_ledger(db_handler)

    def read(height):
        return store.block_hash(int(height))
    return read


def fork_status(read_signal, tip, window=FORK2_WINDOW, boundary=FORK2_BOUNDARY, bury=FORK2_BURY):
    """Readiness view: the current consecutive-signal run, lock-in, activation height, and whether the
    tip is already past it. Pure (``read_signal`` injected); this is what ``/api/fork`` reports."""
    fork_height = dynamic_fork_height(read_signal, tip, window, boundary, bury)
    run = 0
    if tip:
        h = tip
        # Cap the back-scan at `window`: the signalling run is only meaningful up to the window size
        # (lock-in needs `window` consecutive signals). Post-activation EVERY coinbase signals, so an
        # uncapped scan walks from the tip back to fork_height — millions of iterations per uncached
        # call, growing forever as the chain grows.
        while h >= 1 and run < window and read_signal(h):
            run += 1
            h -= 1
    return {"tip": tip, "window": window, "signalling_run": run,
            "locked_in": fork_height is not None, "fork_height": fork_height,
            "active": fork_height is not None and tip is not None and tip >= fork_height}


class Fork():
    def __init__(self):
        self.POW_FORK = 1450000
        self.POW_FORK_TESTNET = 894170
        self.FORK_AHEAD = 5
        self.versions_remove = ['mainnet0020', 'mainnet0019', 'mainnet0018', 'mainnet0017']
        self.FORK_REWARD = None
        self.FORK_REWARD_TESTNET = None
        self.PASSED = False
        self.PASSED_TESTNET = False
        self.REWARD_MAX = 6

        #self.POW_FORK = 1168860 #HACK
        #self.versions_remove = [] #HACK
        #self.REWARD_MAX = 5 #HACK

    def limit_version(self, node):
        for allowed_version in list(node.version_allow):   # a copy: removing while iterating skips entries
            if allowed_version in self.versions_remove:
                node.logger.app_log.warning(f"Beginning to reject old protocol versions - block {node.last_block}")
                node.version_allow.remove(allowed_version)

    @staticmethod
    def _reward_at(db_handler, height):
        store = block_store.as_ledger(db_handler)
        cb = store.coinbase(height)
        return None if cb is None else cb[9]

    def check_postfork_reward(self, db_handler):
        try:
            reward = self._reward_at(db_handler, self.POW_FORK + 1)
        except Exception:
            reward = None
        if reward is None:
            self.PASSED = True  # block not on the ledger yet, assume valid
        else:
            self.FORK_REWARD = reward
            self.PASSED = self.FORK_REWARD < self.REWARD_MAX
        return self.PASSED

    def check_postfork_reward_testnet(self, db_handler):
        try:
            reward = self._reward_at(db_handler, self.POW_FORK_TESTNET + 1)
        except Exception:
            reward = None
        if reward is None:
            self.PASSED_TESTNET = True
        else:
            self.FORK_REWARD_TESTNET = reward
            self.PASSED_TESTNET = self.FORK_REWARD_TESTNET < self.REWARD_MAX
        return self.PASSED_TESTNET
