"""
Common helpers for Bismuth - Optimized Version
"""
import block_store
import fork
import base64
import math
import re
from collections import Counter
from functools import lru_cache

import requests
from quantizer import quantize_eight
from decimal import Decimal
from polysign.signerfactory import SignerFactory

import amounts
import bismuth_serialize
import ledger_checkpoint
import wallet_helpers

# Max base64 lengths for a tx's signature / public-key fields (anti-DoS bounds applied at mempool admission
# and tx parsing). Originally 684 / 1068 — sized for RSA (512-byte sig, PEM pubkey). Raised to fit the
# largest post-quantum signer, ML-DSA-87 (doc/20): sig 4627 B -> ~6172 b64, pubkey 2592 B -> ~3456 b64.
# NOT a malleability guard: the cap bounds size only. Post-fork signature uniqueness comes from the
# canonical-encoding check in SignerFactory.verify_tx_signature plus the content-txid dedup.
# Post-fork an over-cap field is rejected; pre-fork blocks keep the frozen truncation.
MAX_TX_SIGNATURE_LEN = 8192
MAX_TX_PUBKEY_LEN = 4096

# doc/41 post-fork coinbase bounds. The coinbase is PoW-authorized (no signature) and pays no fee, so its
# wire slots are free, unauthenticated miner data — and the mining-header slots are hashed into the consensus
# block hash under a u8 length prefix (bismuth_serialize._v2_tx_bytes). Bound them at validation so a
# malformed/oversized coinbase is rejected cleanly rather than (a) overflowing that u8 prefix (nonce /
# fork-signal commitment) or (b) ballooning the fee-free operation/openfield into an unbounded block-size DoS
# (a valid block's coinbase free-fields are not covered by the PoW, so anyone can re-pad and rebroadcast it).
# Honest coinbases are tiny — nonce ~16 B, commitment ~70 B, operation/openfield empty — so these never bite
# a legitimate block; they only cap abuse. u8-safe slot cap = 255; free-form fields kept generous but bounded.
COINBASE_MINING_SLOT_MAX = 255      # nonce slot (tx[4]) + commitment slot (tx[5]): must fit the u8 length prefix
COINBASE_FREEFIELD_MAX = 4096       # coinbase operation (tx[6]) + openfield (tx[7]): generous, DoS-bounded

# Wallet & key management was lifted into wallet_helpers; re-bind here so the historical
# `essentials.sign_rsa` / `essentials.keys_load` / `from essentials import ...` call sites keep working.
sign_rsa = wallet_helpers.sign_rsa
keys_check = wallet_helpers.keys_check
keys_save = wallet_helpers.keys_save
keys_load = wallet_helpers.keys_load
keys_unlock = wallet_helpers.keys_unlock
keys_load_new = wallet_helpers.keys_load_new

__version__ = "0.0.7"

"""
0.0.7 : decrease checkpoint limit to 30 blocks at 1450000 (meaning max 59 blocks rollback)
"""

# Constants to avoid recreating Decimal objects
DECIMAL_ZERO = Decimal(0)
DECIMAL_ONE = Decimal(1)
DECIMAL_TEN = Decimal(10)
DECIMAL_HUNDRED_THOUSAND = Decimal(100000)
BASE_FEE = Decimal("0.01")

# Regex cache for replace_regex function
_regex_cache = {}

"""
For temp. code compatibility, dup code moved to polysign module
"""


@lru_cache(maxsize=1024)
def address_validate(address: str, post_fork: bool = False) -> bool:
    return SignerFactory.address_is_valid(address, post_fork)


@lru_cache(maxsize=1024)
def address_is_rsa(address: str) -> bool:
    return SignerFactory.address_is_rsa(address)


"""
End compatibility
"""


def format_raw_tx(raw: list, fork_height=None) -> dict:
    # txid (doc/18 §A.1): post-hf2 the canonical id is the content-hash txid — blake2b-256 of the
    # same frozen pre-image consensus signs (timestamp/address/recipient/amount/operation/openfield).
    # Reproduce it from the stored row, but using the CANONICAL '%.8f' amount string the signature was
    # computed over — NOT the stored representation, which is integer units in the post-fork block store
    # (amounts.ledger_value normalises both storage modes back to the signed Decimal). Pre-fork rows (or
    # callers without a fork_height) keep the legacy signature[:56] slice, byte-for-byte unchanged.
    import fork as _fork      # lazy: fork imports block_store; keep essentials' import graph unchanged
    if _fork.is_post_fork(fork_height, raw[0]):
        # Stage 2 (doc/29): the canonical post-fork txid is over the BINARY pre-image (integer units +
        # centisecond timestamp), not the legacy '%.8f'/'%.2f' string buffer. tx_id_v2_s normalises the
        # canonical decimal strings to ints, so it is storage-mode agnostic and matches what consensus signs.
        _amount_str = '%.8f' % amounts.ledger_value(raw[4])
        txid = bismuth_serialize.tx_id_v2_s(str(raw[1]), str(raw[2]), str(raw[3]),
                                            _amount_str, str(raw[10]), str(raw[11]))
    else:
        txid = raw[5][:56]
    # Pre-size dictionary with all keys for better performance
    transaction = {
        'block_height': raw[0],
        'timestamp': raw[1],
        'address': raw[2],
        'recipient': raw[3],
        # display-edge (doc/05): display_amount returns a FLOAT in integer-storage mode,
        # matching the legacy NUMERIC-coerced float output. This is load-bearing: blocktojsondiffs
        # classifies txs with `reward == 0`, so a string '0.00000000' (what from_units returns) would
        # be `!= 0` and misclassify every normal tx as a mining tx.
        # HARDFORK: once consensus signs/hashes native integers, amounts are integer
        # end-to-end and this reconstruction disappears.
        'amount': amounts.display_amount(raw[4]),
        'signature': raw[5],
        'txid': txid,
        'block_hash': raw[7],
        'fee': amounts.display_amount(raw[8]),
        'reward': amounts.display_amount(raw[9]),
        'operation': raw[10],
        'openfield': raw[11]
    }

    # Only try base64 decode if it looks like base64
    if isinstance(raw[6], str) and len(raw[6]) > 0:
        try:
            transaction['pubkey'] = base64.b64decode(raw[6]).decode('utf-8')
        except:
            transaction['pubkey'] = raw[6]  # support new pubkey schemes
    else:
        transaction['pubkey'] = raw[6]

    return transaction


def percentage(percent, whole):
    return Decimal(percent) * Decimal(whole) / 100


def replace_regex(string: str, replace: str) -> str:
    # Cache compiled regex patterns for performance
    if replace not in _regex_cache:
        _regex_cache[replace] = re.compile(r'^{}'.format(re.escape(replace)))
    return _regex_cache[replace].sub("", string)


def download_file(url: str, filename: str) -> None:
    """Download a file from URL to filename

    :param url: URL to download file from
    :param filename: Filename to save downloaded data as

    returns `filename`
    """
    try:
        r = requests.get(url, stream=True)
        total_size = int(r.headers.get('content-length', 0)) / 1024

        with open(filename, 'wb') as fp:
            downloaded = 0
            last_percent = 0

            # Use larger chunks for better I/O performance
            for chunk in r.iter_content(chunk_size=8192):
                if chunk:
                    fp.write(chunk)
                    downloaded += len(chunk) / 1024

                    if total_size > 0:
                        percent = int(100 * (downloaded / total_size))
                        if percent > last_percent and percent % 10 == 0:
                            print(f"Downloaded {percent} %")
                            last_percent = percent

            print("Downloaded 100 %")
    except:
        raise


def most_common(lst: list):
    """Used by consensus - optimized with Counter"""
    if not lst:
        return None
    return Counter(lst).most_common(1)[0][0]


def most_common_dict(a_dict: dict):
    """Returns the most common value (mode) from a dict. Used by consensus.

    Must NOT be max(): the consensus height is the majority-agreed tip, so a single
    peer reporting an inflated height cannot hijack it.
    """
    if not a_dict:
        raise ValueError("most_common_dict on empty dict")
    return Counter(a_dict.values()).most_common(1)[0][0]


def percentage_in(individual, whole):
    return (float(list(whole).count(individual) / float(len(whole)))) * 100


def round_down(number, order):
    return int(math.floor(number / order)) * order


def checkpoint_set(node):
    # Max rollback depth. Configurable (config.toml: rollback_depth, default 30) so an operator whose
    # node is stuck on a minority fork deeper than the checkpoint can deepen it to rejoin the longest
    # chain. Default 30 preserves historical behavior (max ~59-block rollback). See doc/14.
    limit = getattr(node, "rollback_depth", 30)
    if node.last_block < 1450000:
        limit = 1000
    checkpoint = round_down(node.last_block, limit) - limit
    if checkpoint != node.checkpoint:
        node.checkpoint = checkpoint
        node.logger.app_log.warning(f"Checkpoint set to {node.checkpoint}")


def rollback_allowed(node, target_height) -> bool:
    """
    Decide whether the node may roll its chain tip back to `target_height`.

    - Shallow rollbacks (target at or above node.checkpoint) are always allowed: the normal small
      reorgs, bounded by the usual ~rollback_depth window.
    - Deeper rollbacks (below the checkpoint) AUTO-RECOVER (default on): instead of the old rigid refusal
      that stranded an honestly-forked node and needed a manual re-bootstrap, the node rolls back as deep
      as needed to rejoin the chain that PROVEN peers agree on. Safe because it requires a supermajority
      of enough peers INCLUDING reputable ones (positive reputation = have delivered valid PoW blocks), so
      a fresh sybil flood can't force a deep reorg — and the deep chain's blocks are PoW-validated on
      ingest regardless, so an attacker still needs real 51% work. See doc/14.
    """
    if target_height <= ledger_checkpoint.floor(node):      # the block at target_height would go: never that one
        return False
    if target_height >= node.checkpoint:
        return True
    if not getattr(node, "rollback_consensus", True):   # auto-recovery ON by default
        return False
    peers = getattr(node, "peers", None)
    if peers is None:
        return False
    enough_peers = peers.consensus_size >= getattr(node, "rollback_consensus_min_peers", 3)
    strong_majority = (peers.consensus_percentage or 0) >= getattr(node, "rollback_consensus_threshold", 75)
    # require PROVEN peers too, so a fresh sybil flood (no valid blocks delivered) can't force a deep reorg
    enough_reputable = getattr(peers, "reputable_count", 0) >= getattr(node, "rollback_consensus_min_reputable", 1)
    return enough_peers and strong_majority and enough_reputable


# === coinbase maturity (doc/42) — hf2 consensus, gated by the CALLER on fork_height ================
# A coinbase REWARD is not spendable until it is `maturity` blocks deep (BTC-style maturity in an ACCOUNT
# model: a height-aware spendable-balance carve-out, not an output lock). Protects recipients of a
# freshly-spent reward from a reorg that unwinds it. PER-NETWORK consensus constant (like REGNET_DIFF / the
# fork windows) — deliberately NOT node.rollback_depth (a per-node config + a soft bound rollback_consensus
# can exceed). Mainnet/testnet 100 (~1.7h at ~1-min blocks; clear of the 30 normal-reorg bound and of deep
# recovery). Regnet uses a tiny value so short test chains can still mine-then-spend. Tune mainnet ONLY
# before hf2 activation.
COINBASE_MATURITY = 100
COINBASE_MATURITY_REGNET = 2


def coinbase_maturity(is_regnet: bool) -> int:
    """The per-network coinbase maturity depth (doc/42)."""
    return COINBASE_MATURITY_REGNET if is_regnet else COINBASE_MATURITY


def immature_coinbase(address, validate_height, store, maturity, app_log=None):
    """doc/42: the Decimal sum of coinbase REWARD credited to `address` in blocks not yet `maturity` deep at
    `validate_height` (block_height > validate_height - maturity) — the portion of the balance that is NOT
    yet spendable. Reads the ledger's address index backwards from the tip, so it only touches the recent
    window. Callers gate on post-fork; this does not itself check the fork height."""
    store = block_store.as_ledger(store)
    cutoff = int(validate_height) - int(maturity)
    return amounts.to_decimal(store.reward_units_since(address, cutoff))


FREE_OPERATION_BYTES = 30      # post-fork: `operation` bytes above the legacy field size are charged like openfield
FREE_WITNESS_BYTES = 2048      # post-fork: so are signature + public key bytes above this (RSA-4096 has 1752)


def witness_bytes(signature, public_key) -> int:
    """Size of the signature and public-key fields as sent, for ``fee_calculate``."""
    return len(str(signature).encode("utf-8", "surrogatepass")) + len(
        str(public_key).encode("utf-8", "surrogatepass"))


def fee_calculate(openfield: str, operation: str = '', block: int = 0,
                  base_fee=None, fork_height=None, witness: int = 0) -> Decimal:
    # base_fee: the post-fork DYNAMIC base fee (fee_dynamics); None -> the static BASE_FEE (pre-fork, and
    # any caller that doesn't supply it). ``block`` is the height the tx is mined INTO; with ``fork_height``
    # it selects the size charge. Consensus: pre-fork the openfield is charged per CHARACTER and `operation`
    # (capped at 30 chars there) is free. Post-fork both are uncapped, so both are charged, in UTF-8 BYTES:
    # the whole openfield, the operation bytes above FREE_OPERATION_BYTES and the ``witness`` bytes
    # (witness_bytes of the tx) above FREE_WITNESS_BYTES.
    base = BASE_FEE if base_fee is None else Decimal(base_fee)
    if fork.is_post_fork(fork_height, block):
        size = (len(openfield.encode("utf-8", "surrogatepass"))
                + max(0, len(operation.encode("utf-8", "surrogatepass")) - FREE_OPERATION_BYTES)
                + max(0, witness - FREE_WITNESS_BYTES))
    else:
        size = len(openfield)
    fee = base + (Decimal(size) / DECIMAL_HUNDRED_THOUSAND)

    # Check operation first (faster than string.startswith)
    if operation == "token:issue":
        fee += DECIMAL_TEN
    elif openfield.startswith("alias="):  # Only check if needed
        fee += DECIMAL_ONE

    return quantize_eight(fee)


# The post-fork dynamic-fee congestion signal (per-block WEIGHT) is read from the ledger
# (block_store.BlockStore.recent_block_weights).


def is_sequence(arg) -> bool:
    """True for list/tuple-like containers; False for str/bytes and mappings. (The old
    ``not strip and getitem or iter`` precedence bug returned True for str and dict.)"""
    if isinstance(arg, (str, bytes, bytearray, dict)) or hasattr(arg, "strip") or hasattr(arg, "keys"):
        return False
    return hasattr(arg, "__getitem__") and hasattr(arg, "__iter__")