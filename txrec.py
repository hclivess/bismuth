"""hf2 Stage-4 TRUE-BYTES single-record tx codec (doc/40 — tx-fields model B, "txrec consolidation").

block_store stores each tx as an 11-field msgpack LIST
(timestamp, address, recipient, amount, signature, public_key_id, block_hash, fee, reward, operation,
openfield). Even with the Stage-4 per-field codecs, the msgpack array framing costs ~1 byte for the array
+ ~2 bytes (bin8 prefix) for every element — ~20 wasted bytes per tx. This module packs the WHOLE row
into ONE concatenated bytes blob (the msgpack list element becomes a single `bin`), removing that
per-element overhead — the largest single per-tx storage win left.

It reuses the Stage-4 field codecs (sigbytes/addrbytes/txfields), so the wire/store share one set of
reversible encodings. ``unpack_row`` reconstructs the EXACT 11-field row (public_key still as the dedup id;
block_store re-expands it), so get_block sees byte-identical rows.
Gated by the CALLER on node.fork_height (post-fork blocks store txrec; pre-fork stay legacy lists).
"""
import amounts
import sigbytes
import txfields
from txfields import uvarint_encode as _uv, uvarint_decode as _ud

__version__ = "0.0.1"


def _lp1(b):
    if len(b) > 255:
        raise ValueError("field exceeds u8 length: %d" % len(b))
    return bytes((len(b),)) + b


def _lp4(b):
    return len(b).to_bytes(4, "little") + b


def _rd1(buf, i):
    if i + 1 > len(buf):
        raise ValueError("txrec truncated reading u8 length at %d" % i)
    n = buf[i]
    if i + 1 + n > len(buf):
        raise ValueError("txrec truncated: u8 field len %d past end at %d" % (n, i))
    return buf[i + 1:i + 1 + n], i + 1 + n


def _rd4(buf, i):
    if i + 4 > len(buf):
        raise ValueError("txrec truncated reading u32 length at %d" % i)
    n = int.from_bytes(buf[i:i + 4], "little")
    if i + 4 + n > len(buf):
        raise ValueError("txrec truncated: u32 field len %d past end at %d" % (n, i))
    return buf[i + 4:i + 4 + n], i + 4 + n


def pack_row(t, addr_idx, recip_idx):
    """Pack an 11-field stored row (public_key already a dedup id) into one bytes blob. ``addr_idx`` /
    ``recip_idx`` are this tx's address / recipient positions in the BLOCK's per-block address dict (the
    envelope ``"a"`` list) — stored as varint indices instead of the inline ~30-byte address blob, so a
    repeated address (self-spend, change, a sender with several txs in the block) costs ~1 byte not ~30.

    Layout (all little-endian / self-delimiting):
      timestamp   varint cs           amount/fee/reward  varint units (txfields)
      addr_idx    varint              recip_idx          varint   (-> envelope "a" dict)
      signature   sigbytes blob (tag||u16len||raw, self-delimiting)
      pubkey_id   varint              (block_hash is NOT stored — hoisted to the block envelope)
      operation   u32 len + utf8      openfield          u32 len + raw bytes

    Note: operation now uses a u32 length prefix (free-form/uncapped post-fork, like openfield). The u8
    length prefixes that remain (the "a"-dict address blobs) rely on the consensus-layer address/recipient
    [:56] truncation staying under 255 bytes — an inherited invariant, not re-enforced here (_lp1 raises if
    ever handed > 255 bytes). t[1] (address string) is still used to derive the signature scheme tag.
    """
    out = bytearray()
    out += txfields.pack_timestamp(t[0])                       # timestamp
    out += _uv(int(addr_idx))                                  # address  -> index into envelope "a"
    out += _uv(int(recip_idx))                                 # recipient -> index into envelope "a"
    out += txfields.pack_num(t[3])                             # amount
    out += sigbytes.pack_from_wire(t[4], t[1])                 # signature (addr string -> scheme tag)
    out += _uv(int(t[5]))                                      # public_key dedup id
    # block_hash (t[6]) is NOT stored: it is identical for every tx in a block and equals the block-store
    # envelope hash, so block_store._expand fills it from there (one source of truth, ~33B/tx saved).
    out += txfields.pack_num(t[7])                             # fee
    out += txfields.pack_num(t[8])                             # reward
    out += _lp4(str(t[9]).encode("utf-8"))                     # operation (free-form, uncapped post-fork)
    of = t[10].encode("utf-8") if isinstance(t[10], str) else bytes(t[10])
    out += _lp4(of)                                            # openfield raw
    return bytes(out)


def unpack_row(blob):
    """Inverse of pack_row -> the 11-field row with address (index 1) and recipient (index 2) as INTEGER
    indices into the block's "a" dict; block_store._expand resolves them to address strings and re-expands
    the public_key dedup id. block_hash (index 6) is a None placeholder filled from the envelope hash."""
    buf = bytes(blob)
    i = 0
    cs, i = _ud(buf, i); timestamp = txfields.unpack_timestamp(_uv(cs))
    addr_idx, i = _ud(buf, i)
    recip_idx, i = _ud(buf, i)
    au, i = _ud(buf, i); amount = str(au) if amounts.LEDGER_INTEGER else amounts.from_units(au)
    if i + 3 > len(buf):                                       # bounds-check before reading the u16 sig len
        raise ValueError("txrec truncated: no signature length at offset %d" % i)
    slen = int.from_bytes(buf[i + 1:i + 3], "little")          # signature self-delimiting (tag+u16+raw)
    sig = sigbytes.to_wire(buf[i:i + 3 + slen]); i += 3 + slen
    pkid, i = _ud(buf, i)
    fu, i = _ud(buf, i); fee = str(fu) if amounts.LEDGER_INTEGER else amounts.from_units(fu)
    ru, i = _ud(buf, i); reward = str(ru) if amounts.LEDGER_INTEGER else amounts.from_units(ru)
    ob, i = _rd4(buf, i); operation = ob.decode("utf-8")
    fb, i = _rd4(buf, i); openfield = fb.decode("utf-8")
    return [timestamp, addr_idx, recip_idx, amount, sig, pkid, None, fee, reward, operation, openfield]


def free_fields_of(blob):
    """(operation, openfield), for the fee-weight read — full unpack is cheap and avoids offset bugs."""
    return tuple(unpack_row(blob)[9:11])
