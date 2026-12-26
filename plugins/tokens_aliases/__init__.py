"""tokens_aliases — the token + alias side-index as a MODERN, optional plugin (doc/27).

Post-fork the node core carries NO token/alias logic: this plugin owns it end to end. It is a
``plugin_base.BismuthPlugin`` that:

  * owns an **isolated LMDB store** (``token_index.TokenIndex``, doc/26), namespaced per ledger;
  * reacts to the block lifecycle — ``on_block`` scans each committed block's txs for ``token:issue`` /
    ``token:transfer`` / ``alias=`` and updates the store; ``backfill`` brings the store up to the ledger tip
    at every start;
  * serves its OWN wire commands — ``tokensget`` / ``aliasget`` / ``aliasesget`` / ``addfromalias`` — so
    nothing token-specific remains in the node's command loop. The REST endpoints (``/api/tokens``,
    ``/api/token/<name>``) read the same store through the ``token_index`` service.

It is consensus-inert: it only ever projects already-validated blocks, never changing a block hash or
accepting/rejecting a tx. It is always enabled — the node has no other token/alias path. Rollback is driven
through the store the plugin registers as the ``token_index`` service (``node.token_index``), so every reorg
path the core already handles rolls the plugin's store back too.

The store is a separate LMDB env, so it can fall behind the ledger (new store, crash, an error while projecting) or
be ahead of it (crash between the ledger's rollback and the store's). There is one way a block gets in:
``_project``, in height order, on top of a store that holds every block below it. ``on_block`` checks that, and
where it does not hold ``_catch_up`` makes it so from the ledger. A long stretch of history is projected in the
background while the node runs.

The store's overspend rule is preserved EXACTLY (credit at block_height < h, debit at <= h — no same-block
re-spend); see ``token_index``.
"""
import threading
import time
from hashlib import blake2b

from plugin_base import BismuthPlugin
from token_index import storable

BATCH = 500                     # blocks projected per store transaction while catching up
INLINE = 2000                   # a gap up to this is closed before the node starts, a longer one in the background
LOG_EVERY = 60.0                # seconds between progress lines


def _blake2b_txid(row) -> str:
    return blake2b(str(row).encode(), digest_size=20).hexdigest()


# block_transactions rows (what on_block receives) are the digester's 12-field tuples:
_BH, _TS, _ADDR, _RECIP, _AMT, _SIG, _PUBKEY, _BHASH, _FEE, _REWARD, _OP, _OPENFIELD = range(12)


class TokensAliasesPlugin(BismuthPlugin):
    name = "tokens_aliases"
    version = "0.1.0"

    def __init__(self):
        self.ctx = None
        self.ti = None        # token_index.TokenIndex (None until setup / after teardown)
        self._lock = threading.Lock()       # guards _worker; its last look at the tip happens under it
        self._worker = None                 # the thread catching up, if any
        self._closing = False

    # --- lifecycle ------------------------------------------------------------
    def setup(self, ctx):
        self.ctx = ctx
        import token_index
        # Always on: the node has no other token/alias path. The store lives beside the ledger, namespaced
        # per ledger filename (no regnet->mainnet bleed).
        self.ti = token_index.open_for(ctx.ledger_path)
        ctx.logger.warning("Plugin tokens_aliases: LMDB store open {}".format(self.ti.stats()))

    def services(self) -> dict:
        """Expose the store as the ``token_index`` service so the node's read/rollback seams
        (``node.token_index``) drive THIS store — the reliable reorg path."""
        return {"token_index": self.ti} if self.ti is not None else {}

    def backfill(self):
        """Bring the store up to the ledger tip: at once if little is missing, else in the background."""
        if self.ti is None:
            return
        tip = self.ctx.ledger_store().tip()
        if tip is None:
            return
        if tip - self._anchor() <= INLINE:
            self._catch_up()
            self.ctx.logger.warning("Plugin tokens_aliases: up to date {}".format(self.ti.stats()))
        else:
            self._start_worker()

    def on_block(self, height, transactions):
        """Project one committed block (``transactions`` are its 12-field ledger rows)."""
        if self.ti is None:
            return
        with self._lock:
            if self._worker is not None:
                return                      # it gets to this block, which is in the ledger already
            self._undo_above(height - 1)
            if self._anchor() == height - 1:
                with self.ti.batch():
                    self._project(height, transactions)
                return
        self._start_worker()

    # --- keeping the store in step with the ledger ------------------------------
    def _anchor(self):
        """The height up to which every block is projected."""
        return min(self.ti.token_anchor(), self.ti.alias_anchor())

    def _undo_above(self, height):
        """Drop whatever the store holds above ``height``: blocks the ledger rolled back without the store."""
        if self.ti.indexed_height() > height:
            self.ctx.logger.warning("Plugin tokens_aliases: store is ahead, rolling it back to {}".format(height))
            with self.ti.batch():
                self.ti.tokens_rollback(height + 1)
                self.ti.aliases_rollback(height + 1)

    def _catch_up(self, on_progress=None):
        """Project the ledger's blocks from the anchor to its tip, one atomic batch after the other."""
        ledger = self.ctx.ledger_store()
        while not (self._closing or self.ctx.stopping()):
            # The batch is opened before the ledger is read: a chain rollback that this read did not see yet
            # rolls the store back after the batch, and undoes it.
            with self.ti.batch():
                tip = ledger.tip()
                start = min(self._anchor(), tip or 0)
                self._undo_above(start)
                if tip is None or start >= tip:
                    return
                for height, rows in ledger.blocks_in_range(start + 1, min(tip, start + BATCH)):
                    self._project(height, rows)
            if on_progress is not None:
                on_progress(min(tip, start + BATCH), tip)

    def _start_worker(self):
        with self._lock:
            if self._worker is None and not self._closing:
                self._worker = threading.Thread(target=self._work, name="tokens_aliases", daemon=True)
                self._worker.start()

    def _work(self):
        log, last = self.ctx.logger, [0.0]

        def progress(height, tip):
            if time.monotonic() - last[0] >= LOG_EVERY:
                last[0] = time.monotonic()
                log.warning("Plugin tokens_aliases: projecting the ledger, block {} of {}".format(height, tip))
        try:
            self._catch_up(progress)
            with self._lock:                # on_block waits: nothing is committed between this look and the exit
                self._catch_up()
                self._worker = None
            log.warning("Plugin tokens_aliases: up to date {}".format(self.ti.stats()))
        except Exception as e:              # the store is as the last complete batch left it; a next block resumes
            with self._lock:
                self._worker = None
            log.warning("Plugin tokens_aliases: catching up failed, will retry: {}: {}".format(type(e).__name__, e))

    def _project(self, height, transactions):
        """One whole block, inside the caller's batch: issuances first (so a same-block transfer sees its token),
        then transfers and aliases in block order. A malformed op is skipped; any other error must reach the
        caller, or the anchor would pass a block that is not in."""
        txs = [tx for tx in transactions if self._is_reward_zero(tx[_REWARD])]
        for tx in txs:
            if str(tx[_OP]) == "token:issue":
                self._issue(height, tx[_TS], tx[_RECIP], tx[_SIG], tx[_OPENFIELD])
        for tx in txs:
            op = str(tx[_OP])
            if op == "token:transfer":
                self._transfer(height, tx[_TS], tx[_ADDR], tx[_RECIP], tx[_SIG], tx[_OPENFIELD])
            elif op == "alias:register":
                self._alias_register(height, tx[_ADDR], tx[_OPENFIELD])
            elif op == "alias:transfer":
                self._alias_transfer(height, tx[_ADDR], tx[_OPENFIELD])
            elif op == "alias:free":
                self._alias_free(height, tx[_ADDR], tx[_OPENFIELD])
            elif str(tx[_OPENFIELD]).startswith("alias="):
                # legacy first-claimant convention — `elif` so a structured alias:* tx can't ALSO claim a
                # second name via its openfield (audit L-5: the separate `if` let one tx claim two aliases).
                self._alias(height, tx[_ADDR], tx[_OPENFIELD])
        self.ti.advance_anchors(height)

    def on_rollback(self, height):
        # the core rolls the store back through the token_index service (chain_ops), before this fires
        return

    def teardown(self):
        self._closing = True
        worker = self._worker
        if worker is not None:
            worker.join()
        if self.ti is not None:
            self.ti.close()
            self.ti = None

    # --- per-tx processing (shared by on_block + backfill) --------------------
    @staticmethod
    def _is_reward_zero(reward) -> bool:
        """Typed rows carry the reward as int/float (0, 0.0, 2.5) or text ('0', '0E-8', '2.5')."""
        from plugin_base import reward_is_zero
        return reward_is_zero(reward)

    def _issue(self, height, ts, recipient, signature, openfield):
        # openfield = "token:supply"
        parts = str(openfield).split(":")
        if len(parts) > 1:
            self.ti.register_issue(height, ts, parts[0].lower().strip(), recipient, str(signature)[:56], parts[1])

    def _transfer(self, height, ts, sender, recipient, signature, openfield):
        # openfield = "token:amount"
        parts = str(openfield).split(":")
        token = parts[0]
        txid = str(signature)[:56]
        if txid == "0":
            txid = _blake2b_txid((height, ts, sender, recipient, signature, openfield))
        try:
            amount = int(parts[1])
        except (IndexError, ValueError):
            amount = 0
        if (amount > 0 and storable(token, sender) and storable(token, recipient)
                and self.ti.token_credit(token, sender, height) - self.ti.token_debit(token, sender, height) >= amount):
            self.ti.apply_transfer(height, ts, token, sender, recipient, txid, amount)
        else:
            self.ti.mark_noop(height, txid)

    def _alias(self, height, address, openfield):
        from essentials import replace_regex
        self.ti.register_alias(height, address, replace_regex(str(openfield), "alias="))

    # alias evolution ops (doc/27): explicit register / transfer / free, with mutable ownership.
    def _alias_register(self, height, address, openfield):
        # openfield = the alias to claim for the sender (first claimant wins, like alias=)
        self.ti.register_alias(height, address, str(openfield).strip())

    def _alias_transfer(self, height, sender, openfield):
        # openfield = "recipient:alias" — move ownership to recipient iff sender is the current owner.
        # Guard the foot-guns (audit L-6): a self-transfer is a no-op that only churns the registration
        # height, and a malformed/empty recipient would permanently move the alias to an uncontrollable
        # address (an effective burn) — reject both rather than record them.
        recipient, _sep, alias = (p.strip() for p in str(openfield).partition(":"))
        if recipient and alias and recipient != sender:
            self.ti.transfer_alias(height, sender, recipient, alias)

    def _alias_free(self, height, sender, openfield):
        # openfield = the alias to release (iff sender is the current owner) so anyone can claim it again
        self.ti.free_alias(height, sender, str(openfield).strip())

    # --- query surface: wire commands -----------------------------------------
    def peer_commands(self) -> dict:
        if self.ti is None:
            return {}
        return {
            "tokensget": self._cmd_tokensget,
            "aliasget": self._cmd_aliasget,
            "aliasesget": self._cmd_aliasesget,
            "addfromalias": self._cmd_addfromalias,
        }

    def _cmd_tokensget(self, data, socket):
        from connections import send, receive
        address = receive(socket)
        out = [(token, str(self.ti.token_balance(token, address)))
               for (token,) in self.ti.tokens_user(address)]
        send(socket, out)

    def _cmd_aliasget(self, data, socket):
        from connections import send, receive
        address = receive(socket)
        send(socket, self.ti.aliasget(address))

    def _cmd_aliasesget(self, data, socket):
        from connections import send, receive
        addresses = receive(socket)
        send(socket, self.ti.aliasesget(addresses))

    def _cmd_addfromalias(self, data, socket):
        from connections import send, receive
        alias = receive(socket)
        send(socket, self.ti.addfromalias(alias))


# The modern manager discovers this single instance and drives its lifecycle.
PLUGIN = TokensAliasesPlugin()
