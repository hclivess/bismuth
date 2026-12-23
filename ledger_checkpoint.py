"""The ledger checkpoint: settled history as data.

Below the checkpoint nothing is judged by consensus rules. Early mainnet followed rules that changed often and some
blocks were edited by hand, so today's rules cannot re-derive it. One digest commits to every stored row instead,
fees and rewards included (a block's hash covers neither). A ledger holds exactly that history or is refused.

Above the checkpoint every block is validated by the current rules, on every node, through the one digest path.
The checkpoint is final: no rollback goes below it (``floor``).

A fresh mainnet node installs the history from a peer's snapshot (``snapshot_p2p``) and syncs the rest normally.
``tools/make_checkpoint.py`` prints a new record. Moving the checkpoint up is the only maintenance this needs.
"""
import hashlib
from typing import NamedTuple, Optional

from block_store import ADDR, AMOUNT, FEE, HASH, OF, OP, PUB, RECIP, REWARD, SIG, TS, units


class Checkpoint(NamedTuple):
    height: int
    block_hash: str
    difficulty: str             # recorded for this block: the difficulty controller builds on it
    digest: str                 # commits to the rows of blocks 1..height
    fork_height: Optional[int] = None   # hf2 activation, if it is at or below the checkpoint


EMPTY = bytes(32)
BATCH = 2000


MAINNET = Checkpoint(
    height=5130000,
    block_hash="e8ea8a660c37cd627f46a96fe50cb5b72a9e3da873823dd0b230cc7e",
    difficulty="89.9892057173",
    digest="a6512e77742ce00d67193fe23b81d373829e7d505c3281c3b43ad9756b4f2026",
)


def of(node):
    """The checkpoint of the node's network, or None. ``node.ledger_checkpoint`` overrides it (private chains)."""
    override = getattr(node, "ledger_checkpoint", None)
    if override is not None:
        return override
    return MAINNET if getattr(node, "is_mainnet", False) else None


def floor(node) -> int:
    """The highest block that can never be rolled back (0: no checkpoint)."""
    checkpoint = of(node)
    return checkpoint.height if checkpoint else 0


def holds(checkpoint, store) -> bool:
    """Whether the ledger ``store`` contains the checkpoint block. Cheap, and enough for a ledger this node built or
    proved itself: the block hash chains everything below it."""
    return store.block_hash(checkpoint.height) == checkpoint.block_hash


def block_digest(height, rows) -> bytes:
    """Commits to one block's stored rows, in stored order."""
    h = hashlib.blake2b(digest_size=32)
    h.update(int(height).to_bytes(8, "big") + len(rows).to_bytes(4, "big"))
    for r in rows:
        for value in ("%.2f" % float(r[TS]), r[ADDR], r[RECIP], units(r[AMOUNT]), r[SIG], r[PUB], r[HASH],
                      units(r[FEE]), units(r[REWARD]), r[OP], r[OF]):
            raw = str(value).encode("utf-8", "surrogatepass")
            h.update(len(raw).to_bytes(4, "big") + raw)
    return h.digest()


def extend(state: bytes, block: bytes) -> bytes:
    """The digest of a history one block longer (``state`` is EMPTY before the first)."""
    return hashlib.blake2b(state + block, digest_size=32).digest()


def fold(store, start, end, state=EMPTY, progress=None) -> bytes:
    """Extend ``state``, the digest of blocks 1..start-1, over the stored blocks ``start``..``end``."""
    want = start
    for lo in range(start, end + 1, BATCH):
        hi = min(end, lo + BATCH - 1)
        # one short read transaction per batch: a long one would keep the live node from reusing pages
        for height, rows in store.blocks_in_range(lo, hi):
            if height != want:
                break
            state = extend(state, block_digest(height, rows))
            want += 1
        if want != hi + 1:
            raise ValueError(f"block {want} is missing")
        if progress:
            progress(hi, end)
    return state
