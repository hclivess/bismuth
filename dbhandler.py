"""
Ledger access for the node: ``DbHandler`` is a thin facade over the ONE LMDB ledger
(``block_store.BlockStore``). It keeps the semantic read helpers the node has always called
(``last_block_hash``, ``pubkeyget``, ``blocksync`` …), the block commit, and the reorg rollback. Every
handler shares the process-wide store (``block_store.open_ledger``), so constructing one is free.
"""
import sys

import amounts

import essentials

import block_store
import difficulty
import ledger_checkpoint


class DbHandler:
    def __init__(self, store, logger=None, node=None):
        self.store = store
        self.logger = logger
        self.node = node
        self._pubkey_cache = {}
        self._pubkey_gen = getattr(store, "generation", 0)

    @classmethod
    def for_node(cls, node):
        return cls(node.ledger, getattr(node, "logger", None), node=node)

    def _fork_height(self):
        return getattr(self.node, "fork_height", None) if self.node is not None else None

    # ------------------------------------------------------------------ tip
    def block_height_max(self):
        return self.store.tip()

    def block_height_max_diff(self):
        return self.store.last_difficulty()[0]

    def last_block_hash(self):
        tip = self.store.tip()
        return None if tip is None else self.store.block_hash(tip)

    def last_block_timestamp(self):
        return difficulty.parent_timestamp(self.store, self._fork_height())

    def last_mining_tx(self):
        """The tip block's mining tx (typed row)."""
        tip = self.store.tip()
        return self.store.coinbase(tip) if tip is not None else None

    def block_max_ram(self):
        """The tip block's last row, formatted (block_height / block_hash / …)."""
        tip = self.store.tip()
        rows = self.store.get_block(tip) if tip is not None else None
        return essentials.format_raw_tx(rows[-1]) if rows else None

    def difflast(self):
        return self.store.last_difficulty()

    # ------------------------------------------------------------------ lookups
    def block_height_from_hash(self, block_hash):
        try:
            return self.store.height_by_hash(block_hash)
        except Exception:
            return None

    def pubkeyget(self, address):
        gen = getattr(self.store, "generation", 0)
        if gen != self._pubkey_gen:          # a rollback (through any handler) may have dropped the first tx
            self._pubkey_cache.clear()
            self._pubkey_gen = gen
        if address in self._pubkey_cache:
            return self._pubkey_cache[address]
        result = self.store.first_pubkey(address)
        if result is None:
            raise ValueError(f"no public key on the ledger for {address}")
        self._pubkey_cache[address] = result
        return result

    def _genesis_op(self, node, operation, default):
        """The newest transaction of the genesis address with ``operation``, looked up once per block."""
        tip = self.store.tip(), getattr(self.store, "generation", 0)
        cache = getattr(node, "_genesis_ops", None)
        if cache is None or cache[0] != tip:
            found = {}
            for r in self.store.address_rows(node.genesis, role="sender", limit=None):
                if r[block_store.OP] in ("ann", "annver"):
                    found.setdefault(r[block_store.OP], r[block_store.OF])
            cache = node._genesis_ops = (tip, found)
        return cache[1].get(operation, default)

    def annverget(self, node):
        return self._genesis_op(node, "annver", "?")

    def annget(self, node):
        return self._genesis_op(node, "ann", "No announcement")

    def blocksync(self, block):
        """The blocks after ``block`` in the 8-field sync form, capped at ~500 KB of payload."""
        blocks_fetched = []
        total_size = 0
        h = int(block) + 1
        while total_size < 500000:
            rows = self.store.get_block(h)
            if not rows:
                break
            result = [(r[1], r[2], r[3], amounts.consensus_amount(r[4]), r[5], r[6], r[10], r[11]) for r in rows]
            blocks_fetched.append(result)
            total_size += sys.getsizeof(str(result))
            h += 1
        return blocks_fetched

    def latest_rows(self, limit):
        """The newest ``limit`` ledger rows (highest blocks first, each block's rows in order)."""
        out = []
        limit = int(limit)
        if limit <= 0:
            return out
        for _h, rows in self.store.blocks_desc():
            out.extend(rows)
            if len(out) >= limit:
                break
        return out[:limit]

    def address_rows(self, address, limit=None):
        """Rows where ``address`` is sender or recipient, newest first. ``limit`` None = the full history;
        a zero/negative limit returns no rows (it must never mean "unlimited")."""
        if limit is None:
            return self.store.address_rows(address, limit=None)
        limit = int(limit)
        return self.store.address_rows(address, limit=limit) if limit > 0 else []

    def balance_get(self, address):
        return self.store.balance(address)

    # ------------------------------------------------------------------ tokens / aliases (plugin store)
    def _ti(self):
        return getattr(self.node, "token_index", None) if self.node is not None else None

    def addfromalias(self, alias):
        ti = self._ti()
        return ti.addfromalias(alias) if ti is not None else "No alias"

    def aliasget(self, alias_address):
        ti = self._ti()
        return ti.aliasget(alias_address) if ti is not None else [[alias_address]]

    def aliasesget(self, aliases_request):
        ti = self._ti()
        return ti.aliasesget(aliases_request) if ti is not None else list(aliases_request)

    def tokens_user(self, tokens_address):
        ti = self._ti()
        return ti.tokens_user(tokens_address) if ti is not None else []

    def tokens_rollback(self, node, height):
        ti = getattr(node, "token_index", None)
        if ti is None:
            return
        try:
            ti.tokens_rollback(height)
            node.logger.app_log.warning(f"Rolled back the token index below {height}")
        except Exception as e:
            node.logger.app_log.warning(f"Failed to roll back the token index below {height}: {e}")

    def aliases_rollback(self, node, height):
        ti = getattr(node, "token_index", None)
        if ti is None:
            return
        try:
            ti.aliases_rollback(height)
            node.logger.app_log.warning(f"Rolled back the alias index below {height}")
        except Exception as e:
            node.logger.app_log.warning(f"Failed to roll back the alias index below {height}: {e}")

    # ------------------------------------------------------------------ write
    def commit_block(self, height, block_hash, rows, difficulty):
        """Commit one validated block (rows + difficulty + every index) in ONE ledger transaction."""
        self.store.commit_block(height, block_hash, rows, difficulty=difficulty,
                                fork_height=self._fork_height())
        self.clear_caches()

    def rollback_under(self, block_height):
        """Drop every block at or above ``block_height``; returns the removed rows (ascending). Every rollback of the
        chain comes through here, so this is where the ledger checkpoint is final."""
        floor = ledger_checkpoint.floor(self.node)
        if int(block_height) <= floor:
            raise ValueError(f"refusing to roll back block {block_height}: the checkpoint {floor} is final")
        removed = self.store.rollback(int(block_height) - 1, fork_height=self._fork_height())
        self.clear_caches()
        return removed

    def clear_caches(self):
        self._pubkey_cache.clear()

    def close(self):
        # the store is process-wide; handlers own nothing
        pass
