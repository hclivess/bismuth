"""Minimal RSA wallet key generation / loading for Bismuth.

A Bismuth wallet is a 4096-bit RSA key pair; the *address* is the SHA-224 hex
digest of the PEM-exported public key. :func:`generate` creates a fresh pair (loading
an existing ``wallet.der`` lives in ``wallet_helpers.keys_load_new``). These derivations are consensus-relevant (the address must match what
signatures are checked against), so the byte forms here are kept exactly as-is.
"""
import hashlib
from Cryptodome.PublicKey import RSA


def generate() -> tuple:
    """Generate a fresh 4096-bit RSA wallet.

    Returns:
        tuple: ``(private_key_readable, public_key_readable, address)`` where the
        readable keys are PEM strings and ``address`` is the SHA-224 hex digest
        of the public key.
    """
    # generate key pair and an address
    key = RSA.generate(4096)

    private_key_readable = key.exportKey().decode("utf-8")
    public_key_readable = key.publickey().exportKey().decode("utf-8")
    address = hashlib.sha224(public_key_readable.encode("utf-8")).hexdigest()  # hashed public key
    return private_key_readable, public_key_readable, address
