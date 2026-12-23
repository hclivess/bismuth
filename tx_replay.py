"""Pre-fork replay protection by CONTENT.

Before hf2 a transaction's only identity is its signature string, and one signature has several valid
spellings: base64 decoders ignore spare bits and junk characters, and an ECDSA (r, s) also verifies as
(r, n - s). Anyone can therefore re-encode the signature of a confirmed payment and have it applied again.
Post-fork the content txid closes this. Pre-fork (and for the first hours after the fork, against pre-fork
rows) a transaction whose content (timestamp, sender, recipient,
amount, operation, openfield) equals a confirmed one of the same sender is a replay and is refused.

A replay has to carry the original timestamp, and a block refuses transactions more than two hours older than
itself, so only the sender's recent transactions are looked at.
"""
import amounts
import block_store
from fork import is_post_fork


class NotPeerFault(ValueError):
    """A block could not be judged, or was refused, for a reason of our own: whoever sent it is not punished."""


class StaleBlock(ValueError):
    """The chain already holds this block, or part of it. Expected of a submitted block that came late; from a peer
    serving blocks on top of the tip we told it, it is an invalid block like any other."""

# Mainnet blocks above this height are checked. Older history is final and is synced exactly as it was accepted.
MAINNET_START_HEIGHT = 5131000
LOOKBACK_SECONDS = 4 * 3600         # generous: the block rule is 2 h between tx and block timestamp


def content_check_active(node, height) -> bool:
    """Do the rules tightened in 4.7.0.2 (content replay, signed zero, exact parent time) apply at ``height``?"""
    return not getattr(node, "is_mainnet", False) or int(height) > MAINNET_START_HEIGHT


def replay_horizon(node, store, height, block_timestamp):
    """The highest block whose contents a block at ``height`` is checked against, or None for no check.
    Post-fork the txid index does the job, except that pre-fork rows are not in it: while a pre-fork
    timestamp is still young enough to be accepted, the pre-fork rows are checked by content."""
    fork_height = getattr(node, "fork_height", None)
    if not is_post_fork(fork_height, height):
        return int(height) - 1 if content_check_active(node, height) else None
    last_old = int(fork_height) - 1
    row = store.coinbase(last_old)
    if row is None or float(block_timestamp) > float(row[block_store.TS]) + LOOKBACK_SECONDS:
        return None
    return last_old


def content_key(timestamp, address, recipient, amount, operation, openfield):
    """Comparable content of a tx: ``amount`` in integer units, the other fields as they are stored."""
    return ("%.2f" % float(timestamp), str(address), str(recipient), int(amount),
            str(operation), str(openfield))


def _confirmed_contents(store, address, oldest_ts, max_height):
    """Content keys of ``address``'s confirmed sends in blocks not older than ``oldest_ts``."""
    seen, skip, page = set(), 0, 200
    while True:
        rows = store.address_rows(address, role="sender", hi=max_height, skip=skip, limit=page)
        for r in rows:
            # r = (height, ts, address, recipient, amount, sig, pubkey, block_hash, fee, reward, op, openfield)
            if float(r[1]) < oldest_ts:
                return seen
            if not r[9]:
                seen.add(content_key(r[1], r[2], r[3], block_store.units(r[4]), r[10], r[11]))
        if len(rows) < page:
            return seen
        skip += page


def _wire_key(tx):
    return content_key(tx[0], tx[1], tx[2], amounts.to_units(tx[3]), tx[6], tx[7])


def is_replay(store, tx, max_height) -> bool:
    """Is the 8-field tx's content already confirmed at or below ``max_height``?"""
    return _wire_key(tx) in _confirmed_contents(store, tx[1], float(tx[0]) - LOOKBACK_SECONDS, max_height)


def check_block(store, transactions, max_height) -> None:
    """Raise ValueError when a (converted, non-coinbase) tx repeats a confirmed one or another in the block."""
    by_sender = {}
    for tx in transactions:
        by_sender.setdefault(tx[1], []).append(tx)
    for address, txs in by_sender.items():
        seen = _confirmed_contents(store, address, min(float(t[0]) for t in txs) - LOOKBACK_SECONDS, max_height)
        for tx in txs:
            key = _wire_key(tx)
            if key in seen:
                raise StaleBlock(f"Transaction {str(tx[4])[:10]} already in ledger (same content, other signature)")
            seen.add(key)
