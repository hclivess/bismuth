"""Proof-of-work difficulty retargeting.

Computes the network difficulty the next block must satisfy, from the recent
history of block solve times in the ledger. The retarget steers the average
block interval toward the target by raising difficulty when blocks arrive too
fast and lowering it when they arrive too slowly, with the exact formula
selected per fork era (via ``fork``) and special-cased for regnet. Because the
returned value is the threshold ``digest`` checks the proof of work against,
this calculation is consensus-critical and must be deterministic across nodes.
"""

import block_store
from decimal import Decimal
import regnet
import math
import time
from fork import is_post_fork
from quantizer import quantize_two, quantize_ten

# Difficulty controller constants (a PID-style controller targeting a fixed block time).
TARGET_BLOCK_TIME = Decimal(60.00)   # desired seconds per block
DIFFICULTY_WINDOW = 1440             # rolling window (blocks) used to average block time
KD_GAIN = 10                         # derivative gain of the feedback controller
DIFF_ADJUST_DIVISOR = 720            # damps the per-block difficulty change
MAX_DIFF_ADJUST = Decimal(1.0)       # cap on a single-block upward adjustment
HALF_LIFE = 3600                     # hf2: seconds of lead or lag that halve or double the required work
MAX_SOLVE_TIME = 360                 # hf2: a block counts as at most this slow (the emergency drop covers the rest)
DIFF_DROP_TIME = Decimal(180)        # seconds before the broadcast difficulty begins to drop
MIN_DIFFICULTY = 50                  # difficulty floor


def _ledger(db_handler):
    return block_store.as_ledger(db_handler)


def coinbase_ts(store, height):
    """The mining-tx timestamp of block ``height`` (typed: float/int, as the ledger column holds it)."""
    cb = store.coinbase(int(height))
    return None if cb is None else cb[1]


def parent_timestamp(store, fork_height):
    """The tip's timestamp, as the next block's is compared with it: the exact 2-decimal value it is from hf2 on.
    The legacy rule is against the raw float. 0 for an empty ledger."""
    tip = store.tip()
    if tip is None:
        return Decimal("0.00")
    ts = Decimal(coinbase_ts(store, tip))
    return ts.quantize(Decimal("0.01")) if is_post_fork(fork_height, tip + 1) else ts


def retarget(diff_block_previous, timestamp_last, timestamp_before_last, timestamp_1441, timestamp_1440):
    """The legacy PID retarget: the next required difficulty from the previous recorded difficulty and the
    four window timestamps (all Decimal). Returns (difficulty, hashrate, diff_adjustment, block_time).
    Pure — the live node and the history rebuild share it."""
    block_time_prev = (timestamp_before_last - timestamp_1441) / DIFFICULTY_WINDOW
    block_time = Decimal(timestamp_last - timestamp_1440) / DIFFICULTY_WINDOW
    hashrate = pow(2, diff_block_previous / Decimal(2.0)) / (
            block_time * math.ceil(28 - diff_block_previous / Decimal(16.0)))
    difficulty_new = Decimal(
        (2 / math.log(2)) * math.log(hashrate * TARGET_BLOCK_TIME * math.ceil(28 - diff_block_previous / Decimal(16.0))))
    difficulty_new = difficulty_new - KD_GAIN * (block_time - block_time_prev)
    diff_adjustment = (difficulty_new - diff_block_previous) / DIFF_ADJUST_DIVISOR
    if diff_adjustment > MAX_DIFF_ADJUST:
        diff_adjustment = MAX_DIFF_ADJUST
    return quantize_ten(diff_block_previous + diff_adjustment), hashrate, diff_adjustment, block_time


def retarget_hf2(diff_block_previous, timestamp_last, timestamp_before_last):
    """The hf2 retarget: the difficulty after a block that took ``t`` seconds is
    ``previous + 2 * (60 - min(t, MAX_SOLVE_TIME)) / HALF_LIFE``. Difficulty is logarithmic (+2 is twice the work), so
    the sum over blocks depends only on how far the chain is ahead of or behind one block a minute: it has nothing
    to oscillate around, and moving a timestamp moves the next step back by as much. Integer arithmetic."""
    solve_time = min(int((timestamp_last - timestamp_before_last).quantize(Decimal("0.01")) * 100), MAX_SOLVE_TIME * 100)
    step = 2 * (int(TARGET_BLOCK_TIME) * 100 - solve_time) * 10 ** 10 // (HALF_LIFE * 100)
    return quantize_ten(max(Decimal(MIN_DIFFICULTY), diff_block_previous + Decimal(step).scaleb(-10)))


def window_timestamps(store, block_height, first=None):
    """(ts_last, ts_before_last, ts_1441, ts_1440) as Decimal for the retarget after block ``block_height``."""
    first = (store.first() or 1) if first is None else first
    ts_last = Decimal(coinbase_ts(store, block_height))
    prev = coinbase_ts(store, block_height - 1) if block_height - 1 >= first else None
    ts_before_last = ts_last if prev is None else Decimal(prev)
    # the first two mining txs above block_height - 1441 (clamped to the first stored block)
    lo = max(int(first), int(block_height) - DIFFICULTY_WINDOW)
    t1441 = coinbase_ts(store, lo)
    t1440 = coinbase_ts(store, lo + 1) if lo + 1 <= block_height else None
    ts_1441 = Decimal(t1441)
    ts_1440 = ts_1441 if t1440 is None else Decimal(t1440)
    return ts_last, ts_before_last, ts_1441, ts_1440


def next_difficulty(store, block_height, diff_block_previous, timestamps, fork_height):
    """The difficulty the block after ``block_height`` must satisfy, by the rules of its era, before the floor.
    Returns what ``retarget`` does."""
    result = retarget(diff_block_previous, *timestamps)
    if not is_post_fork(fork_height, block_height + 1):
        return result
    _, hashrate, _, block_time = result            # reported, not a rule
    new = retarget_hf2(diff_block_previous, *timestamps[:2])
    return new, hashrate, new - diff_block_previous, block_time


def recorded(difficulty):
    """The form a computed difficulty is recorded in (10 dp, as the PoW check stores it)."""
    return float('%.10f' % difficulty)


def difficulty(node, db_handler):
    try:
        store = _ledger(db_handler)

        block_height = store.tip()
        timestamp_last, timestamp_before_last, timestamp_1441, timestamp_1440 = window_timestamps(store, block_height)

        node.last_block_timestamp = parent_timestamp(store, getattr(node, "fork_height", None))
        node.last_block_ago = int(time.time() - int(timestamp_last))

        _dh, _dtext = store.last_difficulty()
        diff_block_previous = Decimal(_dtext)

        time_to_generate = timestamp_last - timestamp_before_last
        block_time = Decimal(timestamp_last - timestamp_1440) / DIFFICULTY_WINDOW

        if node.is_regnet:
            # TEST-ONLY divergence injection for the #23 regnet soak (doc/35): BISMUTH_TEST_DIFF_OFFSET shifts
            # THIS node's reported regnet difficulty so a soak can make one node genuinely diverge from its
            # peers. Inert in prod — mainnet never takes the is_regnet branch — and 0 unless the env var is set.
            import os as _os
            _rd = float(regnet.REGNET_DIFF) + float(_os.environ.get("BISMUTH_TEST_DIFF_OFFSET", "0") or "0")
            return (float('%.10f' % _rd), float('%.10f' % (_rd - 8)), float(time_to_generate),
                    float(_rd), float(block_time), float(0), float(0), block_height)

        difficulty, hashrate, diff_adjustment, block_time = next_difficulty(
            store, block_height, diff_block_previous,
            (timestamp_last, timestamp_before_last, timestamp_1441, timestamp_1440),
            getattr(node, "fork_height", None))

        diff_drop_time = DIFF_DROP_TIME

        if Decimal(time.time()) > Decimal(timestamp_last) + Decimal(2 * diff_drop_time):
            # Emergency diff drop
            time_difference = quantize_two(time.time()) - quantize_two(timestamp_last)
            diff_dropped = quantize_ten(difficulty) - quantize_ten(1) \
                           - quantize_ten(10 * (time_difference - 2 * diff_drop_time) / diff_drop_time)
        elif Decimal(time.time()) > Decimal(timestamp_last) + Decimal(diff_drop_time):
            time_difference = quantize_two(time.time()) - quantize_two(timestamp_last)
            diff_dropped = quantize_ten(difficulty) + quantize_ten(1) - quantize_ten(time_difference / diff_drop_time)
        else:
            diff_dropped = difficulty

        if difficulty < MIN_DIFFICULTY:
            difficulty = MIN_DIFFICULTY
        if diff_dropped < MIN_DIFFICULTY:
            diff_dropped = MIN_DIFFICULTY

        return (
            float('%.10f' % difficulty), float('%.10f' % diff_dropped), float(time_to_generate), float(diff_block_previous),
            float(block_time), float(hashrate), float(diff_adjustment),
            block_height)
    except Exception as e:
        # The [24,...] sentinel (below MIN_DIFFICULTY) is ONLY valid for a genuinely empty/bootstrap
        # chain (new chain / fresh regnet), where the window queries legitimately return no rows.
        # On a MATURE chain a transient failure here (a store read error, a None fetch, a bug in the
        # retarget) must NOT silently collapse the acceptance threshold
        # to 24 — digest feeds diff[0] straight into the PoW check, so that would validate trivially
        # mined blocks. Fail closed instead so the digest attempt is retried rather than accepted.
        tip = getattr(node, "last_block", 0) or 0
        if tip < DIFFICULTY_WINDOW:
            return [24, 24, 0, 0, 0, 0, 0, 0]
        try:
            node.logger.app_log.warning(
                "difficulty(): retarget failed on a mature chain (tip {}), failing closed: {}".format(tip, e))
        except Exception:
            pass
        raise
