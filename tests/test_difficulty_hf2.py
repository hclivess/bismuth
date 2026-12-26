"""
The hf2 difficulty retarget (difficulty.retarget_hf2, doc/18 §C): the rule, its gate, and what it does to a chain.

Run with: python3 -m pytest tests/test_difficulty_hf2.py -v
"""
import decimal
import random
from decimal import Decimal

import pytest

import difficulty as D
import mining_heavy3
from block_store import BlockStore

T0 = Decimal("1800000000.00")


def _next(prev, solve_time):
    return D.retarget_hf2(Decimal(str(prev)), T0 + Decimal(str(solve_time)), T0)


@pytest.mark.parametrize("solve_time,step", [("60", "0"), ("0.01", "0.0333277777"), ("30", "0.0166666666"),
                                             ("90", "-0.0166666667"), ("360", "-0.1666666667"),
                                             ("360.01", "-0.1666666667"), ("100000", "-0.1666666667")])
def test_step(solve_time, step):
    assert _next(100, solve_time) == Decimal(100) + Decimal(step)


def test_floor():
    assert _next("50.05", 400) == 50 and _next(50, 1) > 50


def test_result_does_not_depend_on_the_decimal_context():
    want = _next("111.1234567891", "47.13")
    with decimal.localcontext() as ctx:
        ctx.prec = 40
        ctx.rounding = decimal.ROUND_UP
        assert _next("111.1234567891", "47.13") == want


def test_moving_a_timestamp_is_paid_back_by_the_next_block():
    honest = _next(_next(100, 60), 60)
    shifted = _next(_next(100, 300), "0.01")
    assert abs(shifted - _next(_next(100, "150.005"), "150.005")) < Decimal("1e-4")
    assert shifted < honest                                     # the pair took longer, however it was stamped


def _chain(tmp_path, times, diff):
    s = BlockStore(str(tmp_path / "ledger"), map_size=64 << 20)
    for h, ts in enumerate(times, 1):
        s.commit_block(h, "%056x" % h, [(h, ts, "a", "a", "0", "s%d" % h, "pk", "%056x" % h, "0", "1", "1", "")],
                       difficulty=diff)
    return s


class _Node:
    is_regnet = False
    last_block = 5

    def __init__(self, fork_height):
        self.fork_height = fork_height


def test_gate(tmp_path, monkeypatch):
    s = _chain(tmp_path, ["1800000000.00", "1800000060.00", "1800000120.00", "1800000180.00", "1800000210.37"], 100)
    monkeypatch.setattr(D.time, "time", lambda: 1800000215.0)
    try:
        after = D.difficulty(_Node(6), s)
        assert Decimal(str(after[0])) == _next(100, "30.37") and after[7] == 5
        legacy = float("%.10f" % D.retarget(Decimal(100), *D.window_timestamps(s, 5))[0])
        assert D.difficulty(_Node(7), s)[0] == D.difficulty(_Node(None), s)[0] == legacy != after[0]
    finally:
        s.close()


# --------------------------------------------------------------------------------------------- the chain it makes
def _simulate(blocks, hashrate, seed=1):
    """(difficulty, solve time) per block; ``hashrate(i)`` is relative to the one that needs difficulty 100."""
    rnd, diff, out = random.Random(seed), Decimal(100), []
    for i in range(blocks):
        work, t = rnd.expovariate(1.0), 0.0
        while True:                                             # the requirement falls while nobody finds a block
            need = int(diff) if t <= 180 else min(int(diff), int(mining_heavy3.dropped_difficulty(
                diff, Decimal(t), Decimal(t), Decimal(0))[0]))
            rate = hashrate(i) * 2 ** ((100 - need) / 2) / 60
            if work <= rate * 5:
                t += work / rate
                break
            work, t = work - rate * 5, t + 5
        t = Decimal("%.2f" % max(t, 0.01))
        diff = D.retarget_hf2(diff, T0 + t, T0)
        out.append((float(diff), float(t)))
    return out


def test_constant_hashrate_stays_put():
    run = _simulate(6000, lambda i: 1)[500:]
    diffs = [d for d, _ in run]
    assert abs(sum(t for _, t in run) / len(run) - 60) < 2
    assert max(diffs) - min(diffs) < 3                          # an oscillating rule swings by many units


def test_hashrate_coming_and_going():
    run = _simulate(3000, lambda i: 10 if i % 1000 < 500 else 1)
    assert abs(sum(t for _, t in run) / len(run) - 60) < 6
    assert max(t for _, t in run) < 3600                        # no stall when nine tenths of it leaves


def test_no_drift_from_schedule():
    """Late minus early time is what the difficulty is worth: 1800 s a unit."""
    run = _simulate(2000, lambda i: 1, seed=3)
    lead = sum(60 - min(t, 360) for _, t in run)
    assert run[-1][0] - 100 == pytest.approx(lead / 1800, abs=1e-6)
