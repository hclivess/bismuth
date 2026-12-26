// signer_roundtrip.mjs — prove the JS signer (bismuth-tx.js canonical buffer + RSA-PKCS1/SHA-1 framing)
// produces a tx the NODE's own SignerFactory.verify_tx_signature accepts.
//
// node crypto's createSign('RSA-SHA1') is the EXACT primitive jsrsasign's 'SHA1withRSA' implements in the
// browser (RSASSA-PKCS1-v1_5 over SHA-1). We build the wire tx with bismuth-tx.js, then hand the 8-field
// tuple to verify_roundtrip.py (which calls the real node verifier).
//
// Run via run_crosscheck.sh (it generates a throwaway RSA wallet first).

import { createSign, createHash } from "node:crypto";
import { readFileSync, writeFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { dirname, join } from "node:path";

import * as tx from "../bismuth-tx.js";

const __dirname = dirname(fileURLToPath(import.meta.url));
const wallet = JSON.parse(readFileSync(join(__dirname, "test_wallet.json"), "utf8"));

const pemPub = wallet["Public Key"];   // PEM string
const pemPriv = wallet["Private Key"]; // PEM string
const address = wallet["Address"];     // sha224(pemPub) hex

function b64(bytes) { return Buffer.from(bytes).toString("base64"); }

// Mirror keys_load_new: public_key wire field = base64(PEM public key utf8 string).
const publicKeyB64 = Buffer.from(pemPub, "utf8").toString("base64");

const signer = {
  address,
  publicKeyB64,
  signRsaSha1(buffer) {
    // RSASSA-PKCS1-v1_5 over SHA-1 (Crypto.Hash.SHA == SHA-1), then base64 (sign_buffer_for_bis).
    const s = createSign("RSA-SHA1");
    s.update(Buffer.from(buffer));
    s.end();
    const raw = s.sign(pemPriv); // PKCS1 v1.5 by default for RSA keys
    return raw.toString("base64");
  },
};

// Build a plain signed transfer to a sample address, with a fixed timestamp for reproducibility.
const recipient = "00112233445566778899aabbccddeeff00112233445566778899aabb";
const built = tx.buildTx(signer, recipient, 0, "", "crosscheck", { timestamp: 1700000000.0 });

// Free text with everything CPython's repr escapes or quotes differently: controls, C1, soft hyphen, no-break
// and wide spaces, line separator, private use, an astral format character, quotes, a backslash, plain non-ASCII.
const awkward = "a\\b'c\"d \n\r\t\x00\x7f\x85\xa0\xad\u2028\u200b\u3000\ue000\u{e0001} \u017elu\u0165 \u{1f600}";
const text = tx.buildTx(signer, recipient, "1.5", "it's", awkward, { timestamp: 1700000001.0 });

// The same for a block at/after hf2 (the content txid is signed), plus a field of more than one blake2b block.
const postFork = [["0", "", ""], ["1.5", "it's", awkward], ["123.00000001", "o".repeat(200), "\u017e".repeat(500)]]
  .map(([amount, op, data]) => tx.buildTx(signer, recipient, amount, op, data, { timestamp: 1700000002.5, postFork: true }));

writeFileSync(join(__dirname, "signed_tx.json"), JSON.stringify(
  { tx: built.tx, more: [text.tx], post_fork: postFork.map((b) => b.tx), txids: postFork.map((b) => b.txid) }, null, 1));
console.log("JS signer built + wrote signed_tx.json");
console.log("  address     :", address);
console.log("  operation   :", built.tx[6]);
console.log("  openfield   :", built.tx[7]);
console.log("  sig[:24]    :", built.tx[4].slice(0, 24), "...");
