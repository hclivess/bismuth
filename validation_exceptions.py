"""doc/30 — historical validation exceptions for from-genesis sync.

A from-genesis VERIFYING replay re-checks every signature, balance, duplicate and
proof-of-work as it walks the chain up from block 1. A handful of historical
MAINNET blocks cannot pass those checks: they were produced by manual ledger
interventions — coin rescues, hard-fork-edge fixes — that bypassed the normal
rules at the time they happened. Without a waiver, the very first such block
halts the replay, and a fresh node can never reach the tip from genesis.

This module makes a from-genesis sync practical with two complementary
mechanisms:

  1. ``assume_valid_height`` (a trusted checkpoint, like Bitcoin's -assumevalid):
     blocks at or below this height skip the per-item checks (signature,
     timestamp, proof of work, duplicate, overspend). They are bound to the real
     chain by the block-hash linkage, which must reproduce the hardcoded
     checkpoints. The node's default is 4000000 (options.py); 0/None == OFF ==
     everything is verified.

  2. A targeted EXCEPTION REGISTRY (``MAINNET_EXCEPTIONS``): per-height waivers
     for the specific manual-intervention blocks that fail a STRUCTURAL check
     (overspend / duplicate / pow / timestamp), or a signature even above the
     assume-valid height. Each entry names the exact height, the exact check(s)
     to waive, and — for signature waivers — optionally the exact transaction
     signatures it applies to. Anything not listed is validated in full.

Guarantees:
  * MAINNET ONLY. Inert on testnet / regnet (overridable per-node for tests via
    ``node.validation_exceptions``).
  * INERT BY DEFAULT. With an empty registry and assume_valid off, the node
    behaves byte-identically to having no mechanism at all. Populating the
    registry only ever LOOSENS one specific historical block.
  * HISTORICAL-ONLY SCOPE. Every registry key is a fixed past height; nothing
    here can affect a newly mined block at the tip.
  * LOUD & AUDITABLE. Every applied waiver logs a warning naming the height,
    the check and the reason.
"""

# ---- the checks a waiver can name (one per RAISE site in digest.py) --------------------
SIGNATURE = "signature"   # Transaction.validate (per-tx sig + field checks), digest_tx.py
OVERSPEND = "overspend"   # BlockProcessor._validate_balance, digest.py
DUPLICATE = "duplicate"   # BlockProcessor.check_duplicate_signatures, digest.py
POW = "pow"               # BlockProcessor.verify_proof_of_work, digest.py
TIMESTAMP = "timestamp"   # block-timestamp ordering, digest.py
ALL_CHECKS = frozenset({SIGNATURE, OVERSPEND, DUPLICATE, POW, TIMESTAMP})


# ---- the curated mainnet registry -----------------------------------------------------
# height -> {"checks": set[str], "reason": str, "signatures": set[str] | None}
#   checks      : which checks to waive at this height.
#   reason      : human-readable note, logged whenever the waiver fires.
#   signatures  : ONLY consulted for the SIGNATURE check. When a set of signature
#                 PREFIXES, the signature waiver applies only to txs whose
#                 signature starts with one of them (pins the waiver to the exact
#                 rescue tx). None => the signature waiver applies to every tx in
#                 the block. Structural checks (overspend/duplicate/pow/timestamp)
#                 ignore this field — they are height-scoped.
#
# Populate from the confirmed coin-rescue / hard-fork-edge heights. Use
# tools/find_validation_exceptions.py against a ledger COPY or a peer's REST API
# to enumerate candidates — NEVER scan the live ledger env (static/blockstore-ledger.db). Example shape:
#
#   700000: {"checks": {OVERSPEND}, "reason": "hard-fork @700000 reward edge",
#            "signatures": None},
#   812345: {"checks": {SIGNATURE}, "reason": "coin rescue (lost-key recovery)",
#            "signatures": {"abc123def456"}},
#
MAINNET_EXCEPTIONS: dict = {
}


def load(node):
    """Optionally load an external JSON exceptions file and merge it OVER the
    in-source ``MAINNET_EXCEPTIONS``. Returns a registry dict, or None when no
    file is configured (callers then fall back to the built-in mainnet gate so
    behaviour is byte-identical to having no file).

    This lets the rescue / fork-edge heights be curated as DATA (no code edit) —
    tools/find_validation_exceptions.py emits exactly this shape:

        { "<height>": {"checks": ["overspend", ...],
                        "reason": "...",
                        "signatures": ["<sig-prefix>", ...] | null }, ... }
    """
    import os, json
    path = getattr(node, "validation_exceptions_file", "") or ""
    if not path or not os.path.exists(path):
        return None
    with open(path, "r") as f:
        raw = json.load(f)
    parsed = {}
    for k, v in raw.items():
        checks = set(v.get("checks", []))
        unknown = checks - ALL_CHECKS
        if unknown:
            raise ValueError("validation_exceptions file: unknown checks %s at height %s" % (unknown, k))
        sigs = v.get("signatures")
        parsed[int(k)] = {"checks": checks, "reason": v.get("reason", ""),
                          "signatures": set(sigs) if sigs is not None else None}
    # mainnet: the curated in-source set always applies; the file augments it.
    if not (getattr(node, "is_testnet", False) or getattr(node, "is_regnet", False)) \
            and getattr(node, "is_mainnet", True) is not False:
        merged = dict(MAINNET_EXCEPTIONS)
        merged.update(parsed)
        return merged
    return parsed


def _network_registry(node):
    """The active registry for this node, or {} when the mechanism is inert.

    Order of precedence:
      1. an explicit per-node override (``node.validation_exceptions``) — used by
         tests and private chains; lets regnet exercise the mechanism.
      2. MAINNET only — the curated ``MAINNET_EXCEPTIONS``.
      3. testnet / regnet (without an override) — empty: those chains replay
         their own history with no manual edits.
    """
    override = getattr(node, "validation_exceptions", None)
    if override is not None:
        return override
    if getattr(node, "is_testnet", False) or getattr(node, "is_regnet", False):
        return {}
    if getattr(node, "is_mainnet", True) is False:
        return {}
    return MAINNET_EXCEPTIONS


def _sig_match(signatures, signature) -> bool:
    """A signature waiver matches when it is unscoped (signatures is None) or the
    tx signature starts with one of the registered prefixes."""
    if signatures is None:
        return True
    if signature is None:
        return False
    s = str(signature)
    return any(s.startswith(str(p)) for p in signatures)


def is_exempt(node, height, check, signature=None) -> bool:
    """True iff block ``height`` is registered to waive ``check``.

    For the SIGNATURE check the waiver may be scoped to specific tx signatures.
    All other (block-level) checks are waived purely by height + check name.
    Safe to call on every block: O(1) dict lookup, empty/false by default."""
    try:
        reg = _network_registry(node)
        if not reg:
            return False
        entry = reg.get(int(height))
        if not entry:
            return False
        if check not in entry.get("checks", ()):
            return False
        if check == SIGNATURE:
            return _sig_match(entry.get("signatures"), signature)
        return True
    except Exception:
        # a malformed registry must never crash consensus — fail CLOSED (validate)
        return False


def in_trusted_prefix(node, height) -> bool:
    """True for blocks AT OR BELOW the trust horizon ``assume_valid_height``.

    In the trusted prefix the per-item validation is skipped — signature, block
    timestamp ordering, proof-of-work, duplicate-signature and overspend — because
    re-checking it is expensive (millions of memory-hard PoW + signature ops) and,
    for the earliest history, impossible under today's stricter rules (early RSA
    signing-buffer / sub-0.01s timestamp granularity). Integrity is instead
    guaranteed in aggregate by the CHECKPOINT hashes (below): a from-genesis node
    still computes every block's hash and, on reaching a checkpoint height, must
    match the hardcoded canonical hash — which (because Bismuth's block hash chains
    the previous one) cryptographically pins the ENTIRE prefix. Any tampering in
    the skipped region changes the chained hash: the block is refused, its server banned
    and the wrong part of the chain rolled back (``check_checkpoint``).

    SAFETY — the prefix is skipped ONLY when it is actually checkpoint-anchored:
    the node must have checkpoints AND the horizon must not exceed the highest one
    (so the entire skipped region is committed by a hash that will be checked).
    A network without checkpoints (regnet / testnet without an override) therefore
    NEVER enters the trusted prefix, even if a horizon is configured — so a global
    default horizon is safe there (tests still run full validation)."""
    try:
        h = int(getattr(node, "assume_valid_height", 0) or 0)
        if h <= 0 or int(height) > h:
            return False
        cps = _checkpoints(node)
        if not cps or h > max(cps):     # no anchor / horizon past the last checkpoint -> don't skip
            return False
        return True
    except Exception:
        return False


# back-compat alias (signatures are skipped throughout the trusted prefix)
def assume_valid_skip_signature(node, height) -> bool:
    return in_trusted_prefix(node, height)


# ---- trusted-history checkpoints (the "CRC at height N" the prefix is anchored to) ----
# Bismuth's block hash chains the previous block hash, so the canonical block hash at
# height H recursively commits the WHOLE chain 1..H. A single hardcoded value per
# checkpoint height therefore vouches for everything below it: a from-genesis node that
# skipped per-item validation in the trusted prefix recomputes each block hash and, at a
# checkpoint, must reproduce the canonical value — else the (skipped) prefix is not the
# real chain, and it is rolled back (chain_ops.recover_prefix). Verification is ALWAYS on; it is inert for a synced node
# (which never re-digests these historical heights) and only fires during a from-genesis
# catch-up as it passes a checkpoint height. These are the legacy sha224 block hashes
# (mainnet is pre-fork; block_hash_at uses the frozen legacy codec below fork_height).
# A checkpoint added here needs its difficulty in mainnet_history.CHECKPOINT_DIFFICULTY.
MAINNET_CHECKPOINTS = {
    4000000: "6f4794262f38f5de41379fd860bb58332f1825c1c6e04885ca11db7f",
    4500000: "f717f8368c668408c18f34acaa2ede445e90174366ddb0f666756f8c",
    4800000: "88d6292c08e0371a20ea630af491933547f1aed71be519f0de591cb4",
}


# ---- historical block-hash quirks ----------------------------------------------------------
# A few early mainnet blocks (all below 205705) are stored in an order, or with a row edited after the
# fact, so that their rows no longer hash to the block hash the network agreed on and built upon.
# height -> (hash the stored rows give on top of the canonical parent, canonical hash). The left side
# commits to the parent and every hashed field, so an entry admits exactly one known block, nothing else.
MAINNET_HASH_QUIRKS = {
    8242: ("4058bfeaca8280efcc19860b74ba4d1bd5c9eec4db468be5d14cb593",
        "72d0d84bbf4d27acbee9fb1db5b8089aa47924c83ade8e4b39bc60a3"),
    9487: ("adaa3745034811028023456eeb374ea0204c7d9a142815be2ba7fc1d",
        "87c89dd9277275abda897710f702f5a9420565c9e75ca69d4a471f80"),
    9786: ("3cb4076ecde20c056675a75679aa8027d931ffd38b8d318c4013e660",
        "b301a4d396b83b908bbd9753c66c31d61e62817ac7910b4b447f2bbc"),
    27258: ("c338d39b7d675e90db63c000e5dda6d3ecc5b3d1b38697dcf18c1725",
        "43df89a190170a0ba1f2d835a2f9555e056c663a3812637c4b92ace6"),
    27298: ("c48e736aebdafe8483e1fff1bfd4771f1cdd387d4af51e5d6026e61c",
        "ecb202a332399368f19fa4aada1ad044fc977c1a3cd907118d89854f"),
    30440: ("930c192d2959abc80428fa8b4f90a37661eb1d7c239dc4eaebfb7618",
        "9c4b555dd37efbd72deaf86c392cddd828a58d8b1b0564ee302674a3"),
    32127: ("2937783fb5b94b8381e4e5739b185222ad42b065b71a97cf295bc012",
        "a40ca64b271d6893ae3ebea5a8d425b16a46cc3a6e0cb16eef91ff3a"),
    32128: ("9af754f33710644a2fb5a39737df74e45b17fa4f599abf7ebcdafe77",
        "06f7b928d796969ce606182315baab6db42e019f589ba166ac00353e"),
    37732: ("f8d6c049ed125b2c3cdf23fce024819f3066a7e0b77d542b32f35660",
        "99f40f15e928584d5512c2ca86a777c9ba58dc1541f6aa0b0caf5b2f"),
    37898: ("e436fcfb9c7eea5fcc99d352bcaf7091bf07494bbcee545025aac23d",
        "68d62ce946991d009460d1b63dc15c9ec7df5bb6d764f18d28313473"),
    38083: ("16af4205a2013739d3e4b9041d6fd58f1d289b2f90432e79271377d6",
        "c49877d38fe3e3c585064efe3c1b89a010d53fbd90da52c752e7ff30"),
    52233: ("a34499741b13e18408f6203d57ea0c6142453a4f28752e3542365990",
        "2e7188df67c91b8570a187d4203e337c89528b4ed21db86d0991a8de"),
    52239: ("7fad9c7ed488ee335337b1347de7545241dc18c9ebb315cedd72b72f",
        "a674fced95d79b9de8f6c76103fd0f4f7f2dcafd34b5d2e08c024f7d"),
    52282: ("888ace79c603a425193d5fa79ac3ad587061e9fe864248e2fc4985cf",
        "d5639ac6a1613cfd2c3e35f439e245b23005b59fdb604b0fe33a1cb7"),
    52308: ("2c086d02ef5ceb92f18c1a0f539940d3c454927970867c551933d190",
        "bbe4711937c9a83a678d143a3a3103d13f78b3024d8e7dcdcc333f3c"),
    52393: ("714aa366139b9228a08fbf5605aa0863df883faaa5983b156e8378ad",
        "f1b756dad75e7afa15062ba892c24ffd5e4c88a6121682993f55b206"),
    62507: ("14c58afda4d3eb3046668074841a22456d370034efbd4b6e6ed8ace9",
        "5192d924b2f4b8f6ac0e8463297a0b76d65a48625765f8644f480001"),
    70094: ("ca44701770895bd1ba8c2ae9fa131bb8ad8fb9d641fe1d0abb91c219",
        "b576f4a41c73f39f73cc70ef2dc3ea12daae58126c7a902dd7a20c97"),
    116646: ("1a630146349af911ce0348ed4d8d9ec5c47102377bcd92f4f9adcd2d",
        "cfcfa5bf05466614f44283e3350ae3d3b72f0707212ad405407a7c94"),
    117298: ("ee62adac24a3d42c4529645f070d15375810c2b0759fc1c9cd1ad62a",
        "a1d6f1ffcbe4deffb0982183a35f93bb97a770a6402efd511eae1027"),
    126299: ("e2f91778fc41a72df269dba0be7a442149f6348d55863e7f7630818c",
        "147b852dd9f5af0228cbb4fc84e825c486b5ac36e7438308c6942a45"),
    126971: ("3f6485e663e9895d98ca3f8319031ea4765dd4592a3da87d67c6bec2",
        "6796ef37625855b9b6b0000e8a99f909e65d9f199ee8319087744f9b"),
    126981: ("99030aec5a118b77620e137a2dc124ebc3daddc720143f74eb35727d",
        "a9a26b3327a5cb89b492a25a60df4a3b3a2e7ccd1d5a327490ac98e1"),
    127085: ("a852d76ad0125e71d6ef8ad552784c634b666937e1516c84d591d97e",
        "dc48797917fcfd9571aeeaad23d39fed7db3a49166514347eab81dca"),
    129904: ("56c17469ffb83e83242b477058611d35fc8d850b8c43c131ad53e427",
        "eb9d14ee72c3ba573e7e018f4d376081e47fa69aeda5bd3aea003813"),
    129905: ("963db019944acfb382be98d7506fa35ae93a6a0b86417c844eafbbaa",
        "19e626252c7dde1e0c36536157b8fb7a2e568c24857376912514303f"),
    130090: ("4d3f9030d75243fc0ad4caa9eb91b56b46a369a83c85499b5ef0e3e3",
        "fd5a9c8ad32e7d1f9ba7dfc65f1a74629554d27758097e6708b840b6"),
    204434: ("60be79e6fe9d97ee2089747cf87790c111625c6e2d32c3a6b3e61d09",
        "0cd478812cea1158706c41a77b0e8e937b10c1f73d18674e4b70a84e"),
    204453: ("f00b3c68b9fae7029f8ecf5cf16ffd7520e530bb0ceeeda6bfaa8953",
        "14aa8aa86b2b553ab3ea9bb7f46936d780d62b073e76f5699fe57d70"),
    204456: ("6e5659ae26742db5f8cc2fd51be099b61efcbb508c246b689c653148",
        "66ab34afd94e8c24f3e7ad6410c0c6b2e36cc4ffc8169cafe0bba47f"),
    204503: ("85aa4ee01a8ba849ee234a01b433ab40c1aeae52217eda577e683503",
        "1e9ba960ff3f3d4329ba885dd022ff6628c69d793e06bf185a29e57b"),
    204505: ("5973c2d89210d29c38a01017a9255bb20c5ac526a7ada7f2739740ff",
        "8aa25fe4592c5917831ba8796d8ff19c60c4d1ba2c9e7302a9c12a27"),
    204522: ("f17b834d272afbd49d0589c61c47cb712cc70192865d3f0b7167fc48",
        "63924e6d57b70eb927e799e7cdf38460c10ada61a209c46287e31be6"),
    204581: ("46d79cd8a87ee6055792f1ed9a831cca8e91588255dde5f858e45732",
        "8d8943c13f598a4b60776f9890666da33e458b1360639418422324b3"),
    204649: ("2facf1f742149e6633b1f30602fbec535c1000ef516b8e0df5e26f10",
        "f824ad0df73e19face1ea4608be7872582f7a059168b426c8c8f5f2c"),
    204718: ("1857df85b145acdf8b9344673ce21cc1100443371ef76751aa700192",
        "b49383454358a506bfd94a422929b9fb523fce1e787d394910b7bb20"),
    204790: ("1b8ac8bc34d4b99d2339a99162411301f3066f45221ed033500036e0",
        "d7d6fcdf77ffab75a83c4734bc872583d35faccb296082ff27e2ffce"),
    204860: ("902ac47ae4f119bad7ffb66dfedd8bc435f1e63380f9c78c8bf4a5df",
        "f8dfa191d09723124244942eac019b622b4990dab6ce0669853fbc40"),
    204932: ("25ebbd957028e05ef274498786ac7ad8ed5d11b33db817af16d1aa7d",
        "95fafbcd688a87d71bf11f6eda9bc65d56672e4ec09ecf12012d86a1"),
    204999: ("12fbcdfd7f72e4867e863ee1cd9013318246e9ea6ca6fa86e2bf1087",
        "5d4faeee702628ed215288b21235096ee4a08aa3b928731f752c16fc"),
    205066: ("1bf339b14ce8ec03ca3de0c08bd402975f65dccdc2474a2b11b63155",
        "1641ec3787f42ea02f06be1cc52102383e5d9b7766a60671f9dd0453"),
    205140: ("1772a0c86920f257317d026a7378184a54f69e2816eb3e259e3f4295",
        "787ca25ee2f8fa5bfaf774372cdb4489be077cdf090d158fbe7dda6b"),
    205157: ("c03529be3fc547c1ce08b366ee7efdd5091ce66a9b165a0a9b6eec94",
        "a27ad66c01af72df2705662e9726e9610f29a930ac30ec5bc3efc410"),
    205205: ("eccc43513099ed05d0aac389a6ce1aeeb4188527da7d73e4a14db37e",
        "da03d5715e7266126bd86fd66a245707448c8a61d151874a60545c54"),
    205274: ("39b093a82b5d27639b917bf372fe7c99be59cb978fb4f3475e36c86a",
        "592f874b5f39843bd2a3cccda46198b25bd2f3f8a1add0af02147b76"),
    205275: ("5fbb2c73f5e91bfb0bb8a608ec23f94643d897cd7d648fe49b46e2c5",
        "56661ad181efaaa26cfe125e7f16fdf1e2cfc57f8e2d9134afa7e9fd"),
    205344: ("d1085595cace93843212afc1adadb847bf25b2bea93f7ef177370ef2",
        "b7ce4fc0fe74117e97cd147856501a5310c4cfd90d84de60b861c75a"),
    205415: ("e06f50ab329406ed087e412d100da41b3bf58cb770f20cd6168de4d6",
        "61d8383f2339596ea4cb3c11973e95ec47bb42147949cb04e5bf8cbf"),
    205487: ("88ee8ad19e39ae30f7e1a0c5602da0bc6755575c25d2c43fc2fb9330",
        "12563ab21497d79c2fe33aaf2382f39da093b91e496e6b0a9f1bdcda"),
    205503: ("6eefdcb8e58b8a7bbc2e613caaf44a1a6e23d8a9e684981e015aaaaf",
        "78df0e5e62d1a9ace69cfe3dce1feb15f15af57347f8bc92f10e3bd7"),
    205556: ("c0961a54a1370c66a084ade2f00def65b8f89cfb21e793b7ae5c5b7c",
        "c13ce8621b2d78d14ab313f001986580e8540ee37f346a55533ead97"),
    205629: ("99d15ac4b631286a0fee858890c26ad14dad5417603f436e38531344",
        "05f5f6691c84ccac6ca11a505b8e3f3518b11890fe7d4498280f52c9"),
    205633: ("3ec7fb7d18d3fe5c31d5510d08624d6fd4a4da0b5f6f991bc29c8370",
        "1f531aee9c36ccc2cae8b15313a0dba2b4556ac048814555aa815b9c"),
    205704: ("745a7233e326553c1bb4d6cc49f7f8476d17b836456adb28490d523a",
        "a3d1887218afe437684d9c37022e795349fcee62cfaf94e56846e404"),
}


def canonical_block_hash(node, height, computed) -> str:
    """The canonical hash of a registered quirk block when ``computed`` is exactly what its known rows give;
    ``computed`` itself in every other case. Mainnet only (tests set ``node.hash_quirks``)."""
    quirks = getattr(node, "hash_quirks", None)
    if quirks is None:
        if getattr(node, "is_testnet", False) or getattr(node, "is_regnet", False) \
                or getattr(node, "is_mainnet", True) is False:
            return computed
        quirks = MAINNET_HASH_QUIRKS
    known = quirks.get(int(height))
    return known[1] if known and known[0] == str(computed) else computed


def _checkpoints(node) -> dict:
    override = getattr(node, "checkpoints", None)
    if override is not None:
        return override
    if getattr(node, "is_testnet", False) or getattr(node, "is_regnet", False):
        return {}
    if getattr(node, "is_mainnet", True) is False:
        return {}
    return MAINNET_CHECKPOINTS


def checkpoint_hash(node, height):
    """The hardcoded canonical block hash at ``height``, or None if not a checkpoint."""
    try:
        return _checkpoints(node).get(int(height))
    except Exception:
        return None


def verify_checkpoint(node, height, block_hash) -> bool:
    """If ``height`` is a checkpoint, the node's COMPUTED ``block_hash`` must equal the
    canonical value — this anchors any skip-validated prefix below it. Raises ValueError
    on mismatch; returns True if a checkpoint matched, False if there is none here."""
    want = checkpoint_hash(node, height)
    if want is None:
        return False
    if str(block_hash) != str(want):
        raise ValueError(
            "checkpoint MISMATCH at height %s: computed block hash %s != canonical %s — the "
            "chain below this height is NOT the canonical chain; refusing it" % (height, block_hash, want))
    try:
        node.logger.app_log.warning(
            "checkpoint OK at height %s (%s…) — trusted prefix anchored to the canonical chain"
            % (height, str(block_hash)[:16]))
    except Exception:
        pass
    return True


def next_checkpoint(node, height):
    """``(checkpoint_height, canonical_hash)`` of the lowest checkpoint at or above ``height``, or None."""
    try:
        cps = _checkpoints(node)
        above = [h for h in cps if h >= int(height)]
        return (min(above), cps[min(above)]) if above else None
    except Exception:
        return None


def last_checkpoint(node, height) -> int:
    """The highest checkpoint at or below ``height`` (a chain that reached it has matched it), or 0."""
    return max((h for h in _checkpoints(node) if h <= int(height)), default=0)


def check_checkpoint(node, height, block_hash, peer_ip) -> bool:
    """``verify_checkpoint`` for the digester: a mismatch still rejects the block, but no longer halts the
    sync for good. The peer that served it is banned (its block extends a chain that provably is not ours)
    and a background recovery measures how far down our chain is wrong and rolls back just that much."""
    try:
        return verify_checkpoint(node, height, block_hash)
    except ValueError:
        try:
            import peers_reputation
            node.peers.penalize(peer_ip, abs(peers_reputation.REP_MIN), "checkpoint mismatch")
        except Exception:
            pass
        try:
            import chain_ops
            chain_ops.start_prefix_recovery(node)
        except Exception as e:
            node.logger.app_log.warning(f"Prefix recovery could not start: {type(e).__name__}: {e}")
        raise


def note(node, height, check, detail="") -> None:
    """Loud, auditable log line whenever a waiver is applied."""
    try:
        reg = _network_registry(node)
        reason = reg.get(int(height), {}).get("reason", "")
    except Exception:
        reason = ""
    msg = ("VALIDATION EXCEPTION at height %s: waived '%s' check" % (height, check)
           + ((" (%s)" % reason) if reason else "")
           + ((" — %s" % detail) if detail else ""))
    try:
        node.logger.app_log.warning(msg)
    except Exception:
        pass
