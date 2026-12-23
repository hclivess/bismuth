"""Print the ledger checkpoint record (``ledger_checkpoint.MAINNET``) for a height of a ledger.

    python3 tools/make_checkpoint.py static/blockstore-ledger.db 5130000 [--fork-height N] [--from-genesis]

Reads the ledger from the current checkpoint on, so moving the checkpoint up is cheap. ``--from-genesis`` reads all of
it, and so also proves the current record. Pass ``--fork-height`` once hf2 activated at or below the height
(``fork_lockin-<ledger>.json`` beside the ledger has it). Pick a height far below the tip: every node that upgrades
treats it as final.
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import ledger_checkpoint as lc
from block_store import BlockStore


def make(store, height, current=None, fork_height=None, progress=None):
    """The checkpoint of ``store`` at ``height``. ``current`` is a checkpoint the ledger is known to hold: its digest
    is extended instead of reading everything below it."""
    if store.block_hash(height) is None:
        raise ValueError(f"the ledger has no block {height}")
    difficulty = store.difficulty(height)
    if difficulty is None:
        raise ValueError(f"the ledger has no difficulty for block {height}")
    start, state = 1, lc.EMPTY
    if current is not None:
        if height < current.height:
            raise ValueError(f"block {height} is below the current checkpoint {current.height}")
        if not lc.holds(current, store):
            raise ValueError(f"the ledger does not hold the current checkpoint block {current.height}")
        start, state = current.height + 1, bytes.fromhex(current.digest)
    digest = lc.fold(store, start, height, state, progress).hex()
    if fork_height is not None and fork_height > height:
        raise ValueError(f"hf2 activates at {fork_height}, above the checkpoint: leave --fork-height out")
    return lc.Checkpoint(height, store.block_hash(height), difficulty, digest, fork_height)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("store")
    ap.add_argument("height", type=int)
    ap.add_argument("--fork-height", type=int)
    ap.add_argument("--from-genesis", action="store_true")
    args = ap.parse_args()

    def progress(h, top):
        if h % 100000 < lc.BATCH:
            print(f"block {h} of {top}", file=sys.stderr, flush=True)

    # lock=True: registers as a reader, so the ledger of a running node can be read
    store = BlockStore(args.store, readonly=True, lock=True)
    try:
        if args.from_genesis and args.height >= lc.MAINNET.height \
                and lc.fold(store, 1, lc.MAINNET.height, progress=progress).hex() != lc.MAINNET.digest:
            sys.exit(f"this ledger is not the committed history up to block {lc.MAINNET.height}")
        print(make(store, args.height, lc.MAINNET, args.fork_height, progress))
    except ValueError as e:
        sys.exit(str(e))
    finally:
        store.close()


if __name__ == "__main__":
    main()
