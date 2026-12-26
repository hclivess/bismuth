"""
fee_dynamics.py — post-fork DYNAMIC base fee (gated in digest.process_block_data, which computes
node.base_fee once per block and passes it to essentials.fee_calculate).

The fee analogue of the difficulty retarget: a smooth, demand-responsive, *calculable* base fee. It scales
with recent block CONGESTION over a window and is clamped, so it rises gently under load and falls when
the chain is idle — and you can predict the next block's fee from the recent chain, no surprise spikes.

CONGESTION = WEIGHT, not just count. The signal the digester averages is per-block WEIGHT
(``block_store.BlockStore.recent_block_weights`` = tx count + operation and openfield bytes // W_UNIT), a gas/vbyte-style
measure, so a block of large data-carrying txs registers as more congested than the same number of tiny
transfers — the fee reflects how FULL blocks are, not merely how many txs they hold. (``base_fee`` is
generic over any per-block load list.)

The weight is read from the LMDB ledger, which is rolled back with the chain, so the window is canonical.

DETERMINISTIC + STATELESS: computed directly from the stored blocks with a NON-recursive formula, so every
node derives the same value and a restart needs no saved fee state (unlike EIP-1559's recursive base fee).
Inert until hf2 — pre-fork, fee_calculate uses the static BASE_FEE.

MANIPULATION-RESISTANT: window-averaged (a single block barely moves it), clamped to [MIN_MULT, MAX_MULT]
of the static fee (no runaway spike), and stuffing blocks to inflate the fee costs the attacker the very
fees they raise — so gaming is bounded and self-taxing, the same shape as EIP-1559's bounded adjustment.
"""
from decimal import Decimal

import essentials
from quantizer import quantize_eight

WINDOW = 20                       # blocks of recent congestion to average
TARGET_TXS = 30                   # count-only target (legacy signal): txs/block at the comfortable load
W_UNIT = 1000                     # bytes of operation + openfield per 1 weight unit (the gas/vbyte granularity)
TARGET_WEIGHT = 30                # WEIGHT/block at the comfortable load (== TARGET_TXS for all-tiny blocks,
#                                   so the baseline is unchanged; large txs add weight above it)
MIN_MULT = Decimal("0.5")         # base fee floor multiplier (cheaper when idle)
MAX_MULT = Decimal("10")          # base fee ceiling multiplier (clamped -> no runaway spike)


def base_fee(static_base_fee, recent_loads, target=TARGET_WEIGHT):
    """Demand-responsive base fee from a list of recent per-block LOADS (block weights from the block store's
    ``recent_block_weights`` post-fork — the formula is generic over any per-block load list).

    factor = clamp(avg(recent_loads) / target, MIN_MULT, MAX_MULT); fee = static_base_fee * factor.
    Smooth (window-averaged), bounded (clamped), and a pure function of the inputs.
    """
    base = Decimal(static_base_fee)
    loads = [c for c in (recent_loads or []) if c is not None]
    if not loads:
        return quantize_eight(base)
    avg = Decimal(sum(loads)) / Decimal(len(loads))
    factor = avg / Decimal(target)
    if factor < MIN_MULT:
        factor = MIN_MULT
    elif factor > MAX_MULT:
        factor = MAX_MULT
    return quantize_eight(base * factor)


def next_base_fee(store, tip_height):
    """The consensus base fee of block ``tip_height + 1`` (post-fork): the block WEIGHTS of the window ending
    at ``tip_height``, read strictly (a missing height raises rather than averaging a short window). The ONE
    computation shared by the digester (what a block is charged) and mempool admission (what a pooled tx must
    afford in the next block), so the two can never disagree. ``store`` is a BlockStore (or anything with
    ``recent_block_weights``)."""
    weights = store.recent_block_weights(tip_height, WINDOW, W_UNIT, strict=True)
    return base_fee(essentials.BASE_FEE, weights, target=TARGET_WEIGHT)
