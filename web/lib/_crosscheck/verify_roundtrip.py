#!/usr/bin/env python3
"""verify_roundtrip.py — load the JS-signed tx and verify it with the NODE's real signature verifier
(polysign.SignerFactory.verify_tx_signature, the same call mempool.merge makes). Proves the JS signer in
bismuth-tx.js is byte-compatible with the consensus signature scheme. No network, no ledger."""
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
for p in (ROOT, os.path.join(ROOT, "polysign")):
    if p not in sys.path:
        sys.path.insert(0, p)

import bismuth_serialize
from polysign.signerfactory import SignerFactory

here = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(here, "signed_tx.json")) as f:
    signed = json.load(f)

# CLASSIC (pre-hf2 / RSA) path: post_fork=False -> verifies the legacy signature_buffer with the explicit
# public key. This is exactly what mempool.merge runs for an RSA sender.
for tx in signed.get("more", []) + [signed["tx"]]:
    # wire order: [timestamp, address, recipient, amount, signature, public_key, operation, openfield]
    ts, address, recipient, amount, signature, public_key, operation, openfield = tx
    SignerFactory.verify_tx_signature(False, ts, address, recipient, amount, operation, openfield,
                                      signature, public_key)
for tx, txid in zip(signed["post_fork"], signed["txids"]):
    ts, address, recipient, amount, signature, public_key, operation, openfield = tx
    assert bismuth_serialize.tx_id_v2_s(ts, address, recipient, amount, operation, openfield) == txid
    SignerFactory.verify_tx_signature(True, ts, address, recipient, amount, operation, openfield,
                                      signature, public_key)
print("NODE VERIFIER ACCEPTED the JS-signed txs (RSA-PKCS1-v1_5 / SHA-1 over the canonical buffer, post-fork the content txid)")
print("  address  :", address)
print("  amount   :", amount)
print("  operation:", operation)
