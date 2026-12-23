"""
Characterization tests for consensus-critical pure-ish functions.

These pin the *current* outputs so behavior-preserving refactors (e.g. extracting magic numbers into
named constants) can be proven not to change consensus. No running node required: difficulty() is
driven against a synthetic temp LMDB ledger.
"""
import tempfile

import block_store
import difficulty
import mining_heavy3
from essentials import fee_calculate


# --- difficulty() against a synthetic ledger ---------------------------------

class _Node:
    is_regnet = False
    is_mainnet = False   # avoids fork.limit_version on a synthetic chain
    is_testnet = True
    last_block_timestamp = 0
    last_block_ago = 0


def _ledger(path, gaps, diff="65"):
    """Build a temp LMDB ledger: block 1 at a fixed base ts, then `gaps` inter-block seconds."""
    store = block_store.BlockStore(path, map_size=1 << 28, sync=False)
    ts = 1500000000.0
    for height, gap in enumerate([0] + list(gaps), start=1):
        ts += gap
        store.commit_block(height, "%056x" % height,
                           [(str(height), "%.2f" % ts, "a", "r", "0", "s%d" % height, "p", "b", "0", "1", "0", "")],
                           difficulty=diff)
    return store


def _difficulty(gaps):
    with tempfile.TemporaryDirectory() as d:
        store = _ledger(d + "/ledger", gaps)
        try:
            return difficulty.difficulty(_Node(), store)
        finally:
            store.close()


def test_difficulty_equilibrium_60s():
    d = _difficulty([60] * 1499)
    assert d[3] == 65.0                            # previous difficulty
    assert abs(d[4] - 59.95833333333) < 1e-6       # rolling block time
    assert abs(d[0] - 65.0000027839) < 1e-9        # new difficulty
    assert abs(d[5] - 4220987.4912801245) < 1e-3   # hashrate
    assert abs(d[6] - 2.783943303816569e-06) < 1e-12  # adjustment


def test_difficulty_fast_blocks_50s():
    d = _difficulty([50] * 1499)
    assert abs(d[0] - 65.0007334351) < 1e-9
    assert abs(d[5] - 5065184.989536149) < 1e-3
    assert abs(d[6] - 0.000733435070619907) < 1e-12


def test_difficulty_non_uniform_exercises_pd_term():
    # block_time != block_time_prev here, so the Kd feedback term is exercised.
    d = _difficulty([70] * 749 + [50] * 750)
    assert abs(d[0] - 65.0002240989) < 1e-9
    assert abs(d[5] - 4251021.346053027) < 1e-3
    assert abs(d[6] - 0.00022409892620493785) < 1e-12


# --- mining (pure, deterministic regnet helpers) -----------------------------

def test_bin_convert():
    assert mining_heavy3.bin_convert("a") == "01100001"          # ord('a') == 97
    assert mining_heavy3.bin_convert("ab") == "0110000101100010"


def test_anneal3_regnet_is_identity_hex():
    out = mining_heavy3.anneal3_regnet(None, 255)
    assert len(out) == 56
    assert out.endswith("ff")
    assert set(out[:-2]) == {"0"}


# --- fee formula (consensus) -------------------------------------------------

def test_fee_calculate_cases():
    assert str(fee_calculate("")) == "0.01000000"
    assert str(fee_calculate("x" * 50)) == "0.01050000"
    assert str(fee_calculate("alias=name")) == "1.01010000"
    assert str(fee_calculate("", "token:issue")) == "10.01000000"
    assert str(fee_calculate("", "token:transfer")) == "0.01000000"  # no surcharge for transfers


# --- rollback checkpoint depth (configurable; default preserves historical behavior) -------------

def test_checkpoint_set_depth_default_and_configurable():
    from essentials import checkpoint_set, round_down

    class _Log:
        class app_log:
            @staticmethod
            def warning(*a, **k):
                pass

    class _N:
        last_block = 1450100
        checkpoint = 0
        logger = _Log()

    n = _N()
    checkpoint_set(n)  # default depth 30 == historical behavior
    assert n.checkpoint == round_down(1450100, 30) - 30

    deep = _N()
    deep.rollback_depth = 720
    checkpoint_set(deep)  # operator-raised depth lets the node roll back further
    assert deep.checkpoint == round_down(1450100, 720) - 720


def test_rollback_allowed_policy():
    from essentials import rollback_allowed

    class _Peers:
        def __init__(self, size, pct, reputable=2):
            self._size = size
            self.consensus_percentage = pct
            self.reputable_count = reputable    # proven (positive-reputation) peers

        @property
        def consensus_size(self):
            return self._size

    class _N:
        checkpoint = 1000
        rollback_consensus = False
        rollback_consensus_min_peers = 3
        rollback_consensus_threshold = 75
        rollback_consensus_min_reputable = 1
        peers = None

    n = _N()
    # shallow rollbacks (at/above the checkpoint) are always allowed
    assert rollback_allowed(n, 1000) is True
    assert rollback_allowed(n, 1500) is True
    # deep rollback, auto-recovery explicitly disabled -> refused
    assert rollback_allowed(n, 900) is False
    # deep rollback, auto-recovery enabled but consensus insufficient -> refused
    n.rollback_consensus = True
    n.peers = _Peers(size=2, pct=90)    # too few peers
    assert rollback_allowed(n, 900) is False
    n.peers = _Peers(size=5, pct=50)    # majority too weak
    assert rollback_allowed(n, 900) is False
    n.peers = _Peers(size=1, pct=100)   # a single (possibly malicious) peer cannot force a deep reorg
    assert rollback_allowed(n, 900) is False
    # anti-sybil gate: enough peers + strong majority BUT no proven peers (fresh sybil flood) -> refused
    n.peers = _Peers(size=5, pct=80, reputable=0)
    assert rollback_allowed(n, 900) is False
    # deep rollback with a strong supermajority over enough peers INCLUDING proven ones -> AUTO-RECOVER
    n.peers = _Peers(size=5, pct=80, reputable=2)
    assert rollback_allowed(n, 900) is True


# --- frozen consensus serialization boundary (doc/29) ------------------------------------

def test_consensus_signature_buffer_is_frozen():
    import bismuth_serialize
    # The exact bytes a transaction signature is computed over. Changing this forks the network.
    buf = bismuth_serialize.signature_buffer("1500000000.00", "sender", "recipient",
                                             "1.00000000", "op", "data")
    assert buf == b"('1500000000.00', 'sender', 'recipient', '1.00000000', 'op', 'data')"


def test_consensus_block_hash_is_frozen():
    import hashlib
    import bismuth_serialize
    txs = [("1500000000.00", "a", "r", "0.00000000", "sig", "pk", "0", "of")]
    prev = "0" * 56
    # must equal the canonical legacy formula exactly
    assert (bismuth_serialize.block_hash(txs, prev)
            == hashlib.sha224((str(txs) + prev).encode("utf-8")).hexdigest())


# --- hf2 post-fork BINARY serialization (doc/29) — pin the v2 codec so it can't drift either --------

def test_consensus_signature_buffer_v2_is_frozen():
    import bismuth_serialize
    # canonical LE binary pre-image (doc/41 v0x02):
    # MAGIC|VERSION|ts_cs(u64)|amount(u64)|lp(addr,recip,u8)|FLAGS(u8)|lp(op,u32)|lp(of,u32) — op/of omit-when-empty
    buf = bismuth_serialize.signature_buffer_v2(150000000000, "Bis1aaaa", "bbbb",
                                                100000000, "vm:call", "x")
    assert buf.hex() == ("b202005cb2ec2200000000e1f5050000000008426973316161616104626262620307000000"
                         "766d3a63616c6c0100000078")
    assert buf[0] == bismuth_serialize.V2_MAGIC and buf[1] == bismuth_serialize.V2_VERSION
    # omit-when-empty: a tx carrying neither operation nor openfield ends in a single cleared FLAGS byte
    assert bismuth_serialize.signature_buffer_v2(150000000000, "a", "b", 100000000, "", "")[-1] == 0x00


def test_consensus_tx_id_v2_is_frozen():
    import bismuth_serialize
    assert (bismuth_serialize.tx_id_v2(150000000000, "Bis1aaaa", "bbbb", 100000000, "vm:call", "x")
            == "ce9a23d510cda2145ac8b7c629be7d21517701a4b49bb433ef02845c912a3dd6")


def test_v2_and_legacy_preimages_cannot_alias():
    # a v2 pre-image starts with 0xB2; a legacy one starts with ASCII '(' (0x28) — so even an un-gated
    # mixup can never produce the same bytes for the two encodings.
    import bismuth_serialize
    v2 = bismuth_serialize.signature_buffer_v2(150000000000, "a", "b", 100000000, "op", "d")
    legacy = bismuth_serialize.signature_buffer("1500000000.00", "a", "b", "1.00000000", "op", "d")
    assert v2[0] == 0xB2 and legacy[0] == 0x28 and v2 != legacy


def test_consensus_block_hash_v2_is_frozen():
    import bismuth_serialize
    # doc/41: the LAST tx is the coinbase — its sig/pubkey slots carry the committed MINING HEADER
    # (nonce, commitment). A lone tx is therefore treated as that coinbase; pinned to the v0x02 value.
    txs = [("1500000000.00", "a", "r", "0.00000000", "sig", "pk", "0", "of")]
    h = bismuth_serialize.block_hash_v2(txs, "ab" * 32)   # 64-hex post-fork parent
    assert h == "7237e4d3264524509b2f8bf365fd8cf1960a3728b59735d46047c179df3da74a"
    assert len(h) == 64


def test_consensus_block_hash_v2_coinbase_commits_mining_header():
    """doc/41: the coinbase repurposes its sig/pubkey slots as the MINING HEADER — slot[4]=PoW nonce,
    slot[5]=commitment ("vmsr"<root>[+vote]). Both are COMMITTED to the block hash (so neither can be
    ground/forged), while operation+openfield become free-form miner data. Frozen vector pins the form."""
    import bismuth_serialize as B
    normal = ("1500000000.00", "a", "r", "1.00000000", "sig1", "pk1", "op", "of")
    cb = ("1500000000.00", "miner", "miner", "0.00000000", "NONCE1", "vmsrROOT", "", "")
    h = B.block_hash_v2([normal, cb], "ab" * 32)
    assert h == "c60bc7acad1a4e822812b7ed1d8b952eba162bcac43c0c403459d9bf815b9f67"
    # the coinbase nonce (slot[4]) is now COMMITTED -> changing it changes the hash
    assert B.block_hash_v2([normal, ("1500000000.00", "miner", "miner", "0.00000000", "NONCE2", "vmsrROOT", "", "")],
                           "ab" * 32) != h
    # the mining commitment (slot[5]) is now COMMITTED -> changing it changes the hash
    assert B.block_hash_v2([normal, ("1500000000.00", "miner", "miner", "0.00000000", "NONCE1", "vmsrOTHER", "", "")],
                           "ab" * 32) != h
    # a NON-coinbase tx's signature still affects the hash
    assert B.block_hash_v2([("1500000000.00", "a", "r", "1.00000000", "sigX", "pk1", "op", "of"), cb],
                           "ab" * 32) != h


def test_block_hash_dispatch_selects_by_height():
    # the load-bearing pre-fork-byte-identity guarantee: below fork_height (or fork_height None) the
    # block hash is the frozen legacy sha224; at/after it is block_hash_v2.
    import bismuth_serialize
    txs = [("1500000000.00", "a", "r", "0.00000000", "sig", "pk", "0", "of")]
    prev = "ab" * 32
    legacy = bismuth_serialize.block_hash(txs, prev)
    v2 = bismuth_serialize.block_hash_v2(txs, prev)
    assert bismuth_serialize.block_hash_at(99, 100, txs, prev) == legacy
    assert bismuth_serialize.block_hash_at(100, 100, txs, prev) == v2
    assert bismuth_serialize.block_hash_at(100, None, txs, prev) == legacy


def test_tx_id_dispatch_selects_by_height():
    # Stage 2 codec (dormant): the canonical txid is tx_id_v2 (binary/integer pre-image) at/after the fork,
    # and the legacy string-buffer tx_id below it (or with fork_height None).
    import bismuth_serialize as b
    ts, amt = "1500000000.00", "1.00000000"
    args = (ts, "Bis1aaaa", "bbbb", amt, "vm:call", "x")
    v2 = b.tx_id_v2(150000000000, "Bis1aaaa", "bbbb", 100000000, "vm:call", "x")
    legacy = b.tx_id(*args)
    assert b.tx_id_at(100, 100, *args) == v2
    assert b.tx_id_at(99, 100, *args) == legacy
    assert b.tx_id_at(100, None, *args) == legacy
