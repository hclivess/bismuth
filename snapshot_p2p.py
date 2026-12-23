"""doc/43 — peer-to-peer ledger snapshot (decentralized rapid bootstrap), DB-DIRECT from the LMDB ledger.

The ledger is ONE LMDB environment (``block_store.BlockStore``); a snapshot is that whole env. It is
generated ON DEMAND straight from the live database and streamed to the requester — no pre-built file, no
operator cron, and no doubled copy of the ledger on disk. LMDB's ``env.copyfd`` writes an MVCC-consistent,
compacted image directly to the response socket, consistent even while the node keeps writing. Both halves
are ON by default:

  * SERVE  (``node.snapshot_serve``): ``GET /api/snapshot/info`` reports ``{db_direct, height, tip_hash}``
    read O(1) from the live ledger's tip; ``GET /api/snapshot`` streams the env image via copyfd.
  * FETCH  (``node.bootstrap_p2p``): a fresh node picks the highest-height peer, streams the env into a
    temporary dir next to its ledger, and PROVES it before ``chain_ops.bootstrap`` swaps it in.

Trust model: nothing in the stream is believed. ``_download`` bounds size, disk and time; then, in a child
process (a malformed env may crash liblmdb, not the node), ``prove_snapshot``
  * re-hashes every block from genesis, so the hardcoded checkpoints commit the whole history below them,
  * checks what the block hash does not commit (fee / reward columns, the hash and public-key indexes),
  * derives the hf2 lock-in from the chain itself (no sidecar is ever taken from a peer),
  * rebuilds every derived index, balances included, from the proven blocks.
On mainnet it also re-checks proof of work, difficulty and signatures of every block above the last checkpoint
(``_prove_recent``), so a forged chain up there costs as much work as the real one. Other peers must say
which of two worked chains is the network's: a near-tip hash is cross-checked with them
(``corroborate``). ``sync_from_genesis`` is the path that validates every block above the trusted prefix.
"""
import functools
import json
import os
import shutil
import statistics
import time
import urllib.request

import mainnet_history

MAX_SNAPSHOT_BYTES = 64 * 1024 ** 3   # hard cap on a streamed env (``node.snapshot_max_bytes`` overrides)
DISK_RESERVE = 2 * 1024 ** 3          # free space a download must always leave
MIN_RATE = 256 * 1024                 # bytes/s a snapshot stream must average once RATE_GRACE_S has passed
RATE_GRACE_S = 120
MAX_ATTEMPTS = 3                      # snapshot sources tried before giving up
NEAR_TIP = 60                         # corroborate this far below the snapshot tip (past ordinary reorgs)
CORROBORATORS = 12                    # peers asked about the near-tip hash
MIN_CONFIRM = 2                       # how many of them must have it, unless the operator named the source
DIFF_TOLERANCE = 3.0                  # |our tip difficulty - peers' median| a snapshot may show
MONEY_SLACK = 1.0                     # BIS, see _money_deviation; the real chain has none
PROOF_BATCH = 2000


class SnapshotRefused(ValueError):
    pass


def _ledger(node):
    """The node's ledger ``BlockStore`` (``node.ledger``; ``node.block_store`` is the same object)."""
    return getattr(node, "ledger", None) or getattr(node, "block_store", None)


# --- DB-direct serve (doc/43 stage 2: on-demand, no pre-built file) --------------------------------
def db_snapshot_info(node):
    """The manifest for a DB-DIRECT snapshot served straight from this node's live LMDB ledger, or ``None``
    if the node has no ledger open yet (or it is empty) — then there is nothing to serve. Reads only the
    store's tip — O(1), no scan, no file. The tip block_hash lets a fetcher fast-reject a truncated/forged
    stream (the history is proven separately: see the module docstring)."""
    bs = _ledger(node)
    if bs is None:
        return None
    try:
        tip = bs.tip()
        if tip is None:
            return None
        tip_hash = bs.block_hash(tip)
    except Exception:
        return None
    if tip_hash is None:
        return None
    return {"available": True, "db_direct": True, "format": "lmdb",
            "height": int(tip), "tip_hash": tip_hash}


def stream_db_snapshot(node, fileobj):
    """Stream the live ledger env as a consistent, compacted MVCC image to ``fileobj`` (the response
    socket) — no pre-built file, no doubled copy on disk. The caller MUST have flushed any buffered
    bytes (HTTP headers) on ``fileobj`` first; copyfd writes the raw fd."""
    _ledger(node).stream_snapshot(fileobj)


# --- fetch side (a bootstrapping node pulling from peers) ------------------------------------------
def _get_json(url, timeout, max_bytes=64 * 1024):
    req = urllib.request.Request(url, headers={"Accept": "application/json", "Accept-Encoding": "identity"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise SnapshotRefused(f"manifest exceeds {max_bytes} bytes")
    return json.loads(raw.decode("utf-8"))


def _download(url, dest, timeout, max_bytes=MAX_SNAPSHOT_BYTES, size=None, sha256=None):
    """Stream ``url`` into the NEW file ``dest``, bounded in size, disk use and time. The declared size
    (manifest ``size`` / Content-Length) and ``sha256`` (manifest) are enforced when the peer states them;
    the current DB-direct stream states neither, so its integrity rests on ``prove_snapshot``."""
    import hashlib
    req = urllib.request.Request(url, headers={"Accept-Encoding": "identity"})
    tmp = dest + ".part"
    digest, got, t0 = hashlib.sha256(), 0, time.monotonic()

    def free():
        return shutil.disk_usage(os.path.dirname(dest)).free - DISK_RESERVE

    with urllib.request.urlopen(req, timeout=timeout) as r:
        declared = r.headers.get("Content-Length")
        sizes = {int(v) for v in (declared, size) if v is not None}
        if len(sizes) > 1:
            raise SnapshotRefused(f"contradicting snapshot sizes {sorted(sizes)}")
        want = sizes.pop() if sizes else None
        if want is not None and (want <= 0 or want > max_bytes or want > free()):
            raise SnapshotRefused(f"declared size {want} exceeds the cap ({max_bytes}) or the free disk space")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "wb") as f:
            checked = 0
            while True:
                b = r.read(1 << 20)
                if not b:
                    break
                got += len(b)
                if got > (max_bytes if want is None else want):
                    raise SnapshotRefused(f"stream exceeds {max_bytes if want is None else want} bytes")
                if got - checked >= (64 << 20) or not checked:
                    checked = got
                    if free() < len(b):
                        raise SnapshotRefused("not enough free disk space for the snapshot")
                late = time.monotonic() - t0 - RATE_GRACE_S
                if late > 0 and got < late * MIN_RATE:
                    raise SnapshotRefused(f"peer too slow ({got} bytes in {int(late + RATE_GRACE_S)} s)")
                digest.update(b)
                f.write(b)
            f.flush()
            os.fsync(f.fileno())
    if want is not None and got != want:
        raise SnapshotRefused(f"truncated snapshot: {got} of {want} bytes")
    if sha256 and digest.hexdigest() != str(sha256).lower():
        raise SnapshotRefused("snapshot sha256 mismatch")
    os.replace(tmp, dest)
    return dest


def candidates(node):
    """(host, rest_port) peers to try. Explicit ``bootstrap_p2p_peers`` (["host:port", ...]) wins; otherwise
    best-effort from the known peers paired with this node's REST port (a homogeneous fleet)."""
    out = []
    for e in (getattr(node, "bootstrap_p2p_peers", None) or []):
        s = str(e)
        if ":" in s:
            h, p = s.rsplit(":", 1)
            try:
                out.append((h, int(p)))
            except ValueError:
                pass
    if out:
        return out
    port = int(getattr(node, "rest_api_port", 0) or 0)
    if port:
        peers = getattr(node, "peers", None)
        try:
            ips = list(getattr(peers, "peer_dict", {}).keys()) if peers else []
            if not ips and peers:                # at first boot only the peer file knows any peers
                ips = list(peers.peers_get(peers.peerfile).keys())
        except Exception:
            ips = []
        out = [(ip, port) for ip in ips[:20]]
    return out


def _discard_dir(dest_dir):
    try:
        if os.path.islink(dest_dir):
            os.unlink(dest_dir)
        else:
            shutil.rmtree(dest_dir)
    except OSError:
        pass


def _check_complete(dest_dir):
    """Every page the env's meta page refers to must be in the file: touching a missing one through the map
    is a SIGBUS, not an error."""
    import lmdb
    env = lmdb.open(dest_dir, readonly=True, lock=False, max_dbs=0)
    try:
        need = (env.info()["last_pgno"] + 1) * env.stat()["psize"]
    finally:
        env.close()
    have = os.path.getsize(os.path.join(dest_dir, "data.mdb"))
    if have < need:
        raise SnapshotRefused(f"truncated env: {have} of {need} bytes")


def _check_tip(bs, info):
    """The env must be the advertised one. Returns ``(height, hash, tip difficulty)`` for ``corroborate``."""
    tip = bs.tip()
    if tip is None or int(tip) != int(info["height"]) or bs.block_hash(tip) != info.get("tip_hash"):
        raise SnapshotRefused("tip/height/hash mismatch")
    height = max(1, int(tip) - NEAR_TIP)
    return height, bs.block_hash(height), bs.difficulty(tip)


def _on_known_network(node):
    """Every real node carries its network flags; a bare stub without them has no genesis, checkpoints or
    reward schedule to prove a snapshot against."""
    return hasattr(node, "is_mainnet")


@functools.lru_cache(maxsize=1)
def _legacy_fork():
    import fork
    return fork.Fork()


def _base_reward(node, height):
    """The coinbase reward of a mainnet block without its fees, by the rules in force at the time, or None
    where no schedule is known."""
    if not getattr(node, "is_mainnet", False):
        return None
    if height <= mainnet_history.REWARD_RULES_END:
        return float(mainnet_history.base_reward(height))
    pow_fork = _legacy_fork().POW_FORK
    if height <= pow_fork:
        return 15 - height / 5e5 - 2.4
    return max(15 - (height - pow_fork) / 1100000 - 9.5, 0.5)


def _wire(row):
    """A stored row as the 8 fields its block was sent with."""
    import amounts
    return ("%.2f" % float(row[1]), str(row[2]), str(row[3]),
            amounts.from_units(row[4]) if amounts.LEDGER_INTEGER else "%.8f" % float(row[4]),
            str(row[5]), str(row[6]), str(row[10]), str(row[11]))


def _prove_recent(node, store, start, fork_height, progress=None):
    """Check timestamps, proof of work, difficulty records and signatures of the mainnet blocks above ``start``,
    the last checkpoint, with the digester's own code. Their hashes are proven already."""
    import logging
    import types
    from decimal import Decimal
    import block_limits
    import difficulty
    import digest
    import fork
    import tx_replay
    import validation_exceptions as ve
    from block_store import PubkeyView

    quiet = logging.getLogger("bismuth.snapshot")
    quiet.disabled = True
    view = types.SimpleNamespace(**{k: v for k, v in vars(node).items() if not k.startswith("_")})
    view.logger, view.fork_height = types.SimpleNamespace(app_log=quiet), fork_height
    view.pk_registry = PubkeyView(store)
    processor = digest.BlockProcessor(view, None, "snapshot")
    tip = int(store.tip())
    anchor = mainnet_history.CHECKPOINT_DIFFICULTY.get(start)
    diff = Decimal(str(store.difficulty(start) if anchor is None else anchor))
    for h in range(start + 1, tip + 1):
        window = difficulty.window_timestamps(store, h - 1)
        need = difficulty.next_difficulty(store, h - 1, diff, window, fork_height)[0]
        need = difficulty.recorded(max(need, difficulty.MIN_DIFFICULTY))
        if store.difficulty(h) is None or float(store.difficulty(h)) != need:
            raise SnapshotRefused(f"block {h}: recorded difficulty {store.difficulty(h)}, must be {need}")
        diff = Decimal(str(store.difficulty(h)))
        view.last_block, view.last_block_hash = h - 1, store.block_hash(h - 1)
        view.last_block_timestamp = (window[0].quantize(Decimal("0.01"))
                                     if tx_replay.content_check_active(node, h) else window[0])
        try:
            block = digest.Block(view)
            rows = [_wire(r) for r in store.get_block(h)]
            block.tx_count = len(rows)
            miner_tx, txs = processor.convert_transactions(rows, block)
            if fork.is_post_fork(fork_height, h):
                block_limits.check(block.transaction_list_converted)
            if miner_tx.q_block_timestamp <= view.last_block_timestamp and not ve.is_exempt(node, h, ve.TIMESTAMP):
                raise ValueError("not newer than its parent")
            digest.required_work_met(view, processor, block, miner_tx, txs[-1], (need,), False)
            processor.validate_transactions(txs, block, coinbase=True)
        except Exception as e:
            raise SnapshotRefused(f"block {h} is not valid: {e}") from e
        if progress and h % 500 == 0:
            progress(h, tip)


def _money_deviation(node, store, height, rows, fork_height):
    """The fee and reward columns feed every balance but are NOT part of the block hash, so the checkpoints
    say nothing about them: hold them to the consensus formulas. Returns by how much (BIS) the block departs
    from them; ``prove_snapshot`` tolerates MONEY_SLACK over the whole chain."""
    import amounts
    import essentials
    import fee_dynamics
    import fork
    mainnet = getattr(node, "is_mainnet", False)
    if mainnet and height in mainnet_history.REVERSED_BLOCKS and float(amounts.ledger_value(rows[0][9])):
        rows = rows[::-1]
    base_fee = None
    if len(rows) > 1 and fork.is_post_fork(fork_height, height):
        base_fee = fee_dynamics.next_base_fee(store, height - 1)
    fees = reward = deviation = 0.0
    for i, r in enumerate(rows):
        amount, fee, minted = (float(amounts.ledger_value(r[j])) for j in (4, 8, 9))
        if not (amount >= 0 and fee >= 0 and minted >= 0):
            raise SnapshotRefused(f"block {height}: negative or invalid amount, fee or reward")
        if minted:
            reward += minted
            deviation += fee
            continue
        if mainnet and height < mainnet_history.FEE_RULES_END:
            want = mainnet_history.fee(height, i, amounts.ledger_value(r[4]), str(r[11]), str(r[10]))
        else:
            want = essentials.fee_calculate(str(r[11]), str(r[10]), block=height, base_fee=base_fee,
                                            fork_height=fork_height)
        deviation += abs(fee - float(want))
        if not (mainnet and height < mainnet_history.FEES_CREDITED_FROM):
            fees += fee
    base = _base_reward(node, height)
    if base is None:
        deviation += max(0.0, reward - fees - 15 - 1e-5)
    else:
        deviation += max(0.0, abs(reward - fees - base) - 1e-5)
    return deviation


def prove_snapshot(node, store, progress=None):
    """Prove the blocks of an opened snapshot and return ``{"fork_height", "lock_in"}`` as derived from them.
    Raises ``SnapshotRefused`` on the first contradiction."""
    import hashlib
    import amounts
    import bismuth_serialize
    import fork
    import ledger_genesis
    import validation_exceptions
    from block_store import SCHEMA, _hk, _uh, _unpack

    if store.schema() != SCHEMA:
        raise SnapshotRefused(f"store schema {store.schema()}, need {SCHEMA}")
    tip = int(store.tip())
    checkpoints = {int(h): str(v) for h, v in validation_exceptions._checkpoints(node).items()}
    if checkpoints and tip < max(checkpoints):
        raise SnapshotRefused(f"tip {tip} is below the last checkpoint {max(checkpoints)}")
    if store.block_hash(1) != ledger_genesis.GENESIS_BLOCK_HASH:
        raise SnapshotRefused("another genesis block")
    # the cheap look first: a wrong chain that did not even forge the checkpoint rows
    for h, want in checkpoints.items():
        if store.block_hash(h) != want:
            raise SnapshotRefused(f"checkpoint {h} mismatch")
    if store.first() != 1 or store.count() != tip or store.store.stat(store.hashes)["entries"] != tip:
        raise SnapshotRefused("the block or hash index is not contiguous from genesis")

    pin = os.environ.get("BISMUTH_HF2_FORK_HEIGHT") or getattr(node, "hf2_fork_height", None)
    fork_height, lock_in, run = (int(pin or 0) or None), None, 0
    window = int(getattr(node, "fork_window", None) or fork.FORK2_WINDOW)
    boundary = int(getattr(node, "fork_boundary", None) or fork.FORK2_BOUNDARY)
    bury = int(getattr(node, "fork_bury", None) or fork.FORK2_BURY)

    prev, deviation = ledger_genesis.GENESIS_BLOCK_HASH, 0.0
    genesis = [str(v) for v in ledger_genesis.rows()[0]]
    for lo in range(1, tip + 1, PROOF_BATCH):
        batch = []
        with store.store.txn() as txn:
            for k, v in txn.range(store.blocks, start=_hk(lo), end=_hk(lo + PROOF_BATCH)):
                h, rec = _uh(k), _unpack(v)
                packed = {isinstance(e, (bytes, bytearray, memoryview)) for e in rec["t"]}
                rows = store._expand(txn, h, rec)
                at = txn.get(store.hashes, store._bh(rows[0][7])) if rows else None
                batch.append((h, rows, packed, None if at is None else _uh(at)))
        for i, (h, rows, packed, at) in enumerate(batch):
            if h != lo + i or not rows or at != h:
                raise SnapshotRefused(f"block {h}: missing, empty or wrongly indexed")
            stored = str(rows[0][7])
            if h == 1:
                r = rows[0]
                if len(rows) != 1 or [str(v) for v in r[2:4] + r[5:8] + r[10:]] != \
                        genesis[2:4] + genesis[5:8] + genesis[10:] or \
                        [amounts.ledger_value(r[j]) for j in (4, 8, 9)] != \
                        [amounts.ledger_value(genesis[j]) for j in (4, 8, 9)]:
                    raise SnapshotRefused("another genesis block")
                continue
            if any(str(r[7]) != stored for r in rows):
                raise SnapshotRefused(f"block {h}: rows of different blocks")
            if packed != {fork.is_post_fork(fork_height, h)}:
                raise SnapshotRefused(f"block {h}: stored in the wrong fork's format")
            computed = bismuth_serialize.block_hash_at(h, fork_height, [_wire(r) for r in rows], prev)
            if validation_exceptions.canonical_block_hash(node, h, computed) != stored:
                raise SnapshotRefused(f"block {h} does not hash to {stored}")
            if checkpoints.get(h, stored) != stored:
                raise SnapshotRefused(f"checkpoint {h} mismatch")
            deviation += _money_deviation(node, store, h, rows, fork_height)
            if not deviation <= MONEY_SLACK:
                raise SnapshotRefused(f"fees/rewards depart from the consensus formulas by more than "
                                      f"{MONEY_SLACK} BIS up to block {h}")
            prev = stored
            if lock_in is None:
                run = run + 1 if fork.has_fork_signal(rows[-1][11]) else 0
                if run >= window:
                    lock_in = h
                    if fork_height is None:
                        fork_height = fork.next_fork_boundary(h + bury, boundary)
        if progress:
            progress(min(tip, lo + PROOF_BATCH - 1), tip)

    with store.store.txn() as txn:               # a wrong mapping would corrupt blocks committed later
        n = -1
        for n, (k, pub) in enumerate(txn.iterate(store.pkr)):
            at = txn.get(store.pk, hashlib.blake2b(bytes(pub), digest_size=32).digest())
            if _uh(k) != n or at is None or _uh(at) != n:
                raise SnapshotRefused(f"public-key index entry {n} is wrong")
        if txn.count(store.pk) != n + 1:
            raise SnapshotRefused("the public-key index has stray entries")
    if getattr(node, "is_mainnet", False) and checkpoints:
        _prove_recent(node, store, max(checkpoints), fork_height, progress)
    recent = range(max(2, tip - 1500), tip + 1)
    if any(d is None or not 0 < float(d) < 1000 for d in (store.difficulty(h) for h in recent)):
        raise SnapshotRefused("missing or absurd difficulty records")
    return {"fork_height": fork_height, "lock_in": lock_in}


def _prove_and_rebuild(node, dest_dir, log=None):
    """The child-process half: prove the env, then replace every derived index with one built from it."""
    import ledger_genesis
    from block_store import SCHEMA, BlockStore

    last = [time.monotonic()]

    def progress(what):
        def report(h, tip):
            if log and time.monotonic() - last[0] >= 60:
                last[0] = time.monotonic()
                log.warning(f"Status: snapshot: {what} block {h} of {tip}")
        return report

    bs = BlockStore(dest_dir, readonly=True, sync=False)
    try:
        proof = prove_snapshot(node, bs, progress("proving"))
    finally:
        bs.close()
    bs = BlockStore(dest_dir, sync=False)
    try:
        bs.set_allocations(ledger_genesis.allocations(node))
        bs.reindex(fork_height=proof["fork_height"], progress=progress("indexing"))
        bs.set_schema(SCHEMA)
        bs.sync()
    finally:
        bs.close()
    return proof


def _isolated(fn, *args):
    """Run ``fn(*args)`` in a forked child and return its result; an exception or a crash there raises
    ``SnapshotRefused`` here."""
    import multiprocessing
    ctx = multiprocessing.get_context("fork")
    rx, tx = ctx.Pipe(duplex=False)

    def child():
        try:
            tx.send((True, fn(*args)))
        except BaseException as e:
            tx.send((False, f"{type(e).__name__}: {e}"))
        finally:
            tx.close()
            os._exit(0)                          # no inherited atexit handlers

    proc = ctx.Process(target=child, daemon=True)
    proc.start()
    tx.close()
    try:
        ok, result = rx.recv()
    except EOFError:
        proc.join()
        raise SnapshotRefused(f"the verifier died (exit code {proc.exitcode}): malformed env")
    finally:
        rx.close()
    proc.join()
    if not ok:
        raise SnapshotRefused(result)
    return result


def _header_hash(host, port, height):
    """The peer's block hash at ``height`` over REST, or None (unreachable / does not have the height)."""
    import rest_client
    try:
        for h in rest_client.fetch_headers(host, port, height, height, timeout=8):
            if int(h["block_height"]) == int(height):
                return str(h["block_hash"])
    except Exception:
        pass
    return None


def _socket_hash(node, host, port, height):
    """Same over the legacy socket protocol."""
    import fork_resolution as fr
    link = fr.PeerLink(host, int(port), proxy=fr._proxy_of(node))
    try:
        return link.hash_at(height) if link.alive else None
    except Exception:
        return None
    finally:
        link.close()


def _socket_peers(node, limit=CORROBORATORS):
    peers = getattr(node, "peers", None)
    try:
        known = dict(peers.peer_dict) or dict(peers.peers_get(peers.peerfile))
    except Exception:
        return []
    return [(ip, port) for ip, port in known.items() if ip != "127.0.0.1"][:limit]


def corroborate(node, near_tip, source, cands, log=None):
    """Ask other peers for their block hash just below the snapshot tip (``near_tip``, see _check_tip); refuse
    unless more of them confirm ours than contradict it, and at least MIN_CONFIRM do. Only a source the operator
    named may have fewer."""
    from concurrent.futures import ThreadPoolExecutor
    import rest_client
    height, ours, our_diff = near_tip
    rest = {}
    for host, port in cands:
        if host != source[0]:
            rest.setdefault(host, port)
    rest = dict(list(rest.items())[:CORROBORATORS])
    sockets = {h: p for h, p in _socket_peers(node) if h != source[0]}

    def ask(host):
        theirs = _header_hash(host, rest[host], height) if host in rest else None
        if theirs is None and host in sockets:
            theirs = _socket_hash(node, host, sockets[host], height)
        d = rest_client.get_difficulty(host, rest[host], timeout=8) if theirs == ours and host in rest else None
        return theirs, d

    hosts = list(dict.fromkeys(list(rest) + list(sockets)))
    with ThreadPoolExecutor(max_workers=8) as pool:
        answers = list(pool.map(ask, hosts))
    confirm = sum(1 for t, _ in answers if t == ours)
    contradict = sum(1 for t, _ in answers if t is not None and t != ours)
    if contradict and contradict >= confirm:
        raise SnapshotRefused(f"{contradict} peer(s) contradict and {confirm} confirm block {height}")
    if confirm < MIN_CONFIRM and not getattr(node, "bootstrap_p2p_peers", None):
        raise SnapshotRefused(f"only {confirm} other peer(s) could confirm block {height}, need {MIN_CONFIRM}")
    if not confirm:
        if log:
            log.warning(f"Status: snapshot: NO other peer could confirm block {height}; relying on the "
                        f"configured bootstrap peer {source[0]} for the blocks above the last checkpoint")
    diffs = [float(d["difficulty"]) for _t, d in answers if d]
    if len(diffs) >= 2 and abs(float(our_diff or 0) - statistics.median(diffs)) > DIFF_TOLERANCE:
        raise SnapshotRefused(f"tip difficulty {our_diff}, peers report {statistics.median(diffs)}")
    if log and confirm:
        log.warning(f"Status: snapshot: block {height} confirmed by {confirm} other peer(s)")


def _source_contradicts(node, host, port):
    """Cheap look before downloading gigabytes: does the source itself report another block at our last
    checkpoint? (A liar passes this; ``prove_snapshot`` is the check.)"""
    import validation_exceptions
    checkpoints = validation_exceptions._checkpoints(node)
    if not checkpoints:
        return False
    top = max(checkpoints)
    theirs = _header_hash(host, port, top)
    return theirs is not None and theirs != checkpoints[top]


def _verify_db_snapshot(node, dest_dir, info, source, cands, log=None):
    """All checks on a downloaded env. Returns the chain-derived fork facts; raises when it is refused."""
    from block_store import BlockStore

    def look():
        _check_complete(dest_dir)
        bs = BlockStore(dest_dir, readonly=True, sync=False)
        try:
            return _check_tip(bs, info)
        finally:
            bs.close()

    near_tip = _isolated(look)
    if not _on_known_network(node):
        return {}
    corroborate(node, near_tip, source, cands, log)
    if log:
        log.warning("Status: snapshot: proving every block and rebuilding the indexes (this takes a while)")
    return _isolated(_prove_and_rebuild, node, dest_dir, log)


def fetch_db_from_peers(node, cands, dest_dir, timeout=300, info_timeout=8):
    """Query each peer's ``/api/snapshot/info``, stream the highest-height DB-direct (LMDB) snapshot into
    ``<dest_dir>/data.mdb`` and prove it (module docstring); a refused source is dropped and the next one
    tried, up to MAX_ATTEMPTS. Returns ``(dest_dir, info)`` with the chain-derived ``fork_height`` /
    ``lock_in`` added to ``info``, else ``None`` with nothing left in ``dest_dir``. Never raises."""
    log = getattr(getattr(node, "logger", None), "app_log", None)
    offers = []
    for host, port in cands:
        try:
            info = _get_json(f"http://{host}:{port}/api/snapshot/info", info_timeout)
            if (info.get("available") and info.get("db_direct") and info.get("tip_hash")
                    and int(info["height"]) > 0):
                offers.append((int(info["height"]), host, port, info))
        except Exception:
            continue
    offers.sort(key=lambda o: -o[0])
    for height, host, port, info in offers[:MAX_ATTEMPTS]:
        _discard_dir(dest_dir)
        try:
            if _on_known_network(node) and _source_contradicts(node, host, port):
                raise SnapshotRefused("the peer is on another chain (checkpoint mismatch)")
            if log:
                log.warning(f"Status: DB-direct P2P snapshot from {host}:{port} (height {height}) — "
                            f"streaming + verifying")
            os.makedirs(dest_dir)
            _download(f"http://{host}:{port}/api/snapshot", os.path.join(dest_dir, "data.mdb"), timeout,
                      max_bytes=int(getattr(node, "snapshot_max_bytes", None) or MAX_SNAPSHOT_BYTES),
                      size=info.get("size"), sha256=info.get("sha256"))
            facts = _verify_db_snapshot(node, dest_dir, info, (host, port), cands, log)
            try:                                 # reader slots of this process, not part of the ledger
                os.unlink(os.path.join(dest_dir, "lock.mdb"))
            except OSError:
                pass
            return dest_dir, dict(info, **facts) if facts else info
        except Exception as e:
            _discard_dir(dest_dir)
            if log:
                log.warning(f"Status: snapshot from {host}:{port} refused: {e}")
    return None
