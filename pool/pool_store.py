"""Optipoolware's own persistence: ONE LMDB environment (``poolstore/``) via the node's ``kvstore``.

It holds the pool's local state only — never the ledger (chain data comes from the node REST):

  * ``shares``  : u64 seq -> JSON share record {address, shares, timestamp, paid, rate, name, workers, subname, height}
                  (the current round; ``height`` is the height of the block the share was mined for. Shares
                  counted by a payout run move to ``archive``)
  * ``archive`` : u64 seq -> JSON share record (paid shares, kept for history)
  * ``nonces``  : nonce bytes -> b"" (share-reuse guard for the current round; cleared every payout run)
  * ``meta``    : b"seq" -> the monotonic record counter; b"rewards" -> height up to which the pool's
                  block rewards were already distributed
  * ``owed``    : recipient -> decimal string: what the pool owes it and has not put into a tx yet, in 1e-8 BIS
  * ``sent``    : u64 seq -> JSON {recipient, units, tx}: a signed payout tx until it is confirmed deep enough;
                  ``units`` is what it took out of ``owed`` (its amount + fee)

A payout run is one transaction, ``distribute``: shares and rewards leave the round exactly when the amounts enter
``owed``. From there every unit is in ``owed``, in ``sent`` or confirmed on the chain, whatever crashes in between.
A store of an older version just gains the two new, empty databases; its shares have no ``height``.

Every mutation is one LMDB write transaction, so the pool server's HTTP threads, the payout thread and a
concurrent ``optiexplorer`` reader in another process all see consistent state with no retry loops.
The round is small (it is cleared hourly), so the aggregate queries are plain scans.
"""
import json
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from kvstore import Codec, open_store  # noqa: E402

DEFAULT_PATH = "poolstore"          # relative to the working dir (the pool runs from the repo root)
_DBS = ["shares", "archive", "nonces", "meta", "owed", "sent"]
FIELDS = ("address", "shares", "timestamp", "paid", "rate", "name", "workers", "subname", "height")


def _dump(rec):
    return json.dumps(rec, separators=(",", ":")).encode()


def _load(buf):
    return json.loads(bytes(buf))


def _paid(rec):
    return str(rec.get("paid")) == "1"


def countable(rec, max_height=None):
    """Is this share unpaid and not for a block above ``max_height``? (Shares of older versions have no height;
    they always count.)"""
    return not _paid(rec) and (max_height is None or rec.get("height") is None or int(rec["height"]) <= max_height)


class PoolStore:
    def __init__(self, path=DEFAULT_PATH, map_size=1 << 30, readonly=False):
        if not readonly:
            os.makedirs(path, exist_ok=True)
        self.path = path
        self.store = open_store("lmdb", path, dbs=_DBS, map_size=map_size, readonly=readonly, lock=True)
        self.shares = self.store.open_db("shares")
        self.archive = self.store.open_db("archive")
        self.nonces = self.store.open_db("nonces")
        self.meta = self.store.open_db("meta")
        self.owed_db = self.store.open_db("owed")
        self.sent_db = self.store.open_db("sent")

    # ------------------------------------------------------------------ writes
    def _next_seq(self, txn):
        v = txn.get(self.meta, b"seq")
        n = (Codec.unhkey(v) if v is not None else 0) + 1
        txn.put(self.meta, b"seq", Codec.hkey(n))
        return Codec.hkey(n)

    def record_share(self, nonce, rec):
        """Atomically: refuse a reused ``nonce`` (returns False), else remember it and append the share
        record (returns True)."""
        nk = str(nonce).encode()
        with self.store.txn(write=True) as txn:
            if txn.get(self.nonces, nk) is not None:
                return False
            txn.put(self.nonces, nk, b"")
            txn.put(self.shares, self._next_seq(txn), _dump({f: rec.get(f) for f in FIELDS}))
            return True

    def nonce_seen(self, nonce):
        with self.store.txn() as txn:
            return txn.get(self.nonces, str(nonce).encode()) is not None

    def add_share(self, rec):
        """Append a share record without the nonce guard (operator tooling / tests)."""
        with self.store.txn(write=True) as txn:
            txn.put(self.shares, self._next_seq(txn), _dump({f: rec.get(f) for f in FIELDS}))

    def _archive_paid(self, txn, counted=lambda k, rec: False):
        """Move the paid shares, and those ``counted`` picks, to the archive; clear the nonce guard."""
        moved = 0
        for k, v in list(txn.iterate(self.shares)):
            rec = _load(v)
            if not _paid(rec):
                if not counted(bytes(k), rec):
                    continue
                rec["paid"] = "1"
            txn.put(self.archive, k, _dump(rec))
            txn.delete(self.shares, k)
            moved += 1
        txn.drop(self.nonces)
        return moved

    def close_round(self):
        """Archive paid shares and clear the nonce guard, in ONE transaction. Returns the number archived."""
        with self.store.txn(write=True) as txn:
            return self._archive_paid(txn)

    def distribute(self, credits, addresses, rewards_to, upto, max_height=None):
        """One payout run, in ONE transaction: add ``credits`` ({recipient: units}) to what the pool owes, archive
        the shares of ``addresses`` they pay for, and remember that the rewards up to ``rewards_to`` are
        distributed. The shares are those the run counted: recorded up to ``upto`` (from ``unpaid_snapshot``)
        for blocks up to ``max_height``."""
        hi, addresses = Codec.hkey(upto), set(addresses)
        with self.store.txn(write=True) as txn:
            done = txn.get(self.meta, b"rewards")
            if done is not None and Codec.unhkey(done) >= int(rewards_to):
                raise ValueError("the rewards up to %d were already distributed" % rewards_to)
            txn.put(self.meta, b"rewards", Codec.hkey(int(rewards_to)))
            for recipient, units in credits.items():
                self._add_owed(txn, recipient, units)
            return self._archive_paid(txn, lambda k, rec: k <= hi and rec.get("address") in addresses and
                                      countable(rec, max_height))

    def _add_owed(self, txn, recipient, units):
        key = str(recipient).encode()
        total = int(bytes(txn.get(self.owed_db, key) or b"0")) + int(units)
        if total < 0:
            raise ValueError("%s is owed less than that" % recipient)
        if total:
            txn.put(self.owed_db, key, b"%d" % total)
        else:
            txn.delete(self.owed_db, key)

    def start_payment(self, recipient, units, tx):
        """Move ``units`` from ``owed`` into the signed payout ``tx``, BEFORE it is sent. Returns its key."""
        with self.store.txn(write=True) as txn:
            self._add_owed(txn, recipient, -int(units))
            seq = self._next_seq(txn)
            txn.put(self.sent_db, seq, _dump({"recipient": recipient, "units": int(units), "tx": list(tx)}))
            return Codec.unhkey(seq)

    def finish_payment(self, seq, returned=False):
        """Forget a payout tx: it is confirmed, or (``returned``) can never confirm and is owed again."""
        with self.store.txn(write=True) as txn:
            row = txn.get(self.sent_db, Codec.hkey(seq))
            if row is None:
                return
            if returned:
                row = _load(row)
                self._add_owed(txn, row["recipient"], row["units"])
            txn.delete(self.sent_db, Codec.hkey(seq))

    # ------------------------------------------------------------------ reads
    def rewards_paid_to(self):
        """The height the last ``distribute`` stored, or None before the first payout."""
        with self.store.txn() as txn:
            v = txn.get(self.meta, b"rewards")
            return Codec.unhkey(v) if v is not None else None

    def all_shares(self):
        """Every share record of the current round, in insertion order."""
        with self.store.txn() as txn:
            return [_load(v) for _k, v in txn.iterate(self.shares)]

    def unpaid(self):
        return [r for r in self.all_shares() if not _paid(r)]

    def unpaid_snapshot(self):
        """``(unpaid records, seq)`` read in ONE transaction; pass ``seq`` to ``distribute(upto=)`` so only
        the shares in this snapshot are used up."""
        with self.store.txn() as txn:
            v = txn.get(self.meta, b"seq")
            seq = Codec.unhkey(v) if v is not None else 0
            recs = [_load(val) for _k, val in txn.iterate(self.shares)]
        return [r for r in recs if not _paid(r)], seq

    def has_shares(self):
        with self.store.txn() as txn:
            return txn.count(self.shares) > 0

    def archived(self):
        with self.store.txn() as txn:
            return [_load(v) for _k, v in txn.iterate(self.archive)]

    def owed(self):
        """``{recipient: units}`` not in a payout tx yet."""
        if self.owed_db.raw is None:                 # opened read-only on a store of an older version
            return {}
        with self.store.txn() as txn:
            return {bytes(k).decode(): int(bytes(v)) for k, v in txn.iterate(self.owed_db)}

    def sent(self):
        """``[(key, {recipient, units, tx})]``: the payout txs not known to be confirmed, oldest first."""
        if self.sent_db.raw is None:
            return []
        with self.store.txn() as txn:
            return [(Codec.unhkey(k), _load(v)) for k, v in txn.iterate(self.sent_db)]

    def close(self):
        self.store.close()


def unpaid_sum_by_address(records):
    """``{address: sum(shares)}`` over the unpaid records (insertion order of first appearance)."""
    out = {}
    for r in records:
        if not _paid(r):
            out[r["address"]] = out.get(r["address"], 0) + float(r.get("shares") or 0)
    return {a: int(v) if float(v).is_integer() else v for a, v in out.items()}
