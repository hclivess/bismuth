"""Block ingestion and validation -- the consensus core of the node.

``digest_block`` is the single entry point through which every candidate block
(whether mined locally or received from a peer) is admitted to the ledger. The
``BlockProcessor`` class enforces the consensus rules: it checks signatures and
rejects duplicates, validates the proof of work against the required
difficulty, sorts and validates the block's transactions, computes balances and
fees, applies the mining reward, commits the block atomically to the LMDB ledger
(one transaction: rows, difficulty and every index), and only AFTER the commit removes the included
transactions from the mempool and runs the post-block plugin hooks (e.g. the tokens/aliases indexer), so
neither can observe a block that is later rejected. Errors trigger rollback and cleanup. This module decides what is and isn't a valid block, so any change
here is consensus-affecting.
"""

import os
import sys
import time
import traceback
from decimal import Decimal
from typing import List, Any

import amounts
import bismuth_serialize
import block_limits
import essentials
import fee_dynamics
import fork as fork_mod
import kvstore
import mainnet_history
import mempool as mp
import mining_heavy3
import tx_replay
import validation_exceptions
from difficulty import difficulty
from essentials import checkpoint_set, immature_coinbase
from fork import Fork, is_post_fork
from polysign.signerfactory import SignerFactory

# Block/tx data model (value objects + consensus quantizers) lives in digest_tx; this module keeps
# the BlockProcessor engine and the digest_block orchestration.
from digest_tx import quantize_two, quantize_eight, Transaction, MinerTransaction, Block, wire_fields_strict_utf8

fork = Fork()


class BlockProcessor:
    """Handles the processing and validation of blocks."""

    def __init__(self, node, db_handler, peer_ip):
        self.node = node
        self.db_handler = db_handler
        self.peer_ip = peer_ip
        self.block_transactions = []

    def check_fork_reward(self, block_instance: Block) -> None:
        """Check and handle fork reward validation."""
        if self.node.is_testnet:
            if self.node.last_block > fork.POW_FORK_TESTNET:
                if not fork.check_postfork_reward_testnet(self.db_handler):
                    self._rollback_under(fork.POW_FORK_TESTNET - 1)
                    raise tx_replay.NotPeerFault("Rolling back chain due to old fork data")
        else:
            if self.node.last_block > fork.POW_FORK:
                if not fork.check_postfork_reward(self.db_handler):
                    print("Rolling back")
                    self._rollback_under(fork.POW_FORK - 1)
                    raise tx_replay.NotPeerFault("Rolling back chain due to old fork data")

    def _rollback_under(self, height) -> None:
        """Roll the chain back through chain_ops.rollback, so the plugin stores (tokens/aliases) and the
        plugin rollback dispatch follow the ledger instead of being left ahead of it."""
        import chain_ops   # lazy: chain_ops imports mempool / essentials at load time
        chain_ops.rollback(self.node, self.db_handler, height)

    def check_duplicate_signatures(self, block: list, block_instance: Block) -> None:
        """Reject a block that replays a transaction already in the CONFIRMED chain (or twice in itself)."""
        # Replay protection reads the CONFIRMED chain only — heights [0, block_height_new - 1].
        confirmed_tip = block_instance.block_height_new - 1
        signature_list = []
        txid_list = []
        store = self.db_handler.store
        node = self.node
        # Post-fork every tx also has a content txid (doc/29): dedup keys on it too (audit M-3/M-4 — two
        # entries can share a txid while carrying different signatures). Pre-fork txs are signature-deduped.
        post_fork = is_post_fork(getattr(node, "fork_height", None), block_instance.block_height_new)
        # Post-fork, dedup runs over the CANONICAL converted tuples (the exact strings that are signed, stored
        # and txid-indexed by commit_block -> block_store.txid_of), never the raw wire fields: a raw float
        # timestamp such as 1700000000.865 rounds differently through str() than through the consensus
        # quantize_two(Decimal(float)), which made the dedup txid disagree with the indexed one (A3).
        # Pre-fork keeps the raw wire fields, byte-for-byte as before.
        entries = block_instance.transaction_list_converted if post_fork else block

        n_tx = block_instance.tx_count
        for idx, entry in enumerate(entries):
            entry_signature = entry[4]
            txid = None
            if post_fork:
                txid = bismuth_serialize.tx_id_at(
                    block_instance.block_height_new, node.fork_height,
                    str(entry[0]), str(entry[1]), str(entry[2]), str(entry[3]), str(entry[6]), str(entry[7]))
                txid_list.append(txid)

            # doc/41: the post-fork coinbase (last tx) carries the PoW nonce in its signature slot and the
            # fork-signal commitment in its public_key slot. It is authorized by PoW + the reward formula,
            # never signature-verified or replay-checked. Keep its slot in signature_list so the in-block
            # tx-count check stays correct; a NON-coinbase empty signature is still rejected below.
            if post_fork and idx == n_tx - 1:
                signature_list.append(entry_signature)
                continue

            if not entry_signature:
                raise ValueError(f"Empty signature from {self.peer_ip}")

            signature_list.append(entry_signature)

            sig_seen = store.signature_exists(entry_signature, confirmed_tip)

            if post_fork:
                _th = store.txid_height(txid)
                if _th is not None and _th <= confirmed_tip:
                    raise tx_replay.StaleBlock(f"Transaction {txid[:12]} already in ledger (txid)")

            # Check if signature exists in the confirmed chain. doc/30: a curated DUPLICATE waiver lets a
            # known historical replay (manual rescue re-broadcast) through during sync.
            _dup_h = block_instance.block_height_new
            if sig_seen:
                if not validation_exceptions.is_exempt(node, _dup_h, validation_exceptions.DUPLICATE,
                                                       entry_signature):
                    raise tx_replay.StaleBlock(f"Transaction {entry_signature[:10]} already in ledger")
                validation_exceptions.note(node, _dup_h, validation_exceptions.DUPLICATE,
                                           f"replay {entry_signature[:12]}")

        # Check for duplicates within the block
        if block_instance.tx_count != len(set(signature_list)):
            if not validation_exceptions.is_exempt(node, block_instance.block_height_new,
                                                   validation_exceptions.DUPLICATE):
                raise ValueError("There are duplicate transactions in this block, rejected")
            validation_exceptions.note(node, block_instance.block_height_new,
                                       validation_exceptions.DUPLICATE, "in-block duplicate signatures")

        # The same in-block dedup keyed on the content txid post-fork (malleated signatures, one txid).
        if post_fork and len(set(txid_list)) != len(txid_list):
            raise ValueError("There are duplicate transactions in this block (txid), rejected")

        # Pre-fork the signature is the only identity, and a signature has several valid spellings: match the
        # CONTENT too, or anyone could replay a confirmed payment by re-encoding its signature.
        # The first hours after the fork still need it against the pre-fork rows, which have no txid entry.
        replay_tip = tx_replay.replay_horizon(node, store, block_instance.block_height_new,
                                              block_instance.transaction_list_converted[-1][0])
        if replay_tip is not None:
            tx_replay.check_block(store, [
                tx for tx in block_instance.transaction_list_converted[:-1]
                if not validation_exceptions.is_exempt(node, block_instance.block_height_new,
                                                       validation_exceptions.DUPLICATE, tx[4])], replay_tip)

    def convert_transactions(self, block: list, block_instance: Block) -> tuple:
        """Parse the wire block into canonical transactions, without validating them.
        Returns (MinerTransaction, [Transaction, ...]) and fills block_instance.transaction_list_converted."""
        miner_tx, txs = None, []
        for tx_index, raw_transaction in enumerate(block):
            tx = Transaction()
            potential_miner_tx = tx.from_raw_transaction(raw_transaction, tx_index, block_instance.tx_count,
                                                          block_instance.block_height_new,
                                                          getattr(self.node, "fork_height", None))

            if potential_miner_tx:
                miner_tx = potential_miner_tx

            # A4(d): every converted field must strictly encode as UTF-8. These are the exact strings
            # commit_block stores (msgpack / the LMDB index keys encode them strictly), so a block carrying
            # e.g. a lone surrogate ("\ud800") passes the signature (repr-escaped pre-image) and the block
            # hash, then crashes the commit. Such a block can never have been committed at ANY height, so
            # rejecting it here, before the hash/PoW/hooks, changes no accept/reject outcome of history.
            if not wire_fields_strict_utf8(tx.to_tuple()):
                raise ValueError(f"transaction {tx_index} carries a field that is not valid UTF-8")
            txs.append(tx)
            block_instance.transaction_list_converted.append(tx.to_tuple())
        return miner_tx, txs

    def validate_transactions(self, txs: list, block_instance: Block, coinbase: bool) -> None:
        """Validate converted transactions; ``coinbase``: the last of ``txs`` is the block's coinbase."""
        # Validate at the height it's being validated into, for the hf2 signature gate.
        # doc/30 from-genesis sync: below assume_valid_height skip the expensive sig re-verify; and a
        # curated SIGNATURE waiver (manual coin-rescue / fork-edge tx) lets a known-irregular tx through.
        height = block_instance.block_height_new
        _verify_sig = not validation_exceptions.assume_valid_skip_signature(self.node, height)
        for tx_index, tx in enumerate(txs):
            # hf2 §2.C: the coinbase (last tx) is sig-less post-fork — flag it so verify_tx_signature
            # authorizes it by PoW + reward formula instead of a signature.
            _is_coinbase = coinbase and tx_index == len(txs) - 1
            try:
                tx.validate(self.node, self.node.last_block_timestamp, height, verify_signature=_verify_sig,
                            is_coinbase=_is_coinbase)
            except ValueError:
                if not validation_exceptions.is_exempt(self.node, height, validation_exceptions.SIGNATURE,
                                                       tx.received_signature_enc):
                    raise
                validation_exceptions.note(
                    self.node, height, validation_exceptions.SIGNATURE,
                    "tx %s %s->%s" % (str(tx.received_signature_enc)[:12],
                                      tx.received_address, tx.received_recipient))

            # Log validation success
            self.node.logger.app_log.info(
                f"Valid signature from {tx.received_address} to {tx.received_recipient} "
                f"amount {tx.received_amount}"
            )

    def calculate_mining_reward(self, block_instance: Block) -> Decimal:
        """Calculate the mining reward for the current block."""
        if self.node.is_testnet and self.node.last_block >= fork.POW_FORK_TESTNET:
            reward = 15 - (block_instance.block_height_new - fork.POW_FORK_TESTNET) / 1100000 - 9.5
        elif self.node.is_mainnet and self.node.last_block >= fork.POW_FORK:
            reward = 15 - (block_instance.block_height_new - fork.POW_FORK) / 1100000 - 9.5
        elif self.node.is_mainnet and block_instance.block_height_new <= mainnet_history.REWARD_RULES_END:
            reward = mainnet_history.base_reward(block_instance.block_height_new)
        else:
            reward = 15 - (quantize_eight(block_instance.block_height_new) / quantize_eight(1000000 / 2)) - Decimal(
                "2.4")

        return max(reward, 0.5)

    def tx_fee(self, height: int, index: int, amount, openfield: str, operation: str) -> Decimal:
        """The fee of the ``index``-th transaction of block ``height``."""
        if self.node.is_mainnet and height < mainnet_history.FEE_RULES_END:
            return mainnet_history.fee(height, index, amount, openfield, operation)
        return essentials.fee_calculate(openfield, operation, block=height,
                                        base_fee=getattr(self.node, "base_fee", None),
                                        fork_height=getattr(self.node, "fork_height", None))

    def process_transaction_balances(self, block: list, block_instance: Block, miner_tx: MinerTransaction) -> List[
        Decimal]:
        """Process transactions and validate balances."""
        fees_block = []
        balances, immature = {}, {}  # Cache for multiple tx from same address
        _post_fork = is_post_fork(getattr(self.node, "fork_height", None), block_instance.block_height_new)

        # Calculate oldest possible transaction time
        if block_instance.block_height_new >= fork.POW_FORK:
            oldest_possible_tx = miner_tx.q_block_timestamp - 60 * 60 * 2
        else:
            oldest_possible_tx = miner_tx.q_block_timestamp - 60 * 60 * 24

        # The per-address block totals depend only on (block, address): compute each once, not once per tx
        # (O(n^2) per block).
        totals = self._block_address_totals(
            block_instance.transaction_list_converted if _post_fork else block,
            block_instance.block_height_new, _post_fork)

        for tx_index, transaction in enumerate(block):
            # Validate transaction age
            if float(transaction[0]) < oldest_possible_tx:
                raise ValueError(
                    f"txid {transaction[4][:56]} from {transaction[1]} is older ({transaction[0]}) "
                    f"than oldest possible date ({oldest_possible_tx})"
                )

            # Parse transaction fields
            # HARDFORK: db_timestamp/db_amount are rebuilt into the frozen legacy '%.2f'/'%.8f'
            # string forms so the stored row matches what consensus signed/hashed. In integer-storage
            # mode the amount string is then re-parsed to units below (decimal -> string -> int, a
            # double conversion). The hard fork that signs native integers deletes this.
            db_timestamp = '%.2f' % quantize_two(transaction[0])
            db_address = str(transaction[1])[:56]
            db_recipient = str(transaction[2])[:56]
            db_amount = '%.8f' % quantize_eight(transaction[3])
            db_signature = str(transaction[4])[:essentials.MAX_TX_SIGNATURE_LEN]
            db_public_key_b64encoded = str(transaction[5])[:essentials.MAX_TX_PUBKEY_LEN]
            # hf2: operation/openfield are uncapped post-fork (doc/41, generalized). Pre-fork they stay within
            # the legacy 30 / 100000 bounds. Post-fork, over-length address/recipient/signature/public_key are
            # REJECTED in Transaction.from_raw_transaction, so these slices are no-ops there and the stored row
            # equals the converted tuple the block hash and txid are built from.
            db_operation = str(transaction[6]) if _post_fork else str(transaction[6])[:30]
            db_openfield = str(transaction[7]) if _post_fork else str(transaction[7])[:100000]

            # Calculate block debits and fees for address
            block_debit_address, block_fees_address = totals[db_address]

            # Process mining transaction
            if tx_index == block_instance.tx_count - 1:
                db_amount = 0  # Prevent spending from another address
                block_instance.mining_reward = self.calculate_mining_reward(block_instance)
                credited = sum(fees_block)
                if self.node.is_mainnet and block_instance.block_height_new < mainnet_history.FEES_CREDITED_FROM:
                    credited = 0
                reward = '{:.8f}'.format(Decimal(block_instance.mining_reward) + credited)
                fee = 0
                # hf2 §2.C anti-inflation invariant (documented guard, not the anchor): with the coinbase
                # signature dropped, the reward FORMULA is the sole amount authority. The credited reward is
                # RECOMPUTED above (never read from the tx) and the wire amount is forced to 0 — assert it as
                # defense-in-depth so a future refactor cannot let a wire value inflate supply.
                if float(transaction[3]) != 0:
                    raise ValueError("coinbase wire amount must be 0 (got %s)" % str(transaction[3]))
            else:
                # Regular transaction
                reward = 0
                fee = self.tx_fee(block_instance.block_height_new, tx_index, db_amount, db_openfield, db_operation)
                fees_block.append(quantize_eight(fee))

                # Validate balance
                self._validate_balance(
                    db_address, db_amount, block_debit_address,
                    block_fees_address, balances, immature
                )

            # Append to block transactions
            # storage form: amount/fee/reward as integer atomic units when enabled (the block hash
            # uses the separate decimal-string to_tuple, so it is unaffected). doc/05.
            self.block_transactions.append((
                str(block_instance.block_height_new), str(db_timestamp), str(db_address),
                str(db_recipient),
                str(amounts.to_units(db_amount) if amounts.LEDGER_INTEGER else db_amount),
                str(db_signature), str(db_public_key_b64encoded), str(block_instance.block_hash),
                str(amounts.to_units(fee) if amounts.LEDGER_INTEGER else fee),
                str(amounts.to_units(reward) if amounts.LEDGER_INTEGER else reward),
                str(db_operation), str(db_openfield)
            ))

        return fees_block

    def _block_address_totals(self, block: list, height: int, post_fork: bool = False) -> dict:
        """{sender: (total debit, total fees)} over the whole block.

        The key is the STORED form of the sender address: the one that was signature-verified and that the
        balance is read for. Pre-fork ``block`` is the raw wire list, whose address may be longer than the
        stored 56 chars; summing the raw spelling would let a padded sender escape its own debit and spend
        coins it does not have. Post-fork ``block`` is the converted list (over-length is rejected outright)."""
        totals = {}
        last = len(block) - 1
        for i, x in enumerate(block):
            address = str(x[1])[:56]
            debit, fees = totals.get(address, (Decimal(0), Decimal(0)))
            debit = quantize_eight(debit + Decimal(x[3]))
            # Exclude mining tx from fees (post-fork by position; pre-fork the legacy value comparison)
            if (i != last) if post_fork else (x != block[-1]):
                fee = self.tx_fee(height, i, x[3], x[7], x[6])
                fees = quantize_eight(fees + Decimal(fee))
            totals[address] = (debit, fees)
        return totals

    def _validate_balance(self, address: str, amount: str, debit: Decimal, fees: Decimal, balances: dict,
                          immature: dict) -> None:
        """Validate that an address has sufficient balance. The starting balance is the ledger's maintained
        per-address total (exact integer units) at the last committed block, read (with its immature part)
        once per address per block; ``debit``/``fees`` carry this block's cumulative spend for the address."""
        node = self.node
        if address not in balances:
            balances[address] = self.db_handler.store.balance(address)
            immature[address] = (immature_coinbase(address, (getattr(node, "last_block", 0) or 0) + 1,
                                                   self.db_handler.store,
                                                   essentials.coinbase_maturity(getattr(node, "is_regnet", False)),
                                                   node.logger.app_log)
                                 if is_post_fork(getattr(node, "fork_height", None),
                                                 (getattr(node, "last_block", 0) or 0) + 1) else Decimal(0))
        balance_pre = balances[address]

        # doc/30: the block being validated is node.last_block + 1 (last_block is only advanced after this
        # whole block's balances are processed). A curated OVERSPEND waiver lets a historical manual coin
        # rescue / fork-edge balance edit replay from genesis instead of halting the sync here.
        _ovr_h = (getattr(node, "last_block", 0) or 0) + 1
        _ovr_trusted = validation_exceptions.in_trusted_prefix(node, _ovr_h)
        # doc/42: post-fork a coinbase reward is unspendable until COINBASE_MATURITY blocks deep — carve the
        # immature reward slice out of the spendable balance (account-model maturity). Pre-fork: no carve-out
        # (immature = 0), so this is byte-identical below the fork.
        _immature = immature[address]
        _spendable = quantize_eight(balance_pre - _immature)
        # Spendable balance remaining after this address's cumulative block debit. BOTH the overspend check
        # (below) and the fee-affordability check must measure against _spendable, so immature coinbase reward
        # can be spent as neither a transfer NOR a fee before maturity (doc/42). This mirrors mempool
        # admission (mempool.py), which subtracts the immature slice from both balances. Pre-fork _immature
        # is 0, so `balance` == balance_pre - debit exactly as before — byte-identical below the fork.
        balance = quantize_eight(_spendable - debit)
        # Compare against the CUMULATIVE per-address block debit, not the single-tx `amount`. `debit`
        # (block_debit_address) is the address's total spend across the whole block and is identical for each
        # of its txs; `amount` is just this one tx. Using `amount` let a holder of S mature + I immature
        # coinbase split a spend into N txs each <= S — every tx individually passes a per-tx `amount` check
        # while the cumulative no-overspend check (line below) only caps total at mature+immature — draining
        # immature coinbase before maturity. Mirroring the cumulative `debit` here closes that split bypass
        # (consensus audit, doc/47).
        if _spendable < quantize_eight(debit) and not _ovr_trusted:
            if not validation_exceptions.is_exempt(node, _ovr_h, validation_exceptions.OVERSPEND):
                raise ValueError(f"{address} sending more than spendable: {debit}/{_spendable} "
                                 f"(balance {balance_pre}, immature coinbase {_immature})")
            validation_exceptions.note(node, _ovr_h, validation_exceptions.OVERSPEND,
                                       f"{address} {amount}/{_spendable} immature {_immature}")

        if quantize_eight(balance) - quantize_eight(fees) < 0 and not _ovr_trusted:
            if not validation_exceptions.is_exempt(node, _ovr_h, validation_exceptions.OVERSPEND):
                raise ValueError(f"{address} Cannot afford to pay fees (balance: {balance}, block fees: {fees})")
            validation_exceptions.note(node, _ovr_h, validation_exceptions.OVERSPEND,
                                       f"{address} fee shortfall (balance {balance}, fees {fees})")

    def check_sender_types(self, block_instance: Block) -> None:
        """post-fork-only SENDER types (native multisig doc/23 §2; ML-DSA / secp256r1 doc/20) are base-layer
        address types a pre-fork node does not understand. The per-tx signature itself is verified in
        Transaction.validate (SignerFactory route); this is the hf2 TIMING gate — before activation an
        upgraded node MUST NOT accept a spend FROM one of these that a pre-fork node rejects (chain-split
        safety). Receiving INTO such an address is always fine. _t[2] is the sender (12-field stored row).
        Runs before commit and before any hook. The mempool applies the same gate at admission."""
        if is_post_fork(getattr(self.node, "fork_height", None), block_instance.block_height_new):
            return
        for _t in self.block_transactions:
            if SignerFactory.address_is_post_fork_sender_type(str(_t[2])):
                raise ValueError(
                    f"post-fork-only sender type {str(_t[2])[:12]} at block {block_instance.block_height_new} "
                    f"requires hf2 activation (fork_height {getattr(self.node, 'fork_height', None)})")

    def remove_from_mempool(self) -> None:
        """Drop this (committed) block's transactions from the mempool, then re-check the pooled txs it may have
        invalidated: those of every address the block spent from (a conflicting spend mined elsewhere leaves
        a pooled tx that now overspends — every block template carrying it would be rejected), or the whole
        pool when the next block's post-fork base fee rose above this block's. Called only AFTER commit_block,
        with node.last_block already advanced (so the mempool sees the new tip)."""
        pool = mp.MEMPOOL
        if pool is None:
            return
        for row in self.block_transactions:
            try:
                pool.delete_transaction(row[5])
            except Exception:
                pass  # not in the local mempool
        try:
            senders = {str(row[2]) for row in self.block_transactions[:-1]}   # the coinbase only credits
            node = self.node
            fee_rose = False
            if is_post_fork(getattr(node, "fork_height", None), (node.last_block or 0) + 1):
                prev_fee = getattr(node, "base_fee", None)
                fee_rose = prev_fee is None or fee_dynamics.next_base_fee(
                    self.db_handler.store, node.last_block) > Decimal(prev_fee)
            if fee_rose:
                pool.revalidate(ledger=self.db_handler)
            elif senders:
                pool.revalidate(ledger=self.db_handler, senders=senders)
        except Exception as e:
            self.node.logger.app_log.warning(f"Mempool: post-block revalidation failed: {type(e).__name__}: {e}")

    def verify_proof_of_work(self, block_instance: Block, miner_tx: MinerTransaction,
                             tx: Transaction, diff: tuple) -> Any:
        """Verify the proof of work for the block."""
        # blake2b Heavy3 from hf2 (doc/18-D, bundled)
        new_pow = is_post_fork(getattr(self.node, "fork_height", None), block_instance.block_height_new)
        # doc/41: post-fork the PoW nonce lives in the coinbase signature slot (nonce_v2); pre-fork it
        # rides in the openfield (nonce). Same gate as new_pow, so they switch together.
        nonce = miner_tx.nonce_v2 if new_pow else miner_tx.nonce
        # hf2: post-fork the work is computed over mining_hash_v2, which commits to the whole block, not only
        # to its parent. Without that one nonce would validate any transaction list and timestamp.
        work_hash = (bismuth_serialize.mining_hash_v2(block_instance.transaction_list_converted,
                                                      self.node.last_block_hash)
                     if new_pow else self.node.last_block_hash)
        if self.node.is_mainnet or self.node.is_testnet:
            required = diff[0]
        else:
            import regnet
            required = regnet.REGNET_DIFF
        return mining_heavy3.check_block(
            block_instance.block_height_new,
            miner_tx.miner_address,
            nonce,
            work_hash,
            required,
            tx.received_timestamp,
            tx.q_received_timestamp,
            self.node.last_block_timestamp,
            peer_ip=self.peer_ip,
            app_log=self.node.logger.app_log,
            new_pow=new_pow,
            pattern=self.node.last_block_hash
        )


def not_peer_fault(error, served=True) -> bool:
    """Did processing a block fail through no fault of its sender? ``served``: the peer sent it in answer to our
    tip, so a stale one is no excuse; False = a submitted block, which may simply have come late."""
    return (isinstance(error, (tx_replay.NotPeerFault, kvstore.StoreFullError))
            or (not served and isinstance(error, tx_replay.StaleBlock)))


def digest_block(node, data, sdef, peer_ip, db_handler, base_hash=None):
    """
    Main function to digest and validate incoming blocks.

    Args:
        node: Node instance containing blockchain state
        data: Block data to process
        sdef: Socket definition
        peer_ip: IP address of the peer sending the block
        db_handler: Database handler instance
        base_hash: For blocks served by a peer: the tip we told it, which they build on. If the tip moved since,
            they are dropped without judging them. None = a submitted block (miner, pool, API).

    Returns:
        Last block hash on success, None if nothing was processed

    Raises:
        ValueError: On validation failure
    """
    # Check if peer is banned
    if node.peers.is_banned(peer_ip):
        raise ValueError("Cannot accept blocks from a banned peer")

    # Acquire database lock
    if node.db_lock.acquire(blocking=False):
        node.logger.app_log.warning("Database lock acquired")
        if base_hash is not None and node.last_block_hash != base_hash:
            node.db_lock.release()
            node.logger.app_log.warning(f"Chain: Our tip moved while {peer_ip} was sending blocks, dropping them")
            node.plugin_manager.execute_action_hook('digestblock', {'failed': "skipped", 'ip': peer_ip})
            return None

        # Wait for mempool to unlock
        while mp.MEMPOOL.lock.locked():
            time.sleep(0.1)
            node.logger.app_log.info(f"Chain: Waiting for mempool to unlock {peer_ip}")

        node.logger.app_log.warning(f"Chain: Digesting started from {peer_ip}")
        started = time.time()

        # Log block size
        block_size = Decimal(sys.getsizeof(str(data))) / Decimal(1000000)
        node.logger.app_log.warning(f"Chain: Block size: {block_size} MB")

        try:
            # Process all blocks in the data
            processor = BlockProcessor(node, db_handler, peer_ip)
            last_block_hash = process_block_data(node, data, processor, db_handler, peer_ip)

            # "validate the height is real" (Bitcoin-style): the peer backed its claim with PoW-valid
            # block(s) — reward its reputation.
            node.peers.reward(peer_ip)
            checkpoint_set(node)
            return last_block_hash

        except Exception as e:
            # The reputation penalty is for blocks a peer SERVED, and only when WE are synced: while catching up,
            # penalizing every failure banned every peer and isolated a freshly-restarted node. Submitted
            # blocks get the flat strike in handle_processing_error, unless they were merely late.
            benign = not_peer_fault(e, served=base_hash is not None)
            try:
                consensus = getattr(node.peers, "consensus", None)
                synced = consensus is not None and int(node.hdd_block) >= int(consensus) - 5
            except Exception:
                synced = False
            if synced and base_hash is not None and not benign:
                import peers_reputation
                node.peers.penalize(peer_ip, peers_reputation.PENALTY_INVALID_BLOCK, "invalid block")
            handle_processing_error(node, db_handler, sdef, peer_ip, e, benign)

        finally:
            cleanup_after_processing(node, db_handler, peer_ip, started)

    else:
        node.logger.app_log.warning(f"Chain: Skipping processing from {peer_ip}, someone delivered data faster")
        node.plugin_manager.execute_action_hook('digestblock', {'failed': "skipped", 'ip': peer_ip})


_UNSET = object()


def update_fork_height(node, db_handler) -> None:
    """Derive / maintain the hf2 activation height (ONE fork: every hf2 rule gates on node.fork_height).

    Runs at the top of every block, BEFORE it is validated, against CONFIRMED history only (node.last_block):
    the rules a block is judged under derive from the chain below it, so a node restarting past activation
    with a lost sidecar re-derives the height before judging (or mining against) anything.

    * Not locked: the node's first digest runs the forward scan, RESUMING from the checkpoint persisted in
      the lock-in sidecar (A7 — a hash-verified (height, run) pair a margin below the tip), so a restart no
      longer rescans the whole chain; afterwards each block is the O(window) trailing check, and the
      checkpoint is refreshed every SCAN_CHECKPOINT_EVERY blocks. The result is identical to a from-genesis
      scan (the checkpoint's block hash chains its entire prefix; a stale one falls back to the full scan).
    * Locked from the chain: the lock-in height (the block that closed the window) is persisted with it. If
      a rollback removed that block (tip < lock-in, A8) the lock is no longer supported by the chain, so it
      is dropped and re-derived from the current chain — the same pure function a fresh node computes. A
      height that came from an operator pin (no recorded lock-in) is authoritative and never dropped.
    """
    tip = node.last_block
    ledger_path = getattr(node, "ledger_path", None)
    fh = getattr(node, "fork_height", None)
    if fh is not None:
        lock_in = getattr(node, "_fork_lockin", _UNSET)
        if lock_in is _UNSET:
            lock_in = fork_mod.load_lockin_height(ledger_path, "hf2") if ledger_path else None
            node._fork_lockin = lock_in
        if lock_in is None or tip is None or int(tip) >= int(lock_in):
            return
        node.logger.app_log.warning(
            f"Status: chain rolled back to {tip}, below the hf2 lock-in block {lock_in} — the lock "
            f"(activation {fh}) is no longer supported by the chain; re-deriving it")
        if ledger_path:
            fork_mod.clear_locked_height(ledger_path, "hf2")
        node.fork_height = None
        node._fork_lockin = None
        node._fork_caught_up = False

    rd = fork_mod.db_fork_signal_reader(db_handler)
    w = getattr(node, "fork_window", fork_mod.FORK2_WINDOW)
    b = getattr(node, "fork_boundary", fork_mod.FORK2_BOUNDARY)
    u = getattr(node, "fork_bury", fork_mod.FORK2_BURY)
    lock_in = None
    state = getattr(node, "_fork_scan_state", _UNSET)
    if state is _UNSET:
        state = fork_mod.load_scan_state(ledger_path, "hf2") if ledger_path else None
    full = not getattr(node, "_fork_caught_up", False)
    if not full and fork_mod.lockin_at_tip(rd, tip, w, b, u) is not None:
        lock_in = int(tip)
    elif full or (tip is not None and int(tip) - (int(state["h"]) if state else 0)
                  >= fork_mod.SCAN_CHECKPOINT_MARGIN + fork_mod.SCAN_CHECKPOINT_EVERY):
        lock_in, new_state = fork_mod.resume_lockin_scan(rd, fork_mod.db_block_hash_reader(db_handler),
                                                         tip, state, w)
        if new_state != state and ledger_path:
            fork_mod.save_scan_state(ledger_path, "hf2", new_state)
        state = new_state
    node._fork_scan_state = state
    node._fork_caught_up = True
    if lock_in is not None:
        fh = fork_mod.next_fork_boundary(lock_in + u, b)
        node.fork_height = fh
        node._fork_lockin = lock_in
        if ledger_path:
            fork_mod.save_locked_height(ledger_path, "hf2", fh, lock_in=lock_in)
        node.logger.app_log.warning(f"Status: hf2 activation height locked at {fh} (lock-in block {lock_in})")


def sync_mempool_fork_view(node, db_handler) -> None:
    """Mirror the digester's hf2 view into the mempool and, when the rules for the NEXT block flip (the
    chain reaches fork_height - 1, or a lock is dropped by a deep rollback), re-admit the whole pool under
    the new rules (A4c). Txs admitted under pre-fork rules (e.g. secp256k1 signed over the legacy buffer)
    would otherwise sit in the pool and wedge every post-fork block template. Cheap: one comparison per
    block; the revalidation itself runs at most at the fork crossing."""
    pool = mp.MEMPOOL
    if pool is None:
        return
    try:
        pool.fork_height = getattr(node, "fork_height", None)
        pool.pk_registry = getattr(node, "pk_registry", None)   # doc/40 pubkey-by-reference
        view = is_post_fork(pool.fork_height, (node.last_block or 0) + 1)
        prev = getattr(node, "_mempool_post_fork_view", False)
        node._mempool_post_fork_view = view
        if view != prev:
            node.logger.app_log.warning(f"Mempool: hf2 rules flipped (post_fork={view}) — revalidating the pool")
            pool.revalidate(ledger=db_handler)
    except Exception as e:
        node.logger.app_log.warning(f"Mempool: fork-view sync failed: {type(e).__name__}: {e}")


def required_work_met(node, processor, block_instance, miner_tx, last_tx, diff, trusted) -> Any:
    """Verify the block's proof of work; returns the difficulty to record for it.
    doc/30: in the trusted prefix the memory-hard PoW re-verify is skipped entirely (the checkpoint anchors
    integrity). Outside it, a curated POW waiver still lets a specific historical manually-inserted block
    through. diff[0] is the required difficulty."""
    if trusted:
        return diff[0]
    try:
        return processor.verify_proof_of_work(block_instance, miner_tx, last_tx, diff)
    except ValueError:
        if not validation_exceptions.is_exempt(node, block_instance.block_height_new, validation_exceptions.POW):
            raise
        validation_exceptions.note(node, block_instance.block_height_new, validation_exceptions.POW,
                                   f"recorded diff {diff[0]}")
        return diff[0]


def process_block_data(node, data, processor, db_handler, peer_ip) -> str:
    """Process the block data and return the last block hash."""
    for block in data:
        if node.IS_STOPPING:
            node.logger.app_log.warning("Process_blocks aborted, node is stopping")
            return node.last_block_hash

        try:
            update_fork_height(node, db_handler)
        except Exception as e:
            # rare (a real bug, not the no-signal case) — but a SILENT failure here would mean the fork
            # never activates with no explanation. Judging the block without the height could split us off.
            node.logger.app_log.warning(f"fork-height detection failed: {type(e).__name__}: {e}")
            node._fork_caught_up = False      # rescan before the next block, so the missed height is not lost
            raise tx_replay.NotPeerFault("fork height unknown, will retry") from e
        # Keep the mempool's fork view in sync so it admits post-fork-signed txs and rejects pre-fork-signed
        # ones aimed at a post-fork block. The digester stays the authority.
        sync_mempool_fork_view(node, db_handler)

        # Create block instance
        block_instance = Block(node)
        if node.is_mainnet:
            block = mainnet_history.canonical_order(block_instance.block_height_new, block, node.last_block_hash)
        block_instance.tx_count = len(block)

        # Check fork reward
        processor.check_fork_reward(block_instance)

        # post-fork DYNAMIC base fee (fee_dynamics, doc/18 §F): computed ONCE per block from recent demand;
        # the per-tx fee checks read node.base_fee. Pre-fork it's the static BASE_FEE, so historical fees
        # are unchanged. Deterministic (a pure function of the recent chain).
        node.fee_post_fork = is_post_fork(getattr(node, "fork_height", None), node.last_block + 1)
        if node.fee_post_fork:
            # congestion = block WEIGHT (tx count + openfield bytes // W_UNIT), read from the ledger. The
            # base_fee is CONSENSUS (it sets the per-tx required fee and the coinbase reward), so it MUST be
            # identical on every node. FAIL CLOSED: strict=True raises on any missing height in the window
            # rather than averaging over fewer blocks than peers (a different fee -> a fork).
            node.base_fee = fee_dynamics.next_base_fee(db_handler.store, node.last_block)
        else:
            node.base_fee = essentials.BASE_FEE

        # Mempool admission computes the SAME next-block fee itself (fee_dynamics.next_base_fee over the ledger
        # tip), so it never lags this value and is right from boot, before the first digest.

        # hf2 block limits: the count before the per-tx signature work, the size over the converted tuples
        # (the canonical strings every node derives) right after.
        if node.fee_post_fork and len(block) > block_limits.MAX_BLOCK_TXS:
            raise ValueError(f"block has {len(block)} transactions, more than {block_limits.MAX_BLOCK_TXS}")

        # Validate transactions. Post-fork only the coinbase here: the signatures of the others are the
        # expensive part and wait until the block has proven its work.
        miner_tx, txs = processor.convert_transactions(block, block_instance)
        if node.fee_post_fork:
            block_limits.check(block_instance.transaction_list_converted)
            processor.validate_transactions(txs[-1:], block_instance, coinbase=True)
        else:
            processor.validate_transactions(txs, block_instance, coinbase=True)

        # Validate block timestamp. doc/30: skipped in the trusted prefix (early sub-0.01s granularity)
        # and waivable per-height; otherwise a block older than the previous one is rejected.
        _trusted = validation_exceptions.in_trusted_prefix(node, block_instance.block_height_new)
        if miner_tx.q_block_timestamp <= node.last_block_timestamp and not _trusted:
            if not validation_exceptions.is_exempt(node, block_instance.block_height_new,
                                                   validation_exceptions.TIMESTAMP):
                raise tx_replay.StaleBlock(
                    f"Block is older {miner_tx.q_block_timestamp} than the previous one "
                    f"{node.last_block_timestamp}, will be rejected"
                )
            validation_exceptions.note(node, block_instance.block_height_new, validation_exceptions.TIMESTAMP,
                                       f"block ts {miner_tx.q_block_timestamp} <= prev {node.last_block_timestamp}")

        # Check for duplicate signatures (skipped in the trusted prefix — the checkpoint anchors integrity)
        if not _trusted and not node.fee_post_fork:
            processor.check_duplicate_signatures(block, block_instance)

        # Calculate difficulty
        diff = difficulty(node, db_handler)
        node.difficulty = diff
        log_difficulty_info(node, diff)

        # Post-fork the work covers the whole block, so it is checked before the per-transaction work.
        if node.fee_post_fork:
            diff_save = required_work_met(node, processor, block_instance, miner_tx, txs[-1], diff, _trusted)
            processor.validate_transactions(txs[:-1], block_instance, coinbase=False)
            if not _trusted:
                processor.check_duplicate_signatures(block, block_instance)

        # Calculate block hash — fork-aware (doc/29): at/after node.fork_height the binary/integer
        # block_hash_v2 (blake2b-256); below it the frozen legacy sha224. Gated by the destination height.
        block_instance.block_hash = bismuth_serialize.block_hash_at(
            block_instance.block_height_new, getattr(node, "fork_height", None),
            block_instance.transaction_list_converted, node.last_block_hash
        )
        # a few early mainnet blocks are not reproduced by their own rows (see MAINNET_HASH_QUIRKS)
        block_instance.block_hash = validation_exceptions.canonical_block_hash(
            node, block_instance.block_height_new, block_instance.block_hash)

        # doc/30 from-genesis anchor: at a checkpoint height the COMPUTED block hash must reproduce the
        # hardcoded canonical value. Because the block hash chains the previous one, this pins the ENTIRE
        # prefix below it — making it safe to have skipped per-item validation in the trusted prefix. Always
        # on; inert for a synced node (never re-digests these historical heights), fires only on catch-up.
        validation_exceptions.check_checkpoint(node, block_instance.block_height_new, block_instance.block_hash,
                                               peer_ip)

        # Reject a block we already have (raises "already have it")
        block_already_exists(db_handler, block_instance.block_hash, peer_ip)

        if not node.fee_post_fork:
            diff_save = required_work_met(node, processor, block_instance, miner_tx, txs[-1], diff, _trusted)

        # Process transaction balances
        processor.process_transaction_balances(block, block_instance, miner_tx)

        # Last validation check: the hf2 sender-type timing gate (before commit and before any hook — A6).
        processor.check_sender_types(block_instance)

        # Commit: rows, difficulty and every ledger index in ONE LMDB transaction.
        db_handler.commit_block(block_instance.block_height_new, block_instance.block_hash,
                                processor.block_transactions, diff_save)

        # Update node state (only once the block is durably committed)
        node.last_block = block_instance.block_height_new
        node.last_block_hash = block_instance.block_hash

        # Post-commit side effects ONLY (A6): mempool removal and plugin hooks never see a rejected block.
        # A plugin failure must not abort digestion of an already-committed block, so it is logged.
        processor.remove_from_mempool()
        try:
            execute_block_hooks(node, block_instance, miner_tx, diff_save, peer_ip, processor.block_transactions)
        except Exception as e:
            node.logger.app_log.warning(
                f"Plugin block hooks failed at {block_instance.block_height_new}: {type(e).__name__}: {e}")

        # Log success
        node.logger.app_log.warning(
            f"Valid block: {block_instance.block_height_new}: {block_instance.block_hash[:10]} "
            f"with {len(block)} txs, digestion from {peer_ip} completed in "
            f"{str(time.time() - float(block_instance.start_time_block))[:5]}s."
        )

        # Clear transactions and unban peer
        processor.block_transactions.clear()
        node.peers.unban(peer_ip)

        # The next block's rules may differ (fork crossing): re-sync the mempool view now, not at the next
        # digest, so the pool is revalidated before the next block template is built.
        sync_mempool_fork_view(node, db_handler)

        # Recalculate difficulty and trigger hook
        diff = difficulty(node, db_handler)
        node.difficulty = diff
        node.plugin_manager.execute_action_hook('diff', diff[0])

    return node.last_block_hash


def log_difficulty_info(node, diff: tuple) -> None:
    """Log difficulty-related information."""
    node.logger.app_log.warning(f"Time to generate block {node.last_block + 1}: {'%.2f' % diff[2]}")
    node.logger.app_log.warning(f"Current difficulty: {diff[3]}")
    node.logger.app_log.warning(f"Current blocktime: {diff[4]}")
    node.logger.app_log.warning(f"Current hashrate: {diff[5]}")
    node.logger.app_log.warning(f"Difficulty adjustment: {diff[6]}")
    node.logger.app_log.warning(f"Difficulty: {diff[0]} {diff[1]}")


def block_already_exists(db_handler, block_hash: str, peer_ip: str) -> bool:
    """Raise if a block with the given hash already exists; else return False."""
    existing = db_handler.store.height_by_hash(block_hash)
    if existing is not None:
        raise tx_replay.StaleBlock(
            f"Skipping digestion of block {block_hash[:10]} from {peer_ip}, "
            f"already have it on block_height {existing}"
        )
    return False


def execute_block_hooks(node, block_instance, miner_tx, diff_save, peer_ip, block_transactions):
    """Execute plugin hooks for the processed block."""
    node.plugin_manager.execute_action_hook('block', {
        'height': block_instance.block_height_new,
        'diff': diff_save,
        'hash': block_instance.block_hash,
        'timestamp': float(miner_tx.q_block_timestamp),
        'miner': miner_tx.miner_address,
        'ip': peer_ip
    })

    node.plugin_manager.execute_action_hook('fullblock', {
        'height': block_instance.block_height_new,
        'diff': diff_save,
        'hash': block_instance.block_hash,
        'timestamp': float(miner_tx.q_block_timestamp),
        'miner': miner_tx.miner_address,
        'ip': peer_ip,
        'transactions': block_transactions
    })

    # Modern class-based plugins (doc/27): drive their per-block derived-state maintenance. The
    # tokens_aliases plugin projects token:/alias= ops into its own LMDB store here — so post-fork the
    # node core itself carries no token/alias indexing logic.
    node.plugin_manager.dispatch_block(block_instance.block_height_new, block_transactions)


def handle_processing_error(node, db_handler, sdef, peer_ip, error, benign=False):
    """Handle errors during block processing. ``benign``: the sender is not to blame, so it gets no strike."""
    # Pinpoint the REAL failure site (deepest traceback frame) and keep the cause. The previous bare
    # `print(exc_type, file, lineno)` went to stdout (no timestamp/level), dropped the message, and
    # always reported digest.py's process_block_data call site instead of where the block actually
    # failed validation — making rejected-block diagnosis during sync impossible.
    _exc_type, _exc, exc_tb = sys.exc_info()
    frames = traceback.extract_tb(exc_tb)
    where = f"{os.path.basename(frames[-1].filename)}:{frames[-1].lineno}" if frames else "?"
    node.logger.app_log.warning(
        f"Chain: digestion from {peer_ip} failed at {where} - {type(error).__name__}: {error}")

    # The rejected block was never committed (commit is one atomic transaction), so the ledger tip IS the
    # last valid block; resync the in-memory tip from it.
    node.last_block = db_handler.block_height_max()
    node.last_block_hash = db_handler.last_block_hash()
    node.logger.app_log.warning(
        f"Chain: fell back to block {node.last_block} after rejecting a block from {peer_ip}")

    # Ban peer if necessary
    if not benign and node.peers.warning(sdef, peer_ip, "Rejected block", 2):
        raise ValueError(f"{peer_ip} banned")

    raise ValueError("Chain: digestion aborted")


def cleanup_after_processing(node, db_handler, peer_ip, started=None):
    """Clean up after block processing."""
    node.hdd_block = node.last_block
    node.hdd_hash = node.last_block_hash
    node.db_lock.release()
    node.logger.app_log.warning("Database lock released")

    # Execute cleanup hook (deltat = wall time of this digest call)
    delta_t = time.time() - float(started) if started is not None else 0.0

    node.plugin_manager.execute_action_hook('digestblock', {
        'failed': '',
        'ip': peer_ip,
        'deltat': delta_t,
        'blocks': 0,
        'txs': 0
    })
