"""
Signing and addresses from hf2 on: one message (the content txid), one spelling, exact addresses, and address
routing that does not depend on which crypto packages are installed.

Run with: python3 -m pytest tests/test_review4_signing.py -v
"""
import base64
import types
from decimal import Decimal

import base58
import pytest
from Cryptodome.PublicKey import RSA

import bismuth_serialize
import essentials
import hd_wallet
import multisig_wallet
import node_init
import wallet_helpers
from polysign import signerfactory
from polysign.signer import SignerType
from polysign.signer_rsa import SignerRSA
from polysign.signerfactory import SignerFactory

FIELDS = ("1718000000.00", "2.00000000", "op", "data")
TYPES = [SignerType.RSA, SignerType.ECDSA, SignerType.ED25519, SignerType.MLDSA44, SignerType.MLDSA65,
         SignerType.MLDSA87, SignerType.SECP256R1]


@pytest.fixture(scope="module")
def signers():
    out = {t: SignerFactory.from_seed("a" * 64, signer_type=t) for t in TYPES if t != SignerType.RSA}
    out[SignerType.RSA] = SignerFactory.from_private_key(RSA.generate(1024).exportKey().decode(), SignerType.RSA)
    return out


def _address(signer):
    return signer._address if isinstance(signer, SignerRSA) else signer.address()


def _sign(signer, post_fork):
    if isinstance(signer, SignerRSA):
        key = RSA.import_key(signer._private_key)
        return wallet_helpers.sign_rsa(FIELDS[0], signer._address, "b" * 56, *FIELDS[1:], key,
                                       base64.b64encode(signer._public_key.encode()), post_fork)
    return hd_wallet.sign_transaction(signer, FIELDS[0], signer.address(), "b" * 56, *FIELDS[1:], post_fork=post_fork)


def _verify(post_fork, tx, **kw):
    SignerFactory.verify_tx_signature(post_fork, *tx[:4], *tx[6:], *tx[4:6], **kw)


@pytest.mark.parametrize("kind", TYPES, ids=lambda t: t.name)
def test_a_signature_is_valid_on_one_side_of_the_fork_only(signers, kind):
    for era in (False, True):
        tx = _sign(signers[kind], era)
        _verify(era, tx)
        with pytest.raises(Exception):
            _verify(not era, tx)


@pytest.mark.parametrize("kind", TYPES, ids=lambda t: t.name)
def test_every_field_is_signed(signers, kind):
    tx = _sign(signers[kind], True)
    for i, other in ((0, "1718000000.01"), (2, "c" * 56), (3, "2.00000001"), (6, "opd"), (7, "ata")):
        with pytest.raises(Exception):
            _verify(True, tx[:i] + (other,) + tx[i + 1:])
    # operation|openfield boundary: the same characters split differently are another message
    with pytest.raises(Exception):
        _verify(True, tx[:6] + ("opd", "ata"))


@pytest.mark.parametrize("kind", TYPES, ids=lambda t: t.name)
def test_one_spelling_of_signature_and_key(signers, kind):
    tx = _sign(signers[kind], True)
    for slot in (4, 5):
        if tx[slot]:
            for alt in (tx[slot] + " ", " " + tx[slot], tx[slot][:9] + "\n" + tx[slot][9:]):
                with pytest.raises(Exception):
                    _verify(True, tx[:slot] + (alt,) + tx[slot + 1:])
    if not tx[5]:                                       # keyless schemes: nothing may ride in the key field
        with pytest.raises(Exception):
            _verify(True, tx[:5] + ("eA==",) + tx[6:])


def test_a_registered_key_may_be_referenced_and_only_the_right_one(signers):
    tx = _sign(signers[SignerType.MLDSA65], True)
    by_reference = tx[:5] + ("",) + tx[6:]
    keys = {tx[1]: tx[5]}
    _verify(True, by_reference, registry=keys)
    with pytest.raises(Exception):
        _verify(True, by_reference)


def test_multisig_signs_the_txid(signers):
    owners = [SignerFactory.from_seed(c * 64, signer_type=SignerType.ECDSA) for c in "abc"]
    account = multisig_wallet.MultisigAccount.from_owners(owners, 2)
    tx = account.sign_transaction(owners[:2], FIELDS[0], "b" * 56, *FIELDS[1:])
    _verify(True, tx)
    with pytest.raises(Exception):
        _verify(True, tx[:3] + ("9.00000000",) + tx[4:])


# ------------------------------------------------------------------------------------------- addresses
def test_routing_tables_repeat_the_signers():
    def versions(name):
        return set(signerfactory._load_signer(name)._address_versions.values())
    assert set(signerfactory._ECDSA_VERSIONS) <= versions("SignerECDSA") | versions("SignerMultisig")
    assert set(signerfactory._ED25519_VERSIONS) <= versions("SignerED25519")
    assert set(signerfactory._MULTISIG_VERSIONS) <= versions("SignerMultisig")
    for name in ("SignerMLDSA44", "SignerMLDSA65", "SignerMLDSA87", "SignerSECP256R1"):
        assert versions(name) == {v for v, n in signerfactory._VERSIONED.items() if n == name}


def test_exact_addresses(signers):
    for signer in signers.values():
        address = _address(signer)
        assert SignerFactory.address_is_valid(address) and SignerFactory.address_is_valid(address, post_fork=True)
        if len(address) == 56 and address == address.lower():
            continue                                    # RSA: a bare hash, nothing to check it against
        for i in range(4, len(address)):
            typo = address[:i] + ("2" if address[i] != "2" else "3") + address[i + 1:]
            assert not SignerFactory.address_is_valid(typo, post_fork=True)
        assert not SignerFactory.address_is_valid(address[:-1], post_fork=True)
        raw = base58.b58decode(address)
        padded = base58.b58encode_check(raw[:-4] + b"\0").decode()
        assert not SignerFactory.address_is_valid(padded, post_fork=True)
    for bad in ("", "a" * 55, "A" * 56, "a" * 56 + "\n", "Bis1", "é", "Bis1" + "0" * 33):
        assert not SignerFactory.address_is_valid(bad, post_fork=True)


def test_the_frozen_address_check_is_textual():
    typo = "Bis1" + "a" * 33
    assert essentials.address_validate(typo) and not essentials.address_validate(typo, True)


def test_routing_does_not_need_the_packages(signers, monkeypatch):
    """A node without a package must not take an address for another scheme's, or call it invalid."""
    addresses = [_address(s) for s in signers.values()]
    before = [(SignerFactory.address_is_valid(a), SignerFactory.address_is_valid(a, True),
               SignerFactory.address_is_post_fork_sender_type(a)) for a in addresses]

    def unavailable(name):
        raise ImportError(name)
    monkeypatch.setattr(signerfactory, "_load_signer", unavailable)
    assert before == [(SignerFactory.address_is_valid(a), SignerFactory.address_is_valid(a, True),
                       SignerFactory.address_is_post_fork_sender_type(a)) for a in addresses]


def test_a_node_does_not_start_without_every_scheme(monkeypatch):
    monkeypatch.setitem(signerfactory._LAZY_SIGNERS, "SignerNew", ("no_such_module", "X"))
    with pytest.raises(ImportError, match="SignerNew"):
        signerfactory.require_all_signers()
    said = []
    log = types.SimpleNamespace(error=said.append, warning=said.append)
    with pytest.raises(SystemExit):
        node_init.setup_net_type(types.SimpleNamespace(version="mainnet0023", is_testnet=False, is_regnet=False,
                                                       logger=types.SimpleNamespace(app_log=log)))
    assert "SignerNew" in said[0]


# ------------------------------------------------------------------------------------------- fee of the witness
def test_only_large_signatures_pay_for_their_size(signers):
    def fee(tx, height=10):
        return essentials.fee_calculate("", "", height, fork_height=10, witness=essentials.witness_bytes(tx[4], tx[5]))
    for kind in (SignerType.RSA, SignerType.ECDSA, SignerType.ED25519, SignerType.SECP256R1):
        assert fee(_sign(signers[kind], True)) == essentials.BASE_FEE
    assert 684 + 1068 <= essentials.FREE_WITNESS_BYTES                  # RSA-4096
    big = _sign(signers[SignerType.MLDSA87], True)
    size = len(big[4]) + len(big[5])
    assert fee(big) == essentials.BASE_FEE + Decimal(size - essentials.FREE_WITNESS_BYTES) / 100000
    assert fee(big, 9) == essentials.BASE_FEE
    assert base64.b64decode(big[4]) and bismuth_serialize.V2_VERSION == 2
