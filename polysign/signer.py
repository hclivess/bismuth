"""
Abstract and Factory class to handle various Bismuth signature and addresses schemes
"""

import json

from abc import ABC, abstractmethod
from enum import Enum
from hashlib import sha256
from typing import Union

from Cryptodome.Hash import RIPEMD160


def hash160(data: bytes) -> bytes:
    """RIPEMD160(SHA256(data)), the address identifier. Not hashlib's: OpenSSL 3 without its legacy provider has none."""
    return RIPEMD160.new(sha256(data).digest()).digest()


class SignerType(Enum):
    """
    Possible signing schemes
    """
    NONE = 0
    RSA = 1
    ECDSA = 2
    ED25519 = 3
    MLDSA = 4   # ML-DSA-65 (FIPS 204 / Dilithium3, NIST Cat 3) post-quantum signer (doc/20); == MLDSA65
    MLDSA44 = 5   # ML-DSA-44 (FIPS 204 / Dilithium2, NIST Cat 2) post-quantum signer (doc/20)
    MLDSA87 = 6   # ML-DSA-87 (FIPS 204 / Dilithium5, NIST Cat 5) post-quantum signer (doc/20)
    SECP256R1 = 7   # P-256 / secp256r1 (NIST prime256v1) ECDSA — passkeys / hardware secure-elements

    # ML-DSA-65 keeps the original `MLDSA = 4` value for back-compat; MLDSA65 is the explicit alias.
    MLDSA65 = 4


class SignerSubType(Enum):
    """
    Possible addresses subtype
    """
    NONE = 0
    MAINNET_REGULAR = 1
    MAINNET_MULTISIG = 2
    TESTNET_REGULAR = 3
    TESTNET_MULTISIG = 4


class Signer(ABC):

    # Slots allow to spare ram when there can be several instances
    __slot__ = ('_private_key', '_public_key', '_address', '_type', '_subtype', '_compressed', 'verbose')

    _address_versions = {SignerSubType.MAINNET_REGULAR: b'\x00'}

    def __init__(self, private_key: Union[bytes, str]=b'', public_key: Union[bytes, str]=b'', address: str='',
                 compressed: bool=True, subtype: SignerSubType=SignerSubType.MAINNET_REGULAR):
        self._private_key = private_key
        self._public_key = public_key
        self._address = address
        self._type = SignerType.NONE
        self._subtype = subtype
        self.verbose = False
        self._compressed = compressed

    @property
    def compressed(self):
        return self._compressed

    @property
    def type(self):
        """Name of the signer instance"""
        return self._type.name

    @abstractmethod
    def from_private_key(self, private_key: Union[bytes, str], subtype: SignerSubType=SignerSubType.MAINNET_REGULAR):
        pass

    @abstractmethod
    def from_full_info(self, private_key: Union[bytes, str], public_key: Union[bytes, str]=b'', address: str='',
                       subtype: SignerSubType = SignerSubType.MAINNET_REGULAR, verify: bool=True):
        pass

    @abstractmethod
    def from_seed(self, seed: str='', subtype: SignerSubType=SignerSubType.MAINNET_REGULAR):
        """Use seed == '' to generate a random key"""
        pass

    @classmethod
    @abstractmethod
    def public_key_to_address(cls, public_key: Union[bytes, str],
                              subtype: SignerSubType=SignerSubType.MAINNET_REGULAR) -> str:
        """Reconstruct an address from the public key"""
        pass

    @classmethod
    def address_version_for_subtype(cls, subtype: SignerSubType) -> bytes:
        # Specific one if exists, else mainnet regular, else \x00
        return cls._address_versions.get(subtype, cls._address_versions.get(subtype.MAINNET_REGULAR, b'\x00'))

    @classmethod
    def subtype_for_address(cls, address: str,
                            default: SignerSubType = SignerSubType.MAINNET_REGULAR) -> SignerSubType:
        """Reverse of ``address_version_for_subtype``: recover the subtype (mainnet/testnet/…) from an
        address by matching its leading version bytes against this signer's ``_address_versions``. Used
        when rebuilding an address from a pubkey to VERIFY it — the rebuild must use the SAME network
        subtype the address was minted with, or a testnet address would never match a mainnet rebuild.
        Falls back to ``default`` for an unknown/undecodable prefix (preserving the old mainnet default)."""
        try:
            import base58
            decoded = base58.b58decode(address)
        except Exception:
            return default
        # longest version prefix first, so a more specific match wins over any prefix overlap
        for subtype, version in sorted(cls._address_versions.items(),
                                       key=lambda kv: len(kv[1]), reverse=True):
            if version and decoded[:len(version)] == version:
                return subtype
        return default

    @classmethod
    @abstractmethod
    def verify_signature(cls, signature: Union[bytes, str], public_key: Union[bytes, str], buffer: bytes,
                         address: str=''):
        """Verify signature from raw signature & pubkey. Address may be used to determine the sig type"""
        pass

    @classmethod
    @abstractmethod
    def verify_bis_signature(cls, signature: str, public_key: str, buffer: bytes, address: str='') -> None:
        """Verify signature from bismuth tx network format
        pubkey is b64 encoded twice - ecdsa and ed25519 are b64 encoded)"""
        pass

    @classmethod
    def verify_bis_signature_raw(cls, signature: bytes, public_key: bytes, buffer: bytes, address: str='') -> None:
        """Verify signature from decoded (raw bytes) signature and pubkey. Raises ValueError if invalid.
        Every concrete signer overrides this; the base raises rather than silently "passing" (a verify
        that only printed would accept anything if a signer ever forgot to override it)."""
        raise NotImplementedError("%s.verify_bis_signature_raw not implemented" % cls.__name__)

    @abstractmethod
    def sign_buffer_raw(self, buffer: bytes) -> bytes:
        """Sign a buffer, sends a raw bytes array"""
        pass

    @abstractmethod
    def sign_buffer_for_bis(self, buffer: bytes) -> str:
        """Sign a buffer, sends under the format expected by bismuth network format"""
        pass

    def to_dict(self):
        """Returns core properties as dict, compact bin form"""
        info = {'address': self._address, 'private_key': self._private_key, 'public_key': self._public_key,
                'compressed': self._compressed, 'type': self._type.name, 'sub_type': self._subtype.name}
        return info

    def to_json(self):
        """Returns a json string, with bin items as hex strings"""
        info = self.to_dict()
        info['private_key'] = info['private_key'].hex()
        info['public_key'] = info['public_key'].hex()
        return json.dumps(info)
