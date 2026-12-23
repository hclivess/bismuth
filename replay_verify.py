"""
Replay-verify a Bismuth ledger: recompute every block hash from the stored rows through the frozen
consensus boundary (bismuth_serialize.block_hash) and compare to the stored hash.

Two modes:
  * as-stored          -> chain-integrity check (the serialization reproduces the stored hashes);
  * integer round-trip -> recompute with each amount passed through amounts.to_units/from_units,
                          proving the planned integer-amount storage migration (doc/05) does
                          NOT change any block hash. This is the safety gate for that migration:
                          run it before and after, and require zero mismatches.

Run on a ledger (LMDB store directory, optional height range, optional hf2 height):
    python3 replay_verify.py [static/blockstore-ledger.db] [start] [end] [fork_height]
The start defaults to the mainnet checkpoint, the hf2 height to the node's lock-in sidecar for
static/ledger.db. Blocks are streamed in windows, so a long run never holds the ledger in memory (it is still a
full read: don't run it on a busy prod node). Exit code is non-zero if any block hash does not reproduce.
"""
import bismuth_serialize
import amounts

# Raw transactions-row column indexes.
H, TS, ADDR, RECIP, AMOUNT, SIG, PUBKEY, BLOCKHASH, FEE, REWARD, OP, OPENFIELD = range(12)


def verify_blocks(rows, integer_roundtrip=False, amounts_are_units=False, fork_height=None):
    """`rows` is an ordered list of raw 12-field transaction tuples (ascending block_height, then
    insertion order). Returns a list of mismatch dicts (empty == all good). The first block present
    is used only as the previous-hash anchor (its own hash can't be checked without its predecessor).

    amounts_are_units: rows come from an already-migrated ledger whose `amount` column holds integer
    atomic units (the new storage); reconstruct the legacy decimal with ``amounts.from_units``.
    integer_roundtrip: legacy decimal amounts, but route each through to_units/from_units to prove the
    migration preserves the hash.
    """
    blocks = []
    by_height = {}
    for r in rows:
        if r[H] not in by_height:
            by_height[r[H]] = []
            blocks.append(r[H])
        by_height[r[H]].append(r)

    mismatches = []
    prev_hash = None
    for i, height in enumerate(blocks):
        brows = by_height[height]
        stored = brows[0][BLOCKHASH]
        if i == 0:
            prev_hash = stored  # anchor only
            continue
        tx_list = []
        for r in brows:
            # reproduce the exact string forms digest hashed: canonical '%.2f' timestamp, '%.8f' amount
            timestamp = "%.2f" % float(r[TS])
            if amounts_are_units:
                amount = amounts.from_units(r[AMOUNT])
            elif integer_roundtrip:
                amount = amounts.from_units(amounts.to_units(r[AMOUNT]))
            else:
                amount = "%.8f" % float(r[AMOUNT])
            tx_list.append((timestamp, str(r[ADDR]), str(r[RECIP]), amount,
                            str(r[SIG]), str(r[PUBKEY]), str(r[OP]), str(r[OPENFIELD])))
        computed = bismuth_serialize.block_hash_at(height, fork_height, tx_list, prev_hash)
        if computed != stored:
            mismatches.append({"height": height, "stored": stored, "computed": computed})
        prev_hash = stored
    return mismatches


WINDOW = 2000   # blocks per read; consecutive windows overlap by one block (the previous-hash anchor)


def _main():
    import sys
    import block_store
    import fork
    import kvstore
    import ledger_checkpoint
    path = sys.argv[1] if len(sys.argv) > 1 else kvstore.store_path("static/ledger.db", "blockstore")
    # below the checkpoint a few early blocks carry a hash their rows do not give (the checkpoint digest covers them)
    start = int(sys.argv[2]) if len(sys.argv) > 2 else ledger_checkpoint.MAINNET.height
    end = int(sys.argv[3]) if len(sys.argv) > 3 else None
    fork_height = int(sys.argv[4]) if len(sys.argv) > 4 else fork.load_locked_height("static/ledger.db", "hf2")
    store = block_store.BlockStore(path, readonly=True)
    end = store.tip() if end is None else end
    found = {False: [], True: []}
    verifiable = 0
    lo = start
    try:
        while lo < end:
            hi = min(end, lo + WINDOW)
            rows = [r for _h, block in store.blocks_in_range(lo, hi) for r in block]
            verifiable += max(0, len({r[H] for r in rows}) - 1)
            for mode in found:
                found[mode] += verify_blocks(rows, integer_roundtrip=mode, fork_height=fork_height)
            lo = hi
    finally:
        store.close()
    print(f"hf2 fork height: {fork_height}")
    for label, mode in (("as-stored", False), ("integer-roundtrip", True)):
        print(f"{label}: {len(found[mode])} mismatch(es) over {verifiable} verifiable blocks")
        for x in found[mode][:10]:
            print("  ", x)
    sys.exit(0 if not (found[False] or found[True]) else 1)


if __name__ == "__main__":
    _main()
