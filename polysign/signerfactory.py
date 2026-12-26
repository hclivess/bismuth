"""Factory and dispatch helpers for Bismuth's pluggable signature schemes.

Maps signer *types* (:class:`~polysign.signer.SignerType`) and on-the-wire
*addresses* to the concrete :class:`~polysign.signer.Signer` subclass that
handles them, and exposes convenience constructors (from a private key, a seed,
or full info) plus address validation / signature verification entry points
used across the node.

Only the RSA signer (Bismuth mainnet) is imported eagerly; every other scheme
is loaded on first use via :func:`_load_signer`, so an RSA-only wallet or miner
does not need the other crypto packages. A node needs all of them, because a
block may carry any scheme: it calls :func:`require_all_signers` at startup.
"""

import re
from base64 import b64decode, b64encode
from hashlib import sha256
from os import urandom
from typing import Type, Union

import base58

import bismuth_serialize
from polysign.signer import Signer, SignerType, SignerSubType
from polysign.signer_rsa import SignerRSA  # RSA = Bismuth mainnet scheme; depends only on pycryptodomex

# The non-RSA signers (each needs its own crypto package), imported on first use.
_LAZY_SIGNERS = {
    "SignerECDSA": ("polysign.signer_ecdsa", "SignerECDSA"),
    "SignerED25519": ("polysign.signer_ed25519", "SignerED25519"),
    "SignerMLDSA": ("polysign.signer_mldsa", "SignerMLDSA"),       # ML-DSA-65 post-quantum (doc/20), back-compat name
    "SignerMLDSA44": ("polysign.signer_mldsa", "SignerMLDSA44"),   # ML-DSA-44 / NIST Cat 2 (doc/20)
    "SignerMLDSA65": ("polysign.signer_mldsa", "SignerMLDSA65"),   # ML-DSA-65 / NIST Cat 3 (doc/20)
    "SignerMLDSA87": ("polysign.signer_mldsa", "SignerMLDSA87"),   # ML-DSA-87 / NIST Cat 5 (doc/20)
    "SignerSECP256R1": ("polysign.signer_secp256r1", "SignerSECP256R1"),   # P-256 / secp256r1 ECDSA
    "SignerMultisig": ("polysign.signer_multisig", "SignerMultisig"),      # native M-of-N (doc/23 §2, hf2)
}
_signer_cache = {}


def _load_signer(name):
    """Import and cache a non-RSA signer class on first use."""
    if name not in _signer_cache:
        module_name, attr = _LAZY_SIGNERS[name]
        module = __import__(module_name, fromlist=[attr])
        _signer_cache[name] = getattr(module, attr)
    return _signer_cache[name]


def require_all_signers():
    """Import every signature scheme; raises ImportError naming those that cannot be. A node that cannot
    verify one of them would refuse a valid block and leave the chain."""
    missing = []
    for name in _LAZY_SIGNERS:
        try:
            _load_signer(name)
        except Exception as e:
            missing.append("%s (%s)" % (name, e))
    if missing:
        raise ImportError("signature schemes unavailable: " + "; ".join(missing))


# Which scheme an address belongs to is decided by these tables and the address alone, never by which
# packages are installed. They repeat the signers' own ``_address_versions`` (tests/test_review4_signing.py).
_ED25519_VERSIONS = (b"\x03\xb8\x6c\xf3",)
_ECDSA_VERSIONS = (b"\x4f\x54\x5b",)
_MULTISIG_VERSIONS = (b"\x4f\x54\xc8", b"\x01\x46\xeb\xa5")
_VERSIONED = {
    b"\x06\x4d\x44\x32": "SignerMLDSA44", b"\x14\x4d\x44\x32": "SignerMLDSA44",
    b"\x06\x4d\x44\x53": "SignerMLDSA65", b"\x14\x4d\x44\x53": "SignerMLDSA65",
    b"\x06\x4d\x44\x38": "SignerMLDSA87", b"\x14\x4d\x44\x38": "SignerMLDSA87",
    b"\x06\x52\x31\x00": "SignerSECP256R1", b"\x14\x52\x31\x00": "SignerSECP256R1"}
_CHECKSUM = 4


def _is_base58check(address, versions, payload, double_sha):
    """Is ``address`` the canonical base58 form of version + ``payload`` bytes + a matching checksum?"""
    raw = base58.b58decode(address)
    body, check = raw[:-_CHECKSUM], raw[-_CHECKSUM:]
    digest = sha256(body).digest()
    if double_sha:
        digest = sha256(digest).digest()
    return (base58.b58encode(raw).decode("ascii") == address and digest[:_CHECKSUM] == check
            and any(body.startswith(v) and len(body) == len(v) + payload for v in versions))


def is_canonical_b64(text):
    """Is ``text`` the one base64 spelling of its bytes? The decoders ignore junk and spare bits, so one
    signature has many spellings that all verify."""
    try:
        return b64encode(b64decode(text, validate=True)).decode("ascii") == text
    except ValueError:
        return False


RE_RSA_ADDRESS = re.compile(r"^[abcdef0123456789]{56}$")
# Improve ECDSA/ED25519 by Bizzzy
RE_ECDSA_ADDRESS = re.compile(r"^Bis1[123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz]{28,52}$")
# Native M-of-N multisig (doc/23 §2): the MULTISIG address versions base58-encode to a fixed prefix —
# mainnet 'Bism', testnet 'mBis' — distinct from regular ECDSA 'Bis1', so routing never collides.
RE_MULTISIG_ADDRESS = re.compile(r"^(Bism|mBis)[123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz]{28,56}$")


def signer_for_type(signer_type: SignerType) -> Union[Type[Signer], None]:
    """Returns the class matching a signer type."""
    if signer_type == SignerType.RSA:
        return SignerRSA
    optional = {SignerType.ED25519: "SignerED25519", SignerType.ECDSA: "SignerECDSA",
                SignerType.MLDSA: "SignerMLDSA",   # ML-DSA-65 post-quantum (doc/20); == SignerType.MLDSA65
                SignerType.MLDSA44: "SignerMLDSA44",   # ML-DSA-44 / NIST Cat 2 (doc/20)
                SignerType.MLDSA87: "SignerMLDSA87",   # ML-DSA-87 / NIST Cat 5 (doc/20)
                SignerType.SECP256R1: "SignerSECP256R1"}   # P-256 / secp256r1 ECDSA
    name = optional.get(signer_type)
    return _load_signer(name) if name else None


class SignerFactory:
    """Create signers and dispatch verification by signer type or address."""

    @classmethod
    def from_private_key(cls, private_key: Union[bytes, str], signer_type: SignerType=SignerType.RSA,
                         subtype: SignerSubType=SignerSubType.MAINNET_REGULAR) -> Signer:
        """Detect the type of the key, creates and return the matching signer"""
        # TODO: detect by private_key
        signer_class = signer_for_type(signer_type)
        if signer_class is None:
            raise ValueError("Unsupported Key type")
        signer = signer_class()
        signer.from_private_key(private_key, subtype=subtype)
        return signer

    @classmethod
    def versioned_signer_name(cls, address: str):
        """The signer class name for an address of the ML-DSA / secp256r1 families, else None. Their leading
        characters can collide (ML-DSA-44 and -87 both render "KALo…"), so the DECODED 4-byte version decides."""
        try:
            raw = base58.b58decode(address)
        except Exception:
            return None
        return _VERSIONED.get(bytes(raw[:4])) if len(raw) >= 8 else None

    @classmethod
    def address_to_signer(cls, address: str) -> Type[Signer]:
        """Return the signer class matching an address (by its textual format / version prefix)."""
        if RE_RSA_ADDRESS.match(address):
            return SignerRSA
        elif RE_MULTISIG_ADDRESS.match(address):
            return _load_signer("SignerMultisig")
        elif RE_ECDSA_ADDRESS.match(address):
            if len(address) > 50:
                return _load_signer("SignerED25519")
            else:
                return _load_signer("SignerECDSA")
        name = cls.versioned_signer_name(address)   # ML-DSA / secp256r1 (post-quantum / NIST families, doc/20)
        if name is not None:
            return _load_signer(name)
        raise ValueError("Unsupported Address type")

    @classmethod
    def address_is_multisig(cls, address: str) -> bool:
        """True iff ``address`` is a native M-of-N multisig address (doc/23 §2). Used by the digester to
        fork-gate multisig SENDERS to post-hf2 (an upgraded node must not accept what a pre-fork node
        would reject). Cheap textual check — the verifier re-derives the address from the redeem anyway."""
        return RE_MULTISIG_ADDRESS.match(address) is not None

    @classmethod
    def address_is_post_fork_sender_type(cls, address: str) -> bool:
        """True iff `address` is a base-layer sender type only a POST-hf2 node understands — native multisig
        (doc/23) OR the ML-DSA / secp256r1 families (doc/20). The digester fork-gates these SENDERS to
        post-activation so an upgraded node never accepts a spend a pre-fork node would reject (chain-split
        safety). Receiving INTO such an address is always fine (it's just an address)."""
        return RE_MULTISIG_ADDRESS.match(address) is not None or cls.versioned_signer_name(address) is not None

    @classmethod
    def address_is_valid(cls, address: str, post_fork: bool = False) -> bool:
        """Is this an address of a supported scheme? From hf2 on (``post_fork``) the version, the length and
        the checksum must all be right. Before it only the textual form is checked."""
        if post_fork:
            return cls._address_is_exact(address)
        if RE_RSA_ADDRESS.match(address):
            # RSA, 56 hex
            return True
        elif RE_MULTISIG_ADDRESS.match(address):
            # native M-of-N multisig (doc/23 §2), ~37 chars — a valid sender (post-fork) and recipient
            return True
        elif RE_ECDSA_ADDRESS.match(address):
            if 50 < len(address) < 60:
                # ED25519, around 54
                return True
            if 30 < len(address) < 50:
                # ecdsa, around 37
                return True
        return cls.versioned_signer_name(address) is not None   # ML-DSA (44/65/87) / secp256r1 (doc/20)

    @classmethod
    def _address_is_exact(cls, address: str) -> bool:
        if RE_RSA_ADDRESS.fullmatch(address):
            return True   # sha224 of the public key: no checksum to verify
        try:
            return (_is_base58check(address, _ECDSA_VERSIONS, 20, True)
                    or _is_base58check(address, _MULTISIG_VERSIONS, 20, True)
                    or _is_base58check(address, _ED25519_VERSIONS, 32, False)
                    or _is_base58check(address, _VERSIONED, 32, False))
        except Exception:
            return False   # not base58

    @classmethod
    def address_is_rsa(cls, address: str) -> bool:
        """Returns whether the given address is a legacy RSA one"""
        return RE_RSA_ADDRESS.match(address) is not None

    @classmethod
    def from_seed(cls, seed: str='', signer_type: SignerType=SignerType.RSA,
                  subtype: SignerSubType=SignerSubType.MAINNET_REGULAR) -> Signer:
        """Create a signer of the given type from a seed (random if ``seed`` is empty)."""
        if seed == '':
            seed = urandom(32).hex()
        signer_class = signer_for_type(signer_type)
        if signer_class is None:
            raise ValueError("Unsupported Key type")
        signer = signer_class()
        signer.from_seed(seed, subtype)
        return signer

    @classmethod
    def verify_bis_signature(cls, signature: str, public_key: str, buffer: bytes, address: str, ) -> None:
        """Verify signature from bismuth tx network format"""
        # Find the right signer class
        verifier = cls.address_to_signer(address)
        # let it do the job
        verifier.verify_bis_signature(signature, public_key, buffer, address)

    @classmethod
    def verify_bis_signature_raw(cls, signature: bytes, public_key: bytes, buffer: bytes, address: str, ) -> None:
        """Verify signature from decoded - bin - sig and pubkey"""
        verifier = cls.address_to_signer(address)
        verifier.verify_bis_signature_raw(signature, public_key, buffer, address)

    @classmethod
    def is_single_sig_ecdsa(cls, address: str) -> bool:
        """True iff ``address`` is a regular (non-multisig) secp256k1 ECDSA address — the ONLY scheme that
        uses the post-hf2 Ethereum-shape path (recoverable sig over the txid, public key dropped, ecrecover).
        ED25519 (Bis1 with len > 50), RSA (56 hex) and native multisig (Bism/mBis) are excluded."""
        return bool(RE_ECDSA_ADDRESS.match(address)) and len(address) <= 50

    @classmethod
    def is_single_sig_ed25519(cls, address: str) -> bool:
        """True iff `address` is an ED25519 address (Bis1... with len > 50 — distinct from the shorter
        secp256k1 ECDSA addresses). Post-hf2 these DROP the public key (it is embedded in the address and
        recovered via SignerED25519.public_key_from_address), the stateless analogue of secp256k1 ecrecover."""
        return bool(RE_ECDSA_ADDRESS.match(address)) and len(address) > 50

    @classmethod
    def verify_tx_signature(cls, post_fork: bool, timestamp, address, recipient, amount,
                            operation, openfield, signature, public_key, registry=None,
                            is_coinbase=False) -> None:
        """The one tx-signature verification, used by the digester and the mempool.

        From hf2 on every signature signs the 32-byte content txid and is accepted in one spelling only.
        Single-sig secp256k1 (recoverable signature) and ED25519 (key embedded in the address) carry an
        empty public key; the other schemes may leave it empty to refer to their registered key (doc/40).
        Before hf2 the signature is over ``signature_buffer`` with the explicit public key."""
        if post_fork and is_coinbase:
            # hf2 coinbase (doc/29 §2.C + doc/41): the mining-reward tx is NEVER signature-verified.
            # Authorization = PoW (binds address+nonce+blockhash, miner.py) + the reward FORMULA (the node
            # recomputes amount+fees, digest.py — never trusts a wire amount). doc/41 repurposes the freed
            # signature/public_key slots as the MINING HEADER (slot[4]=PoW nonce, slot[5]=the miner's
            # commitment, today the "hf2" readiness marker or empty), so they are NO LONGER required empty
            # (the nonce is PoW-checked; both slots are length-bounded in digest_tx.py). They are opaque
            # here; we only keep the coinbase canonical (must come BEFORE the single-sig /
            # pubkey-by-reference branches so the header is never mistaken for a key/signature).
            if str(recipient) != str(address):
                # the reward is credited to the miner address (PoW-bound); a coinbase paying elsewhere is
                # malformed. (Defense-in-depth: harmless today since the reward credits the address, but a
                # clean reject keeps the coinbase canonical.)
                raise ValueError("post-fork coinbase recipient must equal the miner address")
            return
        message = bismuth_serialize.signing_message(post_fork, timestamp, address, recipient, amount, operation,
                                                    openfield)
        if not post_fork:
            cls.verify_bis_signature(signature, public_key, message, address)
            return
        public_key = "" if public_key is None else public_key
        if cls.is_single_sig_ecdsa(address):
            if public_key != "":
                raise ValueError("post-fork single-sig secp256k1 tx must carry an empty public key")
            if signature != signature.lower() or len(signature) != 130:
                raise ValueError("post-fork signature is not canonically encoded")
            _load_signer("SignerECDSA").verify_bis_signature_recovered(signature, message.hex(), address)
            return
        if not is_canonical_b64(signature):
            raise ValueError("post-fork signature is not canonically encoded")
        if cls.is_single_sig_ed25519(address):
            if public_key != "":
                raise ValueError("post-fork single-sig ED25519 tx must carry an empty public key")
            ed = _load_signer("SignerED25519")
            ed.verify_bis_signature_raw(b64decode(signature), ed.public_key_from_address(address), message, address)
            return
        if public_key == "":
            # The registry holds only keys registered in PRIOR confirmed blocks (no intra-block reference). The
            # signer rebuilds the address from the key, so a wrong one can never match.
            if registry is None:
                raise ValueError("pubkey-by-reference tx but no registry available")
            resolved = registry.get(address)
            if resolved is None:
                raise ValueError("referencing unregistered address is invalid")
            public_key = resolved.decode("utf-8") if isinstance(resolved, (bytes, bytearray)) else resolved
        elif not is_canonical_b64(public_key):
            raise ValueError("post-fork public key is not canonically encoded")
        cls.verify_bis_signature(signature, public_key, message, address)
