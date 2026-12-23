"""
Mempool module for Bismuth nodes — the pending-transaction pool, held in memory.

Transactions are kept in an insertion-ordered dict keyed by signature, each with the time it was merged
(``mergedts``) so peers are only sent what is new to them. Nothing here is consensus: the digester
re-validates every transaction it includes. Thread safe (``self.lock`` guards every mutation).
"""

import block_store
import math
import os
import sys
import threading
import time
from decimal import Decimal

from polysign.signerfactory import SignerFactory

import bismuth_serialize
import block_limits
import essentials
import fee_dynamics
import sigbytes
import tx_replay
from digest_tx import wire_fields_strict_utf8, MAX_TX_ADDRESS_LEN
from fork import is_post_fork
from quantizer import quantize_two, quantize_eight

__version__ = "0.1.0"

DECIMAL0 = Decimal(0)

# If set to true, will always send empty Tx to other peers (but will accept theirs)
# Only to be used for debug/testing purposes
DEBUG_DO_NOT_SEND_TX = False

# Tx age limit (in seconds)
REFUSE_OLDER_THAN = 60 * 60 * 2  # 2 hours

# Block templates (transactions(): the local miner, mpget for pools, relay) withhold txs this close to the
# REFUSE_OLDER_THAN bound. A block rejects a tx older than its own timestamp minus 2 h, and the block is
# timestamped when it is FOUND, after the template was built, so a tx at the edge would make the whole block
# invalid (and, until the next purge, every template after it).
TEMPLATE_EXPIRY_MARGIN = 10 * 60

# Atomic units in one BIS, and the u64 bound of the post-fork binary pre-image amount field.
_UNITS = Decimal(100000000)
_MAX_UNITS = Decimal(2 ** 64)

# How long for freeze nodes that send late enough tx we already have in ledger
FREEZE_MIN = 5

MEMPOOL = None

# A pooled tx: the 8 wire fields + the merge time
_TS, _ADDR, _RECIP, _AMOUNT, _SIG, _PUB, _OP, _OF, _MERGED = range(9)

# Pre-fork admission bounds, in UTF-8 BYTES (pre-fork blocks truncate to 30 / 100000 chars, and bytes >=
# chars, so admitting by bytes is never looser than what a pre-fork block keeps). Post-fork both fields are
# uncapped for every tx (hf2, 3f3fb86a).
MAX_OPERATION_BYTES = 30
MAX_OPENFIELD_BYTES = 100000


class Mempool:
    """The mempool manager. Thread safe"""

    def __init__(self, app_log, config=None, db_lock=None, testnet=False, node=None):
        self.app_log = app_log
        # Live authoritative source for the hf2 mirror fields (fork_height / pk_registry). The digester also
        # pushes these into self.* each block; reading through node closes the window between process start
        # and the first digest. None (tests) => the self.* mirror. base_fee / fee_post_fork are informational
        # only: admission computes the next block's fee from the ledger (fee_dynamics.next_base_fee).
        self.node = node
        self.config = config
        self.db_lock = db_lock
        self.lock = threading.Lock()
        self.peers_lock = threading.Lock()
        # ip: last time sent
        self.peers_sent = dict()
        self.fork_height = None
        self.pk_registry = None
        self.base_fee = None
        self.fee_post_fork = False
        self.testnet = testnet
        self._txs = {}          # signature -> 9-tuple
        self._txids = {}        # post-fork content txid -> signature (txid dedup inside the pool)
        app_log.warning("Status: In memory mempool created")

    def _hf(self, name):
        if self.node is not None:
            return getattr(self.node, name, getattr(self, name))
        return getattr(self, name)

    def _is_regnet(self):
        """Regnet detection, unified with the node/digester (node.is_regnet; else "regnet" in config.version)."""
        if self.node is not None and getattr(self.node, "is_regnet", None) is not None:
            return bool(self.node.is_regnet)
        return "regnet" in str(getattr(self.config, "version", "") or "")

    def _drop(self, signature):
        """Remove one pooled tx and its txid entry. Caller holds self.lock."""
        self._txs.pop(signature, None)
        for t in [t for t, sig in self._txids.items() if sig == signature]:
            del self._txids[t]

    def _ledger(self, ledger):
        """The ledger store from whatever the caller handed us (a DbHandler, the store, or None -> node)."""
        if ledger is None and self.node is not None:
            ledger = getattr(self.node, "ledger", None)
        return block_store.as_ledger(ledger)

    # ------------------------------------------------------------------ reads
    def transactions(self, since=None):
        """Pooled txs as 9-tuples (8 wire fields + mergedts), largest amount first — the block-template and
        relay feed. ``since``: only txs merged after that time. Txs within TEMPLATE_EXPIRY_MARGIN of the age
        limit (or already past it but not yet purged) are withheld: a block carrying one is rejected."""
        cutoff = time.time() - REFUSE_OLDER_THAN + TEMPLATE_EXPIRY_MARGIN
        with self.lock:
            rows = [r for r in self._txs.values() if float(r[_TS]) > cutoff]
        if since is not None:
            rows = [r for r in rows if r[_MERGED] > since]
        return sorted(rows, key=lambda r: float(r[_AMOUNT]), reverse=True)

    def wire_transactions(self):
        """All pooled txs in the 8-field wire form, in pool order."""
        with self.lock:
            return [r[:8] for r in self._txs.values()]

    def get(self, signature):
        with self.lock:
            return self._txs.get(signature)

    def find_openfield(self, openfield):
        """The timestamp of a pooled tx carrying exactly ``openfield``, or None."""
        with self.lock:
            for r in self._txs.values():
                if r[_OF] == openfield:
                    return r[_TS]
        return None

    def by_address(self, address, valid_only=True):
        cutoff = time.time() - REFUSE_OLDER_THAN
        with self.lock:
            return [r for r in self._txs.values()
                    if (r[_ADDR] == address or r[_RECIP] == address)
                    and (not valid_only or float(r[_TS]) > cutoff)]

    def mp_get(self, balance_address):
        """(amount, openfield, operation) of the address's pending sends younger than the age limit."""
        cutoff = time.time() - REFUSE_OLDER_THAN
        with self.lock:
            return [(r[_AMOUNT], r[_OF], r[_OP]) for r in self._txs.values()
                    if r[_ADDR] == balance_address and float(r[_TS]) > cutoff]

    def sig_check(self, signature):
        with self.lock:
            return signature in self._txs

    def count(self):
        with self.lock:
            return len(self._txs)

    def status(self):
        """Stats on the current mempool: (tx#, openfield len, distinct sender#, distinct recipient#)."""
        try:
            limit = time.time()
            with self.peers_lock:
                peers_snapshot = dict(self.peers_sent)
            frozen = [peer for peer in peers_snapshot if peers_snapshot[peer] > limit]
            self.app_log.warning("Status: MEMPOOL Frozen = {}".format(", ".join(frozen)))
            limit = limit - 15 * 60
            with self.peers_lock:
                self.peers_sent = {peer: self.peers_sent[peer] for peer in self.peers_sent if
                                   self.peers_sent[peer] > limit}
            self.app_log.warning(
                "Status: MEMPOOL Live = {}".format(", ".join(set(peers_snapshot.keys()) - set(frozen))))
            with self.lock:
                rows = list(self._txs.values())
            count = len(rows)
            open_len = sum(len(r[_OF]) for r in rows) if rows else None
            senders = len({r[_ADDR] for r in rows})
            recipients = len({r[_RECIP] for r in rows})
            self.app_log.warning(
                "Status: MEMPOOL {} Txs from {} senders to {} distinct recipients. Openfield len {}".
                format(count, senders, recipients, open_len))
            return count, open_len, senders, recipients
        except Exception:
            return (0, 0, 0, 0)

    def size(self):
        """Current size of the (still valid) mempool in MB."""
        cutoff = time.time() - REFUSE_OLDER_THAN
        with self.lock:
            valid = [r[:8] for r in self._txs.values() if float(r[_TS]) > cutoff]
        return sys.getsizeof(str(valid)) / 1000000.0

    # ------------------------------------------------------------------ maintenance
    def purge(self):
        """Drop txs older than the age limit."""
        cutoff = time.time() - REFUSE_OLDER_THAN
        with self.lock:
            self.app_log.warning("Purging mempool")
            for sig in [s for s, r in self._txs.items() if not float(r[_TS]) > cutoff]:   # NaN-safe
                self._drop(sig)

    def clear(self):
        with self.lock:
            self._txs.clear()
            self._txids.clear()

    def delete_transaction(self, signature):
        with self.lock:
            self._drop(signature)

    def revalidate(self, ledger=None, senders=None):
        """Re-admit pooled txs under the CURRENT rules and ledger. Called by the digester when the hf2 view
        for the next block flips or the next block's base fee rises (every tx), and after each block for the
        txs of the addresses that block spent from (``senders``: their balance dropped, so a pooled spend may
        now overspend). Txs that no longer pass are dropped instead of wedging block templates. Runs under the
        digester's db_lock (revert=True)."""
        with self.lock:
            if senders is None:
                rows = [list(r[:8]) for r in self._txs.values()]
                self._txs.clear()
                self._txids.clear()
            else:
                senders = set(senders)
                rows = [list(r[:8]) for r in self._txs.values() if r[_ADDR] in senders]
                for r in rows:
                    self._drop(r[_SIG])
        if rows:
            self.merge(rows, "127.0.0.1", ledger=ledger, size_bypass=True, revert=True)
        self.app_log.warning("Mempool: revalidated {} txs, {} kept".format(len(rows), self.count()))

    def close(self):
        pass

    # ------------------------------------------------------------------ peers
    def sent(self, peer_ip):
        """Record the time of the last mempool send to this peer."""
        when = time.time()
        with self.peers_lock:
            if self.peers_sent.get(peer_ip, 0) <= when:
                self.peers_sent[peer_ip] = when

    def sendable(self, peer_ip):
        """Is the mempool sendable to this peer (sent more than 30 s ago)?"""
        if peer_ip not in self.peers_sent:
            return True
        return self.peers_sent[peer_ip] < time.time() - 30

    def tx_to_send(self, peer_ip, peer_txs=None):
        """The txs to send to a peer: everything merged since we last sent to it, minus what it sent us."""
        if DEBUG_DO_NOT_SEND_TX:
            print("I have {} txs for {} but won't send".format(self.count(), peer_ip))
            return []
        if peer_ip not in self.peers_sent:
            raw = self.transactions()
        else:
            # add some margin to account for tx in the future, 5 sec
            raw = self.transactions(since=self.peers_sent[peer_ip] - 5)
        if peer_txs:
            peers_sig = {tx[4] for tx in peer_txs}
            return [tx for tx in raw if tx[4] not in peers_sig]
        return raw

    def space_left_for_tx(self, transaction, mempool_size, height=0, fork_height=None):
        """Tells if we should let a specific tx in, depending on space left and its characteristics.

        Anti-spam (doc/17): as the pool fills, admission tightens to higher-FEE txs. Priority is the
        tx's actual deterministic fee — the one thing a spammer cannot inflate without paying it —
        NOT the nominal `amount` and NOT a per-address allow-list. transaction[6]=operation, [7]=openfield.
        ``height`` (the block the tx would be mined into) and ``fork_height`` select the fee rule.
        """
        if mempool_size < 0.3:
            return True
        fee = float(essentials.fee_calculate(str(transaction[7]), str(transaction[6]), block=height,
                                             fork_height=fork_height))
        if mempool_size < 0.4:
            return fee > float(essentials.BASE_FEE)
        if mempool_size < 0.5:
            return fee >= 1.0
        if mempool_size < 0.6:
            return fee >= 10.0
        return False

    # ------------------------------------------------------------------ merge
    def merge(self, data: list, peer_ip: str, ledger=None, size_bypass: bool = False, wait: bool = False,
              revert: bool = False) -> list:
        """
        Checks and merge the tx list in our mempool
        :param data:
        :param peer_ip:
        :param ledger: the ledger (DbHandler / BlockStore); None -> node.ledger
        :param size_bypass: if True, will merge whatever the mempool size is
        :param wait: if True, will wait until the main db_lock is free. if False, will just drop.
        :param revert: if True, we are reverting tx from digest_block, so main lock is on.
        :return:
        """
        if not data:
            return ["Mempool from {} was empty".format(peer_ip)]
        mempool_result = []
        if data == '*':
            raise ValueError("Connection lost")
        try:
            if self.peers_sent[peer_ip] > time.time() and peer_ip != '127.0.0.1':
                self.app_log.warning("Mempool ignoring merge from frozen {}".format(peer_ip))
                mempool_result.append("Mempool ignoring merge from frozen {}".format(peer_ip))
                return mempool_result
        except KeyError:
            pass
        if not essentials.is_sequence(data):
            if peer_ip != '127.0.0.1':
                with self.peers_lock:
                    self.peers_sent[peer_ip] = time.time() + 10 * 60
                self.app_log.warning("Freezing mempool from {} for 10 min - Bad TX format".format(peer_ip))
            mempool_result.append("Bad TX Format")
            return mempool_result

        if not revert:
            while self.db_lock is not None and self.db_lock.locked():
                # prevent transactions which are just being digested from being added to mempool
                if not wait:
                    mempool_result.append("Locked ledger, dropping txs")
                    return mempool_result
                self.app_log.warning("Waiting for block digestion to finish before merging mempool")
                time.sleep(1)

        store = self._ledger(ledger)
        mempool_result.append("Mempool merging started from {}".format(peer_ip))
        time_now = time.time()
        mempool_size = self.size()
        base_fees = {}          # destination tip -> that next block's base fee (post-fork), per merge call

        with self.lock:
            try:
                block_list = data
                if not isinstance(block_list[0], list):  # a single tx
                    block_list = [block_list]

                for transaction in block_list:
                    # A4(d): every text field must strictly encode as UTF-8 (a lone surrogate passes the
                    # repr-escaped signing buffer but can never be stored).
                    if not essentials.is_sequence(transaction) or len(transaction) < 8 \
                            or not wire_fields_strict_utf8(transaction[:8]):
                        mempool_result.append("Mempool: Malformed transaction")
                        continue
                    if not (size_bypass or self.space_left_for_tx(transaction, mempool_size, (store.tip() or 0) + 1,
                                                                  self._hf('fork_height'))):
                        mempool_result.append("Local mempool is already full for this tx type, skipping merging")
                        continue
                    try:
                        mempool_timestamp = '%.2f' % (quantize_two(transaction[0]))
                        mempool_timestamp_float = float(transaction[0])
                        if not math.isfinite(mempool_timestamp_float):
                            raise ValueError("non-finite")   # NaN passes every time comparison below
                    except Exception:
                        mempool_result.append("Mempool: Invalid timestamp {}".format(transaction[0]))
                        continue
                    # A1: reject (never truncate) an over-length address/recipient: the signature, the stored
                    # row and the block debit sum must all see the SAME address string.
                    if len(str(transaction[1])) > MAX_TX_ADDRESS_LEN \
                            or str(transaction[1]).endswith("\n") \
                            or not essentials.address_validate(str(transaction[1])):
                        mempool_result.append("Mempool: Invalid address {}".format(transaction[1]))
                        continue
                    mempool_address = str(transaction[1])
                    if len(str(transaction[2])) > MAX_TX_ADDRESS_LEN \
                            or str(transaction[2]).endswith("\n") \
                            or not essentials.address_validate(str(transaction[2])):
                        mempool_result.append("Mempool: Invalid recipient {}".format(transaction[2]))
                        continue
                    mempool_recipient = str(transaction[2])
                    try:
                        # consensus boundary: the legacy '%.8f' decimal-string amount the signature covers
                        mempool_amount = '%.8f' % (quantize_eight(transaction[3]))
                        mempool_amount_float = float(transaction[3])
                        # finite and within the u64 unit field of the post-fork pre-image (else the txid
                        # build raises and aborts the rest of this batch)
                        if not (math.isfinite(mempool_amount_float)
                                and quantize_eight(transaction[3]) * _UNITS < _MAX_UNITS):
                            raise ValueError("out of range")
                    except Exception:
                        mempool_result.append("Mempool: Invalid amount {}".format(transaction[3]))
                        continue
                    if len(str(transaction[4])) > essentials.MAX_TX_SIGNATURE_LEN:
                        mempool_result.append("Mempool: Invalid signature len{}".format(len(str(transaction[4]))))
                        continue
                    mempool_signature_enc = str(transaction[4])
                    if len(str(transaction[5])) > essentials.MAX_TX_PUBKEY_LEN:
                        mempool_result.append("Mempool: Invalid pubkey len{}".format(len(str(transaction[5]))))
                        continue
                    mempool_public_key_b64encoded = str(transaction[5])
                    if "b'" == mempool_public_key_b64encoded[:2]:
                        mempool_public_key_b64encoded = transaction[5][2:essentials.MAX_TX_PUBKEY_LEN + 2]

                    last_block = store.tip() or 0
                    # hf2: the DESTINATION height (tip+1) decides the signing scheme and the post-fork checks.
                    _fork_height = self._hf('fork_height')
                    mempool_post_fork = is_post_fork(_fork_height, last_block + 1)

                    if mempool_post_fork and block_limits.tx_bytes(transaction) > block_limits.MAX_TX_BYTES:
                        mempool_result.append("Mempool: Transaction does not fit in a block")
                        continue

                    # A4(a): post-fork-only SENDER types (multisig / ML-DSA / secp256r1) are rejected by every
                    # pre-fork block (digest.check_sender_types) — never admit what no block can include.
                    if not mempool_post_fork and SignerFactory.address_is_post_fork_sender_type(mempool_address):
                        mempool_result.append("Mempool: sender type requires hf2 activation")
                        continue

                    # A2: one canonical wire spelling per signature (all heights), else a re-encoded
                    # signature would slip past the exact-string dedup below and replay a confirmed tx.
                    if not sigbytes.is_canonical_wire_signature(mempool_signature_enc, mempool_address,
                                                                post_fork=mempool_post_fork):
                        mempool_result.append("Mempool: Non-canonical signature encoding")
                        continue

                    # hf2 (3f3fb86a): operation/openfield are free-form and uncapped for EVERY tx post-fork; the
                    # 30 / 100000 caps and the mandatory-message rule are a PRE-FORK admission policy (counted in
                    # UTF-8 bytes, never looser than the char truncation a pre-fork block applies).
                    mempool_operation = str(transaction[6])
                    mempool_openfield = str(transaction[7])
                    if not mempool_post_fork:
                        if len(mempool_operation.encode("utf-8")) > MAX_OPERATION_BYTES:
                            mempool_result.append("Mempool: Invalid operation len{}".format(len(mempool_operation)))
                            continue
                        if len(mempool_openfield.encode("utf-8")) > MAX_OPENFIELD_BYTES:
                            mempool_result.append("Mempool: Invalid openfield len{}".format(len(mempool_openfield)))
                            continue
                    if not mempool_post_fork and len(mempool_openfield) <= 4:
                        _mandatory = getattr(self.config, "mandatory_message", None) or {}
                        if mempool_recipient in _mandatory.keys():
                            mempool_result.append("Mempool: Missing message - {}".format(
                                _mandatory[mempool_recipient]))
                            continue

                    if mempool_amount_float < 0 or mempool_amount.startswith("-"):
                        mempool_result.append("Mempool: Negative balance spend attempt")
                        continue
                    if mempool_timestamp_float > time_now:
                        mempool_result.append("Mempool: Future transaction rejected {}s".
                                              format(mempool_timestamp_float - time_now))
                        continue
                    if mempool_timestamp_float < time_now - REFUSE_OLDER_THAN:
                        mempool_result.append("Mempool: Too old a transaction")
                        continue

                    try:
                        SignerFactory.verify_tx_signature(
                            mempool_post_fork, mempool_timestamp, mempool_address, mempool_recipient,
                            mempool_amount, mempool_operation, mempool_openfield,
                            mempool_signature_enc, mempool_public_key_b64encoded,
                            registry=self._hf('pk_registry'))
                    except Exception as e:
                        mempool_result.append(f"Mempool: Signature did not match for address ({e})")
                        continue

                    # A4(b): post-fork the content txid is the canonical identity — dedup on it against
                    # the ledger (txid index) and the pool, exactly as block validation does.
                    mempool_txid = None
                    if mempool_post_fork:
                        mempool_txid = bismuth_serialize.tx_id_v2_s(
                            mempool_timestamp, mempool_address, mempool_recipient, mempool_amount,
                            mempool_operation, mempool_openfield)
                        if store.txid_height(mempool_txid) is not None:
                            mempool_result.append("That transaction is already in our ledger (txid)")
                            continue
                        _other = self._txids.get(mempool_txid)
                        if _other is not None and _other != mempool_signature_enc:
                            mempool_result.append("That transaction is already in our mempool (txid)")
                            continue

                    mempool_in = mempool_signature_enc in self._txs
                    # reject transactions already on the confirmed chain
                    ledger_rows = store.signature_rows(mempool_signature_enc, max_height=last_block, limit=1)
                    ledger_in = float(ledger_rows[0][1]) if ledger_rows else None
                    if mempool_in and ledger_in is not None:
                        self._drop(mempool_signature_enc)
                        mempool_result.append("Mempool: Transaction deleted from our mempool")
                        continue
                    if ledger_in is not None:
                        mempool_result.append("That transaction is already in our ledger")
                        # a syncing peer: if the tx is not recent, stop taking its mempool for FREEZE_MIN
                        if (peer_ip != '127.0.0.1') and (ledger_in < time_now - 60 * 15):
                            with self.peers_lock:
                                self.peers_sent[peer_ip] = time.time() + FREEZE_MIN * 60
                            self.app_log.warning("Freezing mempool from {} for {} min.".format(peer_ip, FREEZE_MIN))
                        continue
                    if mempool_in:
                        mempool_result.append("That transaction is already in our mempool")
                        continue

                    # Pre-fork the signature is the only id, and it can be re-encoded: also match the content.
                    _wire = (mempool_timestamp, mempool_address, mempool_recipient, mempool_amount,
                             mempool_signature_enc, mempool_public_key_b64encoded, mempool_operation,
                             mempool_openfield)
                    if tx_replay.is_replay(store, _wire, min(last_block, int(_fork_height or last_block + 1) - 1)):
                        mempool_result.append("That transaction is already in our ledger (same content)")
                        continue
                    if not mempool_post_fork:
                        if any(r[:_SIG] == _wire[:_SIG] and r[_OP:_MERGED] == _wire[_OP:]
                               for r in self._txs.values()):
                            mempool_result.append("That transaction is already in our mempool (same content)")
                            continue

                    # balance: confirmed ledger balance minus this address's still-valid pending sends + fees,
                    # every fee at the base fee the NEXT block charges (post-fork dynamic, else static).
                    mempool_result.append("Mempool: Received address: {}".format(mempool_address))
                    _base_fee = None
                    if mempool_post_fork:
                        if last_block not in base_fees:
                            try:
                                base_fees[last_block] = fee_dynamics.next_base_fee(store, last_block)
                            except Exception as e:
                                base_fees[last_block] = None
                                self.app_log.warning("Mempool: base fee unavailable: {}".format(e))
                        _base_fee = base_fees[last_block]
                        if _base_fee is None:
                            mempool_result.append("Mempool: Cannot compute the base fee")
                            continue
                    debit_mempool = DECIMAL0
                    _cutoff = time.time() - REFUSE_OLDER_THAN
                    _pending = [(r[_AMOUNT], r[_OF], r[_OP]) for r in self._txs.values()
                                if r[_ADDR] == mempool_address and float(r[_TS]) > _cutoff]
                    for x in _pending:
                        fee = essentials.fee_calculate(x[1], x[2], block=last_block + 1, base_fee=_base_fee,
                                                       fork_height=_fork_height)
                        debit_mempool += quantize_eight(x[0]) + fee

                    balance_pre = store.balance(mempool_address)
                    balance = balance_pre - debit_mempool - quantize_eight(mempool_amount)

                    if mempool_post_fork:
                        _mat = essentials.coinbase_maturity(self._is_regnet())
                        _immature = essentials.immature_coinbase(mempool_address, last_block + 1, store, _mat,
                                                                 self.app_log)
                        balance -= _immature
                        balance_pre -= _immature

                    fee = essentials.fee_calculate(mempool_openfield, mempool_operation, block=last_block + 1,
                                                   base_fee=_base_fee, fork_height=_fork_height)
                    if quantize_eight(mempool_amount) > balance_pre:
                        mempool_result.append("Mempool: Sending more than owned")
                        continue
                    if balance - fee < 0:
                        mempool_result.append("Mempool: Cannot afford to pay fees")
                        continue

                    self._txs[mempool_signature_enc] = (
                        mempool_timestamp, mempool_address, mempool_recipient, mempool_amount,
                        mempool_signature_enc, mempool_public_key_b64encoded, mempool_operation,
                        mempool_openfield, int(time_now))
                    if mempool_txid is not None:
                        self._txids[mempool_txid] = mempool_signature_enc
                    mempool_result.append("Mempool updated with a received transaction from {}".format(peer_ip))
                    mempool_result.append("Success")  # WARNING: Do not change string or case ever!
                    mempool_size += sys.getsizeof(str(transaction)) / 1000000.0
                return mempool_result
            except Exception as e:
                self.app_log.warning("Mempool: Error processing: {} {}".format(data, e))
                if self.config.debug:
                    exc_type, exc_obj, exc_tb = sys.exc_info()
                    fname = os.path.split(exc_tb.tb_frame.f_code.co_filename)[1]
                    self.app_log.warning("{} {} {}".format(exc_type, fname, exc_tb.tb_lineno))
                    mempool_result.append("Exception: {}".format(str(e)))
                    raise
        return mempool_result
