"""Post-fork (hf2) block limits: a block carries at most MAX_BLOCK_TXS transactions and MAX_BLOCK_BYTES of
field data. Single fields stay free-form; the BLOCK is what is bounded. Consensus (digest) enforces them from
node.fork_height; the block builders (miner, regnet, pool) fill templates through ``select`` and the mempool
refuses a tx no block could carry. Pre-fork blocks have no such limit (frozen rules).

Dependency-free on purpose: the pool imports it too.
"""

MAX_BLOCK_TXS = 5000            # transactions per block, coinbase included
MAX_BLOCK_BYTES = 2_000_000     # sum of tx_bytes() over the block, coinbase included
COINBASE_RESERVE = 10_000       # template room kept for the coinbase (its slots are bounded, doc/41)
TX_OVERHEAD = 32                # fixed per-tx charge: the length prefixes and integers around the fields
MAX_TX_BYTES = MAX_BLOCK_BYTES - COINBASE_RESERVE   # largest tx a block can carry


def tx_bytes(tx) -> int:
    """Size of one 8-field wire tx: the UTF-8 length of its fields plus TX_OVERHEAD."""
    return TX_OVERHEAD + sum(len(str(f).encode("utf-8", "surrogatepass")) for f in tx[:8])


def check(transactions) -> None:
    """Raise ValueError when a post-fork block exceeds the limits."""
    if len(transactions) > MAX_BLOCK_TXS:
        raise ValueError(f"block has {len(transactions)} transactions, more than {MAX_BLOCK_TXS}")
    size = sum(tx_bytes(tx) for tx in transactions)
    if size > MAX_BLOCK_BYTES:
        raise ValueError(f"block is {size} bytes, more than {MAX_BLOCK_BYTES}")


def select(rows, max_txs=MAX_BLOCK_TXS - 1):
    """The txs of ``rows`` (in order) that fit a block next to its coinbase; one that does not fit is skipped."""
    out, room = [], MAX_BLOCK_BYTES - COINBASE_RESERVE
    for row in rows:
        if len(out) >= min(max_txs, MAX_BLOCK_TXS - 1):
            break
        size = tx_bytes(row)
        if size <= room:
            out.append(row)
            room -= size
    return out
