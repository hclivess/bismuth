"""Token (v2) + alias derived index on **LMDB** (doc/26 storage rearchitecture, stage 2), owned by the
``plugins/tokens_aliases`` plugin (doc/27).

A derived projection of the ledger, never consensus: height-ordered secondary keys so a reorg rollback is a
range delete, atomic per-op write txns, and *materialized* indexes in place of per-query aggregation:

  meta       : b"tok_anchor"/b"alias_anchor" -> last-indexed height; b"seq" -> monotonic op counter
  tokreg     : token                         -> {h,ts,issuer,txid,supply}   (issuance; first name wins)
  seen       : txid                          -> b""                          (processed-tx dedup)
  cred       : token \0 recipient \0 H Q      -> amount   (received rows; SUM by recipient, height-bounded)
  deb        : token \0 address   \0 H Q      -> amount   (sent rows;     SUM by address,   height-bounded)
  addrtok    : address \0 token              -> refcount (reverse index: tokens an address has touched)
  tokset     : token                         -> count    (rows carrying this token: issue + valid xfers)
  journal    : H Q                           -> {k,tok,rcp,adr,amt,txid}    (token op undo log, by height)
  alias_fwd  : alias                         -> {a:address,h}               (first claimant wins)
  alias_rev  : address \0 H \0 alias         -> b""                          (an address's aliases, ordered)
  ajournal   : H Q                           -> {al:alias,a:address}        (alias op undo log, by height)

(``H`` = big-endian uint64 height, ``Q`` = big-endian uint64 per-op sequence — together they make the
journal/cred/deb keys reconstructable from one another, and let rollback range-scan by height.)

The overspend rule that decides whether a transfer is recorded is preserved EXACTLY, including the legacy
``credit: block_height < h`` / ``debit: block_height <= h`` asymmetry (you cannot re-spend tokens received
in the same block) — so the same transfers are accepted/rejected and the same balances result.

It never touches the canonical ledger. The plugin projects whole blocks in height order, each run of blocks in
one ``batch()``: the ops and the anchors land together, so an anchor means "every block up to here is in", and a
fresh store has anchor 0.

The sub-dbs are opened through ``kvstore.open_store`` (LMDB). Keys are raw byte layouts (token\0party\0HQ,
big-endian heights, ...) and values are JSON / decimal-string / b"" bytes (JSON via ``json.dumps`` with
fixed separators, not ``Codec``/msgpack). Ordered prefix/range scans go through ``KVTxn.iterate``/``range``,
and the per-db entry count in ``stats()`` uses ``KVStore.stat(db)``.

Deps: ``kvstore`` (``lmdb``). Values are JSON (small, readable).
"""
import contextlib
import json
import os
import struct
import threading

from kvstore import open_store

__version__ = "0.1.0"

_GIB = 1024 ** 3
_SEP = b"\x00"

_DBS = ["meta", "tokreg", "seen", "cred", "deb", "addrtok", "tokset",
        "journal", "alias_fwd", "alias_rev", "ajournal"]


def _hbe(height) -> bytes:
    return struct.pack(">Q", int(height))          # ordered height key: lexicographic == numeric


def _hq(height, seq) -> bytes:
    return struct.pack(">QQ", int(height), int(seq))   # 16-byte (height, seq) suffix


def _party_key(token: str, party: str, height, seq) -> bytes:
    """cred/deb key: token \0 party \0 <8B height><8B seq>. The \0 separators stop a token/party that is a
    prefix of another from colliding; the fixed 16-byte tail carries (height, seq) for rollback + bounds."""
    return token.encode() + _SEP + party.encode() + _SEP + _hq(height, seq)


def _party_prefix(token: str, party: str = None) -> bytes:
    if party is None:
        return token.encode() + _SEP
    return token.encode() + _SEP + party.encode() + _SEP


MAX_KEY = 511                                      # LMDB's limit


def storable(*names) -> bool:
    """Can these names make up the keys of an op? NUL separates the fields of a key, so a name carrying one could
    pass for another party's rows; and the names of one key, with its height and sequence, must fit an LMDB key."""
    try:
        names = [str(n).encode() for n in names]
    except UnicodeEncodeError:                     # half a surrogate pair
        return False
    return all(n and _SEP not in n for n in names) and sum(map(len, names)) + len(names) + 16 <= MAX_KEY


# Bumped when the projection rules change. A store of an older version is brought up to date once at open: emptied
# if it holds rows today's rules refuse, otherwise cut back to the part it certainly has whole. The plugin projects
# the rest again.
INDEX_VERSION = 3


class TokenIndex:
    """LMDB token + alias projection for ONE ledger. Single writer, many readers (LMDB MVCC); each mutating
    method is its own atomic write txn, or part of the ``batch()`` around it. Reorg rollback is a height
    range-delete + counter/refcount adjustment."""

    def __init__(self, path: str, map_size: int = 4 * _GIB, readonly: bool = False, sync: bool = True,
                 backend: str = "lmdb"):
        self.path = path
        # max_dbs=12 historically (11 named + headroom); the seam opens exactly the named sub-dbs.
        self.store = open_store(backend, path, dbs=_DBS, map_size=map_size, readonly=readonly, sync=sync)
        self.meta = self.store.open_db("meta")
        self.tokreg = self.store.open_db("tokreg")
        self.seen = self.store.open_db("seen")
        self.cred = self.store.open_db("cred")
        self.deb = self.store.open_db("deb")
        self.addrtok = self.store.open_db("addrtok")
        self.tokset = self.store.open_db("tokset")
        self.journal = self.store.open_db("journal")
        self.alias_fwd = self.store.open_db("alias_fwd")
        self.alias_rev = self.store.open_db("alias_rev")
        self.ajournal = self.store.open_db("ajournal")
        # kept for back-compat with callers/tests that introspect the env directly (lmdb backend only)
        self.env = getattr(self.store, "env", None)
        self._local = threading.local()             # .txn: the write txn of this thread's open batch
        if not readonly:
            self._upgrade()

    def _txn(self, write=False):
        current = getattr(self._local, "txn", None)
        return self.store.txn(write=write) if current is None else contextlib.nullcontext(current)

    @contextlib.contextmanager
    def batch(self):
        """Everything this thread does with the store inside the block is one atomic write txn; an exception
        leaves the store as it was. Other threads read the state before it, and wait to write."""
        if getattr(self._local, "txn", None) is not None:
            yield
            return
        with self.store.txn(write=True) as txn:
            self._local.txn = txn
            try:
                yield
            finally:
                self._local.txn = None

    def _upgrade(self):
        with self.batch(), self._txn() as txn:
            if self._get_int(txn, self.meta, b"version", 0) >= INDEX_VERSION:
                return
            if txn.count(self.meta):
                # Up to version 2 the history was not projected in height order, so an interrupted run could leave
                # an anchor above ops it had not applied; the lower anchor's own block may be half done as well.
                low = min(self.token_anchor(), self.alias_anchor())
                self.tokens_rollback(low)
                self.aliases_rollback(low)
            if self._has_refused_rows(txn):
                for db in (self.meta, self.tokreg, self.seen, self.cred, self.deb, self.addrtok, self.tokset,
                           self.journal, self.alias_fwd, self.alias_rev, self.ajournal):
                    txn.drop(db)
            txn.put(self.meta, b"version", str(INDEX_VERSION).encode())

    def _has_refused_rows(self, txn) -> bool:
        """Does the store hold a negative supply, or a token, address or alias with a NUL in its name?"""
        for k, v in txn.iterate(self.tokreg):
            if _SEP in bytes(k) or int(json.loads(v)["supply"]) < 0:
                return True
        for k, _v in txn.iterate(self.addrtok):          # address \0 token
            if bytes(k).count(_SEP) != 1:
                return True
        for k, v in txn.iterate(self.alias_fwd):
            if _SEP in bytes(k) or "\0" in json.loads(v)["a"]:
                return True
        return False

    # ---- meta helpers ----------------------------------------------------
    def _get_int(self, txn, db, key, default=0):
        v = txn.get(db, key)
        return int(v) if v is not None else default

    def _next_seq(self, txn) -> int:
        seq = self._get_int(txn, self.meta, b"seq", 0) + 1
        txn.put(self.meta, b"seq", str(seq).encode())
        return seq

    def _bump_anchor(self, txn, key, height):
        if int(height) > self._get_int(txn, self.meta, key, 0):
            txn.put(self.meta, key, str(int(height)).encode())

    def advance_anchors(self, height):
        """Both anchors -> ``height`` (never backwards): every block up to it has been projected, op or not,
        so a restart resumes there instead of rescanning from the last height that carried an op."""
        with self._txn(write=True) as txn:
            self._bump_anchor(txn, b"tok_anchor", height)
            self._bump_anchor(txn, b"alias_anchor", height)

    def indexed_height(self) -> int:
        """The highest height this store reflects: its anchors and its newest undo-journal entries."""
        with self._txn() as txn:
            top = max(self._get_int(txn, self.meta, b"tok_anchor", 0),
                      self._get_int(txn, self.meta, b"alias_anchor", 0))
            for db in (self.journal, self.ajournal):
                for k, _v in txn.range(db, reverse=True):
                    top = max(top, struct.unpack(">QQ", bytes(k))[0])
                    break
        return top

    def token_anchor(self) -> int:
        with self._txn() as txn:
            return self._get_int(txn, self.meta, b"tok_anchor", 0)

    def alias_anchor(self) -> int:
        with self._txn() as txn:
            return self._get_int(txn, self.meta, b"alias_anchor", 0)

    # ---- token registry / dedup reads (used by the scanner) --------------
    def has_token(self, token: str) -> bool:
        with self._txn() as txn:
            return txn.get(self.tokreg, token.encode()) is not None

    def has_txid(self, txid: str) -> bool:
        with self._txn() as txn:
            return txn.get(self.seen, txid.encode()) is not None

    # ---- bounded credit/debit (the EXACT overspend-check sums) ------------
    def _sum_party(self, db, token: str, party: str, height, inclusive: bool) -> int:
        """Σ amount over a party's rows for ``token`` with height < h (inclusive=False) or <= h (True).
        Credits count at block_height < h and debits at <= h (no same-block re-spend)."""
        prefix = _party_prefix(token, party)
        total = 0
        with self._txn() as txn:
            for k, v in txn.iterate(db, prefix=prefix):
                if len(k) != len(prefix) + 16:            # another party's row
                    continue
                h = struct.unpack(">QQ", k[-16:])[0]
                if (h <= height) if inclusive else (h < height):
                    total += int(v)
        return total

    def token_credit(self, token: str, address: str, below_height) -> int:
        """received-so-far for the overspend check: recipient credits at block_height < below_height."""
        return self._sum_party(self.cred, token, address, int(below_height), inclusive=False)

    def token_debit(self, token: str, address: str, upto_height) -> int:
        """sent-so-far for the overspend check: address debits at block_height <= upto_height."""
        return self._sum_party(self.deb, token, address, int(upto_height), inclusive=True)

    # ---- token writes (atomic per op) ------------------------------------
    def register_issue(self, height, ts, token: str, issuer: str, txid: str, supply) -> bool:
        """Register a new token (issuance). First name wins; idempotent (already-registered or
        already-seen-txid → no-op). The issuance row credits ``issuer`` with the full supply (legacy stores
        recipient=issuer, address='issued'), and counts as one ``tokset`` row (matches GROUP BY token).
        A negative supply, or names no key can be made of (``storable``), registers nothing."""
        try:
            supply = int(supply)
        except (TypeError, ValueError):
            supply = 0
        if supply < 0 or not (storable(token, issuer) and storable(token, "issued")):
            return False
        tb, xb = token.encode(), txid.encode()
        with self._txn(write=True) as txn:
            if txn.get(self.tokreg, tb) is not None or txn.get(self.seen, xb) is not None:
                return False
            seq = self._next_seq(txn)
            txn.put(self.tokreg, tb, json.dumps({"h": int(height), "ts": ts, "issuer": issuer,
                                                 "txid": txid, "supply": supply}).encode())
            txn.put(self.seen, xb, b"")
            # issuance: recipient=issuer credited the supply, address='issued' debited it (legacy mirror)
            txn.put(self.cred, _party_key(token, issuer, height, seq), str(supply).encode())
            txn.put(self.deb, _party_key(token, "issued", height, seq), str(supply).encode())
            self._incr_addrtok(txn, issuer, token, +1)
            self._incr_addrtok(txn, "issued", token, +1)
            self._incr_count(txn, self.tokset, tb, +1)
            txn.put(self.journal, _hq(height, seq), json.dumps({"k": "issue", "tok": token, "rcp": issuer,
                    "adr": "issued", "amt": supply, "txid": txid}).encode())
            self._bump_anchor(txn, b"tok_anchor", height)
            return True

    def apply_transfer(self, height, ts, token: str, sender: str, recipient: str, txid: str, amount) -> bool:
        """Record a VALID transfer (caller already checked the balance). Debits sender, credits recipient,
        links both addresses to the token, counts one ``tokset`` row. Idempotent on txid."""
        if not (storable(token, sender) and storable(token, recipient)):
            return False
        amount = int(amount)
        xb = txid.encode()
        with self._txn(write=True) as txn:
            if txn.get(self.seen, xb) is not None:
                return False
            seq = self._next_seq(txn)
            txn.put(self.seen, xb, b"")
            txn.put(self.cred, _party_key(token, recipient, height, seq), str(amount).encode())
            txn.put(self.deb, _party_key(token, sender, height, seq), str(amount).encode())
            self._incr_addrtok(txn, sender, token, +1)
            self._incr_addrtok(txn, recipient, token, +1)
            self._incr_count(txn, self.tokset, token.encode(), +1)
            txn.put(self.journal, _hq(height, seq), json.dumps({"k": "transfer", "tok": token, "rcp": recipient,
                    "adr": sender, "amt": amount, "txid": txid, "ts": ts}).encode())
            self._bump_anchor(txn, b"tok_anchor", height)
            return True

    def mark_noop(self, height, txid: str) -> bool:
        """Record an INVALID transfer as a no-op (legacy inserts an empty placeholder row): mark the txid
        seen so it is never reprocessed, journal it (kind=noop) so a rollback re-opens it. No balance/links."""
        xb = txid.encode()
        with self._txn(write=True) as txn:
            if txn.get(self.seen, xb) is not None:
                return False
            seq = self._next_seq(txn)
            txn.put(self.seen, xb, b"")
            txn.put(self.journal, _hq(height, seq), json.dumps({"k": "noop", "txid": txid}).encode())
            self._bump_anchor(txn, b"tok_anchor", height)
            return True

    def _incr_addrtok(self, txn, address: str, token: str, delta: int):
        key = address.encode() + _SEP + token.encode()
        n = self._get_int(txn, self.addrtok, key, 0) + delta
        if n > 0:
            txn.put(self.addrtok, key, str(n).encode())
        else:
            txn.delete(self.addrtok, key)

    def _incr_count(self, txn, db, key: bytes, delta: int):
        n = self._get_int(txn, db, key, 0) + delta
        if n > 0:
            txn.put(db, key, str(n).encode())
        else:
            txn.delete(db, key)

    # ---- token reads (the query surface: tokensget / /api/tokens / /api/token) ----
    def token_balance(self, token: str, address: str) -> int:
        """Unbounded credit-minus-debit (the ``tokensget`` balance: Σ received − Σ sent for this token)."""
        cred = self._sum_party(self.cred, token, address, 1 << 63, inclusive=True)
        deb = self._sum_party(self.deb, token, address, 1 << 63, inclusive=True)
        return cred - deb

    def tokens_user(self, address: str):
        """DISTINCT tokens an address has touched (sender OR recipient), as the list of 1-tuples
        ``[(token,), ...]`` the wire command iterates."""
        prefix = address.encode() + _SEP
        out = []
        with self._txn() as txn:
            for k, _ in txn.iterate(self.addrtok, prefix=prefix):
                out.append((k[len(prefix):].decode(),))
        return out

    def token_txs_for_address(self, address: str, limit: int = 100):
        """Token transfers (sent OR received) involving ``address``, newest height first, each a dict
        ``{token, block_height, timestamp, sender, recipient, amount, signature}``.

        Targeted, not a full scan: addrtok gives the address's tokens; each token's cred (received) and deb
        (sent) rows carry the (height, seq) that keys the journal record with the full transfer. A
        self-transfer appears in both cred and deb under the same (height, seq) and is deduped."""
        tokens = [t for (t,) in self.tokens_user(address)]
        rows = {}                                          # (height,seq) bytes -> row, dedups self-sends
        with self._txn() as txn:
            for token in tokens:
                prefix = _party_prefix(token, address)
                for db in (self.cred, self.deb):
                    for k, _v in txn.iterate(db, prefix=prefix):
                        if len(k) != len(prefix) + 16:      # another party's row
                            continue
                        hq = bytes(k[-16:])                 # == _hq(height, seq) == the journal key
                        if hq in rows:
                            continue
                        rec = txn.get(self.journal, hq)
                        if not rec:
                            continue
                        j = json.loads(rec)
                        if j.get("k") != "transfer":
                            continue
                        h, _s = struct.unpack(">QQ", hq)
                        rows[hq] = {"token": j.get("tok"), "block_height": int(h), "timestamp": j.get("ts"),
                                    "sender": j.get("adr"), "recipient": j.get("rcp"),
                                    "amount": j.get("amt"), "signature": j.get("txid")}
        ordered = sorted(rows.values(), key=lambda r: (r["block_height"], r["signature"] or ""), reverse=True)
        return ordered[:max(1, int(limit))]

    def _group_sums(self, db, token: str) -> dict:
        """{party: Σ amount} over all of a token's cred/deb rows (the GROUP BY recipient/address queries)."""
        prefix = _party_prefix(token)
        sums = {}
        with self._txn() as txn:
            for k, v in txn.iterate(db, prefix=prefix):
                party = k[len(prefix):-17].decode()      # strip token\0 ... and the \0 + 16-byte tail
                if len(k) < len(prefix) + 17 or "\0" in party:
                    continue
                sums[party] = sums.get(party, 0) + int(v)
        return sums

    def token_transfers(self, token: str) -> int:
        with self._txn() as txn:
            return self._get_int(txn, self.tokset, token.encode(), 0)

    def tokens_list(self, limit: int = 500):
        """All tokens ranked by row count desc (``/api/tokens``): [{"token","transfers"}]."""
        rows = []
        with self._txn() as txn:
            for k, v in txn.iterate(self.tokset):
                rows.append((k.decode(), int(v)))
        rows.sort(key=lambda r: -r[1])
        return rows[:limit]

    def token_detail(self, token: str, limit: int = 200, offset: int = 0):
        """``/api/token`` holders/supply/transfers, or None if the token is unknown (no rows). The holders
        array (sorted by balance desc) is windowed by ``limit`` (default 200, clamped 1..1000) and
        ``offset``, and the result carries ``holder_count`` (the full total), ``holders_returned``,
        ``offset``, ``limit`` and ``truncated`` so a caller can tell when the array is partial and page
        through the rest. ``supply``/``holder_count`` are always the full-set aggregates regardless of the
        window. (The holders array used to be silently capped at the top 200 with no flag.)"""
        credits = self._group_sums(self.cred, token)
        debits = self._group_sums(self.deb, token)
        holders = []
        for addr in (set(credits) | set(debits)):
            bal = credits.get(addr, 0) - debits.get(addr, 0)
            if bal > 0:
                holders.append({"address": addr, "balance": bal})
        holders.sort(key=lambda h: -h["balance"])
        transfers = self.token_transfers(token)
        if not holders and not transfers:
            return None
        limit = max(1, min(int(limit), 1000))
        offset = max(0, int(offset))
        total = len(holders)
        window = holders[offset:offset + limit]
        return {"token": token, "supply": sum(h["balance"] for h in holders),
                "holder_count": total, "transfers": transfers, "holders": window,
                "holders_returned": len(window), "offset": offset, "limit": limit,
                "truncated": (offset + len(window)) < total}

    # ---- token rollback (reorg: drop everything at height >= h) -----------
    def tokens_rollback(self, height):
        """Undo every token op at block_height >= ``height``: range-scan the height-ordered journal, reverse
        each op's cred/deb/addrtok/count/registry/seen effects, and lower the anchor to height-1. Mirrors
        dropping every token op at or above ``height`` (so a later pass re-applies the range)."""
        floor = _hbe(int(height))
        with self._txn(write=True) as txn:
            entries = [(bytes(k), json.loads(v)) for k, v in txn.range(self.journal, start=floor)]
            for jk, op in entries:
                h, seq = struct.unpack(">QQ", jk)
                kind = op["k"]
                if kind in ("issue", "transfer"):
                    token = op["tok"]
                    txn.delete(self.cred, _party_key(token, op["rcp"], h, seq))
                    txn.delete(self.deb, _party_key(token, op["adr"], h, seq))
                    self._incr_addrtok(txn, op["rcp"], token, -1)
                    self._incr_addrtok(txn, op["adr"], token, -1)
                    self._incr_count(txn, self.tokset, token.encode(), -1)
                    if kind == "issue":
                        txn.delete(self.tokreg, token.encode())
                    txn.delete(self.seen, op["txid"].encode())
                else:  # noop
                    txn.delete(self.seen, op["txid"].encode())
                txn.delete(self.journal, jk)
            # lower the anchor to the rollback point, never raise it: an anchor below it (history not yet
            # projected) must stay, or the next backfill would skip that history
            txn.put(self.meta, b"tok_anchor", str(max(0, min(self._get_int(txn, self.meta, b"tok_anchor", 0),
                                                             int(height) - 1))).encode())

    # ---- alias writes ----------------------------------------------------
    def has_alias(self, alias: str) -> bool:
        with self._txn() as txn:
            return txn.get(self.alias_fwd, alias.encode()) is not None

    def register_alias(self, height, address: str, alias: str) -> bool:
        """Register ``alias -> address`` (first claimant wins; idempotent if already registered)."""
        if not storable(address, alias):
            return False
        ab = alias.encode()
        with self._txn(write=True) as txn:
            if txn.get(self.alias_fwd, ab) is not None:
                self._bump_anchor(txn, b"alias_anchor", height)
                return False
            seq = self._next_seq(txn)
            txn.put(self.alias_fwd, ab, json.dumps({"a": address, "h": int(height)}).encode())
            txn.put(self.alias_rev, address.encode() + _SEP + _hbe(height) + _SEP + ab, b"")
            txn.put(self.ajournal, _hq(height, seq), json.dumps({"al": alias, "a": address}).encode())
            self._bump_anchor(txn, b"alias_anchor", height)
            return True

    def alias_owner(self, alias: str):
        """Current owner address of ``alias``, or None if unclaimed/free."""
        with self._txn() as txn:
            v = txn.get(self.alias_fwd, alias.encode())
        return json.loads(v)["a"] if v is not None else None

    def transfer_alias(self, height, sender: str, recipient: str, alias: str) -> bool:
        """Move ``alias`` ownership sender -> recipient (alias:transfer). No-op unless ``sender`` is the
        current owner. Records a reorg-undo entry carrying the prior owner + height so a rollback restores it."""
        if not storable(recipient, alias):
            return False
        ab = alias.encode()
        with self._txn(write=True) as txn:
            cur = txn.get(self.alias_fwd, ab)
            if cur is None or json.loads(cur)["a"] != sender:
                self._bump_anchor(txn, b"alias_anchor", height)
                return False
            prev_h = int(json.loads(cur)["h"])
            seq = self._next_seq(txn)
            txn.put(self.alias_fwd, ab, json.dumps({"a": recipient, "h": int(height)}).encode())
            txn.delete(self.alias_rev, sender.encode() + _SEP + _hbe(prev_h) + _SEP + ab)
            txn.put(self.alias_rev, recipient.encode() + _SEP + _hbe(height) + _SEP + ab, b"")
            txn.put(self.ajournal, _hq(height, seq), json.dumps({"k": "transfer", "al": alias, "a": recipient,
                    "prev": sender, "prev_h": prev_h}).encode())
            self._bump_anchor(txn, b"alias_anchor", height)
            return True

    def free_alias(self, height, sender: str, alias: str) -> bool:
        """Release ``alias`` (alias:free) so it can be claimed again. No-op unless ``sender`` is the current
        owner. The reorg-undo entry restores the prior owner on a rollback."""
        if not storable(alias):
            return False
        ab = alias.encode()
        with self._txn(write=True) as txn:
            cur = txn.get(self.alias_fwd, ab)
            if cur is None or json.loads(cur)["a"] != sender:
                self._bump_anchor(txn, b"alias_anchor", height)
                return False
            prev_h = int(json.loads(cur)["h"])
            seq = self._next_seq(txn)
            txn.delete(self.alias_fwd, ab)
            txn.delete(self.alias_rev, sender.encode() + _SEP + _hbe(prev_h) + _SEP + ab)
            txn.put(self.ajournal, _hq(height, seq), json.dumps({"k": "free", "al": alias,
                    "prev": sender, "prev_h": prev_h}).encode())
            self._bump_anchor(txn, b"alias_anchor", height)
            return True

    # ---- alias reads -----------------------------------------------------
    def addfromalias(self, alias: str) -> str:
        with self._txn() as txn:
            v = txn.get(self.alias_fwd, alias.encode())
        return json.loads(v)["a"] if v is not None else "No alias"

    def _aliases_for(self, address: str):
        """Every alias of ``address`` in registration (height) order — the suffix of the alias_rev keys."""
        prefix = address.encode() + _SEP
        out = []
        with self._txn() as txn:
            for k, _ in txn.iterate(self.alias_rev, prefix=prefix):
                out.append(k[len(prefix) + 8 + 1:].decode())   # strip address\0 + 8B height + \0
        return out

    def aliases_of(self, address: str) -> list:
        """Plain list of an address's aliases (registration order); ``[]`` if none. (The REST-friendly
        read; ``aliasget`` keeps the legacy ``[[alias]]``/``[[address]]`` wire shape.)"""
        return self._aliases_for(address)

    def aliasget(self, address: str):
        """All aliases of an address as the wire shape ``[[alias], ...]``; ``[[address]]`` if none."""
        rows = [[a] for a in self._aliases_for(address)]
        return rows if rows else [[address]]

    def aliasesget(self, addresses):
        """First alias (earliest height) per address, else the address itself — matches the legacy LIMIT 1."""
        results = []
        for address in addresses:
            aliases = self._aliases_for(address)
            results.append(aliases[0] if aliases else address)
        return results

    # ---- alias rollback --------------------------------------------------
    def aliases_rollback(self, height):
        """Undo every alias op at block_height >= ``height`` and reset the anchor. Handles register (legacy
        ``alias=`` and ``alias:register``), ``alias:transfer`` and ``alias:free``. Ops are undone in REVERSE
        (newest first) so a register->transfer->free stack on one alias unwinds to the correct prior state."""
        floor = _hbe(int(height))
        with self._txn(write=True) as txn:
            entries = [(bytes(k), json.loads(v)) for k, v in txn.range(self.ajournal, start=floor)]
            for jk, op in reversed(entries):
                h = struct.unpack(">QQ", jk)[0]
                kind = op.get("k", "register")              # legacy entries have no "k" -> register
                ab = op["al"].encode()
                if kind == "register":
                    address = op["a"]
                    # only drop the forward map if THIS registration is the one that currently holds it
                    fwd = txn.get(self.alias_fwd, ab)
                    if fwd is not None and json.loads(fwd).get("h") == h:
                        txn.delete(self.alias_fwd, ab)
                    txn.delete(self.alias_rev, address.encode() + _SEP + _hbe(h) + _SEP + ab)
                elif kind == "transfer":
                    # this op moved the alias to op["a"] at h; restore it to the prior owner
                    new_owner, prev, prev_h = op["a"], op["prev"], int(op["prev_h"])
                    txn.delete(self.alias_rev, new_owner.encode() + _SEP + _hbe(h) + _SEP + ab)
                    txn.put(self.alias_fwd, ab, json.dumps({"a": prev, "h": prev_h}).encode())
                    txn.put(self.alias_rev, prev.encode() + _SEP + _hbe(prev_h) + _SEP + ab, b"")
                elif kind == "free":
                    prev, prev_h = op["prev"], int(op["prev_h"])
                    txn.put(self.alias_fwd, ab, json.dumps({"a": prev, "h": prev_h}).encode())
                    txn.put(self.alias_rev, prev.encode() + _SEP + _hbe(prev_h) + _SEP + ab, b"")
                txn.delete(self.ajournal, jk)
            txn.put(self.meta, b"alias_anchor", str(max(0, min(self._get_int(txn, self.meta, b"alias_anchor", 0),
                                                               int(height) - 1))).encode())

    # ---- stats / lifecycle -----------------------------------------------
    def stats(self) -> dict:
        with self._txn() as txn:
            tok_anchor = self._get_int(txn, self.meta, b"tok_anchor", 0)
            alias_anchor = self._get_int(txn, self.meta, b"alias_anchor", 0)
        return {"tokens": self.store.stat(self.tokreg)["entries"],
                "aliases": self.store.stat(self.alias_fwd)["entries"],
                "tok_anchor": tok_anchor,
                "alias_anchor": alias_anchor}

    def close(self):
        try:
            self.store.close()
        except Exception:
            pass


def open_for(ledger_path: str) -> "TokenIndex":
    """Open the LMDB token/alias index NAMESPACED BY LEDGER FILENAME — tokenindex-<ledger> — so a regnet
    run can never hand its token/alias projection to a mainnet node (the doc/18 pollution class),
    rebuilt from the ledger by the tokens_aliases plugin."""
    base = os.path.basename(ledger_path) or "ledger.db"
    path = os.path.join(os.path.dirname(ledger_path) or ".", "tokenindex-%s" % base)
    return TokenIndex(path)
