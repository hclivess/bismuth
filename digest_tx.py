"""
Block & transaction data model for ``digest`` — the ``Transaction`` / ``MinerTransaction`` /
``Block`` value objects plus the consensus quantizers (``quantize_two`` / ``quantize_eight``).
Extracted from ``digest.py``; the ``BlockProcessor`` engine and the ``digest_block`` orchestration
stay there. Consensus boundary: ``Transaction`` reconstructs the canonical ``'%.8f'`` / ``'%.2f'``
strings that every signature scheme (via ``SignerFactory.verify_tx_signature``) and both block-hash eras
consume, so the pre-fork conversion is kept byte-identical (HARDFORK tags preserved). NOTE: these
quantizers differ from ``quantizer.py`` (no falsy short-circuit) and must not be swapped for those.
"""
import time
from decimal import Decimal
from typing import Any

import essentials
import sigbytes
import tx_replay
from essentials import address_is_rsa, MAX_TX_SIGNATURE_LEN, MAX_TX_PUBKEY_LEN
from fork import is_post_fork
from polysign.signerfactory import SignerFactory

# Max stored length of address / recipient (the legacy [:56] slice; every real scheme is <= 56 chars).
MAX_TX_ADDRESS_LEN = 56


def wire_fields_strict_utf8(fields) -> bool:
    """True iff every ``str`` field strictly encodes as UTF-8 (no lone surrogates). The ledger stores these
    strings via msgpack / UTF-8 index keys, which reject surrogates, so a field failing this could never be
    committed. Non-str fields (floats, bytes) are not text and pass."""
    try:
        for f in fields:
            if isinstance(f, str):
                f.encode("utf-8")
        return True
    except UnicodeEncodeError:
        return False


def quantize_two(value: float) -> Decimal:
    """Quantize to 2 decimal places."""
    return Decimal(value).quantize(Decimal('0.01'))


def quantize_eight(value: Any) -> Decimal:
    """Quantize to 8 decimal places."""
    return Decimal(value).quantize(Decimal('0.00000001'))


class Transaction:
    """Represents a single transaction within a block."""

    def __init__(self):
        self.start_time_tx = 0
        self.q_received_timestamp = 0
        self.received_timestamp = "0.00"
        self.received_address = None
        self.received_recipient = None
        self.received_amount = 0
        self.received_signature_enc = None
        self.received_public_key_b64encoded = None
        self.received_operation = None
        self.received_openfield = None

    def from_raw_transaction(self, transaction: tuple, index: int, tx_count: int,
                             block_height: int = None, fork_height=None) -> 'MinerTransaction':
        """Parse raw transaction data and populate fields.

        Post-fork (A1/A2) an over-length address/recipient/signature/public_key is REJECTED instead of
        silently truncated: truncation let the stored/verified form differ from the wire form (the debit sum
        compared the raw address, so a padded sender escaped its own debit). Pre-fork the frozen truncation
        is kept byte-for-byte."""
        _post_fork = is_post_fork(fork_height, block_height)
        if _post_fork:
            if len(str(transaction[1])) > MAX_TX_ADDRESS_LEN or len(str(transaction[2])) > MAX_TX_ADDRESS_LEN:
                raise ValueError("post-fork address/recipient exceeds %d chars" % MAX_TX_ADDRESS_LEN)
            if len(str(transaction[4])) > MAX_TX_SIGNATURE_LEN:
                raise ValueError("post-fork signature exceeds %d chars" % MAX_TX_SIGNATURE_LEN)
            if len(str(transaction[5])) > MAX_TX_PUBKEY_LEN:
                raise ValueError("post-fork public key exceeds %d chars" % MAX_TX_PUBKEY_LEN)
        self.start_time_tx = quantize_two(time.time())
        self.q_received_timestamp = quantize_two(transaction[0])
        self.received_timestamp = '%.2f' % self.q_received_timestamp
        self.received_address = str(transaction[1])[:56]
        self.received_recipient = str(transaction[2])[:56]
        # HARDFORK: consensus boundary — the signature/hash are computed over the legacy
        # '%.8f' decimal-string amount (and the '%.2f' timestamp above), so even integer storage must
        # reconstruct these strings here. transaction[3] is the received wire amount (always decimal),
        # so this stays until the hard fork signs/hashes native integer units and these conversions go.
        self.received_amount = '%.8f' % (quantize_eight(transaction[3]))
        self.received_signature_enc = str(transaction[4])[:MAX_TX_SIGNATURE_LEN]
        self.received_public_key_b64encoded = str(transaction[5])[:MAX_TX_PUBKEY_LEN]
        # hf2: operation/openfield are free-form and uncapped POST-FORK (doc/41, generalized). Pre-fork the
        # legacy 30 / 100000 truncation is part of FROZEN consensus: it defines the canonical signing-buffer
        # and legacy-block-hash input even for an over-length field that a peer-relayed block could carry
        # (such a block bypasses the mempool caps), so it MUST be preserved below the fork. Gate on the
        # DESTINATION height — below the fork: truncate (byte-identical to legacy); at/after: full value.
        self.received_operation = str(transaction[6]) if _post_fork else str(transaction[6])[:30]
        self.received_openfield = str(transaction[7]) if _post_fork else str(transaction[7])[:100000]

        # Check if this is the mining transaction (last in block)
        if index == tx_count - 1:
            if float(self.received_amount) != 0:
                raise ValueError("Coinbase (Mining) transaction must have zero amount")
            # hf2 §2.C: the coinbase is PoW-authorized (no signature), so ANY address scheme can mine. The
            # legacy RSA-only restriction is enforced PRE-FORK only, in validate() (which knows the fork
            # height); removing it here lets ecdsa / ED25519 / ML-DSA / multisig miners win blocks post-fork.

            # Return miner transaction data
            miner_tx = MinerTransaction()
            miner_tx.q_block_timestamp = self.q_received_timestamp
            # PoW nonce source is fork-dependent and selected at PoW-check time (verify_proof_of_work):
            # pre-fork the nonce rides in the openfield; post-fork (doc/41) it rides in the freed signature
            # slot, leaving the openfield as free miner data.
            miner_tx.nonce = self.received_openfield[:128]
            miner_tx.nonce_v2 = self.received_signature_enc or ""   # whole slot, bounded in validate()
            miner_tx.miner_address = self.received_address
            return miner_tx

        return None

    def validate(self, node, last_block_timestamp: float, block_height: int = None,
                 verify_signature: bool = True, is_coinbase: bool = False) -> None:
        """Validate transaction elements. Raises ValueError on invalid transaction.

        ``block_height`` is the height this tx is being validated INTO; it fork-gates the signature scheme
        (post-hf2 single-sig secp256k1 verifies by ecrecover over the content txid). When None (legacy
        callers), verification falls back to the pre-fork scheme.

        ``verify_signature`` False skips ONLY the expensive cryptographic signature check (the field/amount/
        timestamp/address checks still run). Used by the from-genesis ``assume_valid_height`` fast-path
        (doc/30) for history already buried under millions of PoW blocks. Default True == verify every sig."""
        # Timestamp checks (cheap operations first)
        if self.start_time_tx < self.q_received_timestamp:
            minutes_future = quantize_two((self.q_received_timestamp - self.start_time_tx) / 60)
            raise ValueError(f"Future transaction not allowed, timestamp {minutes_future} minutes in the future")

        if last_block_timestamp - 86400 > self.q_received_timestamp:
            raise ValueError("Transaction older than 24h not allowed.")

        # Amount validation
        if float(self.received_amount) < 0:
            raise ValueError("Negative balance spend attempt")
        # "-0.00000000" is stored as 0, so it would be hashed and signed differently when read back
        if str(self.received_amount).startswith("-") and (
                block_height is None or tx_replay.content_check_active(node, block_height)):
            raise ValueError("Signed zero amount")

        # Address validation
        if not essentials.address_validate(self.received_address):
            raise ValueError("Not a valid sender address")
        if not essentials.address_validate(self.received_recipient):
            raise ValueError("Not a valid recipient address")
        # the address patterns end in "$", which also matches before a trailing newline
        if is_post_fork(getattr(node, "fork_height", None), block_height) and (
                self.received_address.endswith("\n") or self.received_recipient.endswith("\n")):
            raise ValueError("address ends in a newline")

        # doc/41 coinbase field bounds (post-fork). The coinbase is sig-less and fee-free, so its wire slots
        # are free, unauthenticated miner data; the mining-header slots (nonce/commitment) are hashed into the
        # consensus block hash under a u8 length prefix. Reject an oversized/malformed coinbase HERE (before
        # the block hash is computed in process_block_data) so it fails with a clean error rather than an
        # OverflowError inside the hash, and so the fee-free operation/openfield cannot balloon into a
        # block-size DoS. Structural check (not a signature check) — runs even on the assume-valid fast path.
        # Byte lengths (UTF-8) match what the u8 prefix and the serializer actually measure.
        fork_height = getattr(node, "fork_height", None)
        post_fork = is_post_fork(fork_height, block_height)
        if is_coinbase and post_fork:
            if len((self.received_signature_enc or "").encode("utf-8")) > essentials.COINBASE_MINING_SLOT_MAX:
                raise ValueError("post-fork coinbase nonce slot exceeds %d bytes"
                                 % essentials.COINBASE_MINING_SLOT_MAX)
            if len((self.received_public_key_b64encoded or "").encode("utf-8")) > essentials.COINBASE_MINING_SLOT_MAX:
                raise ValueError("post-fork coinbase commitment slot exceeds %d bytes"
                                 % essentials.COINBASE_MINING_SLOT_MAX)
            if len((self.received_operation or "").encode("utf-8")) > essentials.COINBASE_FREEFIELD_MAX:
                raise ValueError("post-fork coinbase operation exceeds %d bytes"
                                 % essentials.COINBASE_FREEFIELD_MAX)
            if len((self.received_openfield or "").encode("utf-8")) > essentials.COINBASE_FREEFIELD_MAX:
                raise ValueError("post-fork coinbase openfield exceeds %d bytes"
                                 % essentials.COINBASE_FREEFIELD_MAX)

        # A2: post-fork a NON-coinbase signature must be in its canonical wire encoding (strict padded
        # base64, or lowercase even-length hex for the recoverable secp256k1 form). The decoders are lenient
        # (spare bits in the last base64 char, junk chars, uppercase hex), so a re-encoded signature would
        # verify yet dodge the exact-string signature dedup. Structural, so it also runs on the assume-valid
        # path. (Post-fork the content-txid dedup catches replays too; this keeps ONE signature string per tx.)
        if post_fork and not is_coinbase and not sigbytes.is_canonical_wire_signature(
                self.received_signature_enc, self.received_address, post_fork=True):
            raise ValueError("post-fork signature is not canonically encoded")

        # Signature verification (expensive operation last). Fork-gated on the single hf2 fork_height:
        # at/after it an ordinary single-sig secp256k1 tx is verified by ecrecover over the content txid
        # (Ethereum-shape, public key dropped); pre-fork txs and post-fork RSA/ED25519/multisig keep the
        # legacy buffer+explicit-pubkey verification.
        if not verify_signature:
            return   # assume-valid fast-path (doc/30): trusted history, signature re-check skipped
        # hf2 §2.C: PRE-FORK the coinbase must be a legacy RSA address (frozen rule — a non-upgraded node
        # rejects a non-RSA coinbase, so an upgraded node must too, for chain-split safety). POST-FORK any
        # valid scheme may mine (already address_validate'd above; PoW + reward formula authorize it).
        if is_coinbase and not post_fork and not address_is_rsa(self.received_address):
            raise ValueError("pre-fork coinbase (mining) transaction must be a legacy RSA address")
        SignerFactory.verify_tx_signature(
            post_fork,
            self.received_timestamp,
            self.received_address,
            self.received_recipient,
            self.received_amount,
            self.received_operation,
            self.received_openfield,
            self.received_signature_enc,
            self.received_public_key_b64encoded,
            registry=getattr(node, "pk_registry", None),   # doc/40 pubkey-by-reference resolution
            is_coinbase=is_coinbase,                        # doc/29 §2.C coinbase compaction (sig-less)
        )

    def to_tuple(self) -> tuple:
        """Convert transaction to tuple format for storage."""
        return (
            self.received_timestamp,
            self.received_address,
            self.received_recipient,
            self.received_amount,
            self.received_signature_enc,
            self.received_public_key_b64encoded,
            self.received_operation,
            self.received_openfield
        )


class MinerTransaction:
    """Represents the mining transaction (coinbase) of a block."""

    def __init__(self):
        self.q_block_timestamp = 0
        self.nonce = None        # pre-fork PoW nonce source: the coinbase openfield
        self.nonce_v2 = None     # doc/41 post-fork PoW nonce source: the coinbase signature slot
        self.miner_address = None


class Block:
    """Represents a block being processed."""

    def __init__(self, node):
        self.tx_count = 0
        self.block_height_new = node.last_block + 1
        self.block_hash = 'N/A'
        self.transaction_list_converted = []
        self.mining_reward = None
        self.start_time_block = quantize_two(time.time())
