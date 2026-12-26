"""
Review pass 2 (storage / plugins): regressions for the tokens_aliases plugin store found after 68e109b7.

  * backfill must project alias ops in the same order on_block does (ledger order), or a node that
    backfilled and one that followed the chain live disagree on who owns an alias;
  * a rollback must never move a store anchor FORWARD (it would make the next backfill skip history).
Node-free: a real PluginContext over a temp LMDB ledger.
"""
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

pytest.importorskip("lmdb")

import importlib.machinery
import importlib.util

import block_store
import kvstore
import plugin_base


def _load_plugin():
    spec = importlib.machinery.PathFinder().find_spec("__init__", [os.path.join(ROOT, "plugins/tokens_aliases")])
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.TokensAliasesPlugin()


class _Log:
    def warning(self, *a, **k): pass
    def info(self, *a, **k): pass
    def error(self, *a, **k): pass


_LEDGERS = []


@pytest.fixture(autouse=True)
def _close_ledgers():
    yield
    while _LEDGERS:
        block_store.close_ledger(_LEDGERS.pop())


def _ctx(tmp_path, name):
    ledger_path = str(tmp_path / name / "ledger.db")
    os.makedirs(os.path.dirname(ledger_path), exist_ok=True)
    store_dir = kvstore.store_path(ledger_path, "blockstore")
    _LEDGERS.append(store_dir)
    store = block_store.open_ledger(store_dir, map_size=64 * 1024 * 1024)
    return plugin_base.PluginContext(logger=_Log(), data_dir=str(tmp_path / name / "pdata"),
                                     ledger_path=ledger_path, config=None, is_regnet=True, ledger=store)


def _row(bh, addr, recip, sig, op, openfield, reward=0):
    return [bh, 1000 + bh, addr, recip, "0", sig, "pk", "bhash", "0", reward, op, openfield]


BLOCKS = {
    1: [_row(1, "A", "A", "s1", "", "alias=x")],          # legacy claim: A owns x
    2: [_row(2, "A", "A", "s2", "alias:free", "x")],      # A releases x
    3: [_row(3, "B", "B", "s3", "", "alias=x")],          # B claims the freed name
}


def _commit(ctx, blocks):
    for h in range(1, max(blocks) + 1):
        ctx.ledger.commit_block(h, "%040x" % h, [list(r) for r in blocks.get(h, [])])


def _feed(p, height, rows):
    """Commit the block (and empty ones up to it) to the plugin's ledger and hand each to the plugin, like digest."""
    for h in range((p.ctx.ledger.tip() or 0) + 1, height + 1):
        block = rows if h == height else []
        p.ctx.ledger.commit_block(h, "%040x" % h, [list(r) for r in block])
        p.on_block(h, block)


def test_backfill_alias_order_matches_on_block(tmp_path):
    # live: on_block per committed block
    live_ctx = _ctx(tmp_path, "live")
    live = _load_plugin()
    live.setup(live_ctx)
    for h in sorted(BLOCKS):
        _feed(live, h, BLOCKS[h])
    assert live.ti.alias_owner("x") == "B"

    # the same chain, projected by a historical backfill
    bf_ctx = _ctx(tmp_path, "backfill")
    _commit(bf_ctx, BLOCKS)
    bf = _load_plugin()
    bf.setup(bf_ctx)
    bf.backfill()
    assert bf.ti.alias_owner("x") == live.ti.alias_owner("x") == "B"
    live.teardown()
    bf.teardown()


def test_rollback_never_advances_an_anchor(tmp_path):
    # a store whose history was never backfilled (anchors at 0) is rolled back above its anchors: the
    # anchors must stay where they are, so the next backfill still projects the history below
    ctx = _ctx(tmp_path, "anchor")
    _commit(ctx, {5: [_row(5, "A", "A", "s_issue", "token:issue", "tokx:1000")],
                  6: [_row(6, "A", "A", "s_al", "", "alias=ax")], 20: []})
    p = _load_plugin()
    p.setup(ctx)                         # no backfill yet (it failed / has not run)
    ti = p.ti
    ti.tokens_rollback(11)
    ti.aliases_rollback(11)
    assert ti.token_anchor() == 0 and ti.alias_anchor() == 0
    p.backfill()
    assert ti.token_balance("tokx", "A") == 1000
    assert ti.addfromalias("ax") == "A"
    p.teardown()


def test_rollback_still_lowers_an_anchor_above_the_rollback(tmp_path):
    ctx = _ctx(tmp_path, "lower")
    p = _load_plugin()
    p.setup(ctx)
    p.ti.advance_anchors(30)
    p.ti.tokens_rollback(11)
    p.ti.aliases_rollback(11)
    assert p.ti.token_anchor() == 10 and p.ti.alias_anchor() == 10
    p.teardown()


# ------------------------------------------------------------------------- the store stays in step (4.7.0.3)
def _token_chain(n):
    """A issues at 2, then sends 1 to B in every third block: a wrong order or a skipped block shows."""
    return {2: [_row(2, "A", "A", "iss", "token:issue", "tokx:1000000")],
            **{h: [_row(h, "A", "B", "t%d" % h, "token:transfer", "tokx:1")] for h in range(3, n + 1, 3)}, n: []}


def _state(ti):
    with ti.store.txn() as txn:
        return {db: [(bytes(k), bytes(v)) for k, v in txn.iterate(getattr(ti, db))]
                for db in ("tokreg", "seen", "addrtok", "tokset", "alias_fwd", "alias_rev")}


def _live(tmp_path, blocks):
    p = _load_plugin()
    p.setup(_ctx(tmp_path, "reference"))
    for h in sorted(blocks):
        _feed(p, h, blocks[h])
    return p


def test_error_inside_a_batch_loses_and_skips_nothing(tmp_path, monkeypatch):
    chain = _token_chain(60)
    ref = _live(tmp_path, chain)
    p = _load_plugin()
    p.setup(_ctx(tmp_path, "x"))
    _commit(p.ctx, chain)
    monkeypatch.setitem(p._catch_up.__func__.__globals__, "BATCH", 10)
    real, calls = p.ti.apply_transfer, []

    def flaky(*a):
        calls.append(a[0])
        if len(calls) == 10:
            raise OSError("disk")
        return real(*a)
    monkeypatch.setattr(p.ti, "apply_transfer", flaky)
    with pytest.raises(OSError):
        p.backfill()
    assert p._anchor() == p.ti.indexed_height() == 20            # block 30 failed: 21..30 are not in at all
    _feed(p, 61, [])                                             # the next block closes the gap
    p._worker and p._worker.join()
    assert p._anchor() == 61 and _state(p.ti) == _state(ref.ti)
    p.teardown()
    ref.teardown()


def test_failed_store_rollback_is_made_up_for(tmp_path):
    p = _live(tmp_path, _token_chain(30))
    p.ctx.ledger.rollback(20)                                    # the store never heard of it
    _feed(p, 21, [_row(21, "A", "C", "other", "token:transfer", "tokx:5")])
    assert p.ti.token_balance("tokx", "B") == 6 and p.ti.token_balance("tokx", "C") == 5
    assert p._anchor() == p.ti.indexed_height() == 21
    p.teardown()


def test_long_history_is_projected_in_the_background_across_a_rollback(tmp_path, monkeypatch):
    chain = _token_chain(300)
    p = _load_plugin()
    p.setup(_ctx(tmp_path, "x"))
    _commit(p.ctx, chain)
    glob = p._catch_up.__func__.__globals__
    monkeypatch.setitem(glob, "BATCH", 5)
    monkeypatch.setitem(glob, "INLINE", 10)
    p.backfill()
    worker = p._worker
    p.ctx.ledger.rollback(200)
    p.ti.tokens_rollback(201)
    p.ti.aliases_rollback(201)
    for h in range(201, 231):
        _feed(p, h, [_row(h, "A", "C", "n%d" % h, "token:transfer", "tokx:1")])
    for t in (worker, p._worker):
        t and t.join()
    assert p._anchor() == 230
    assert p.ti.token_balance("tokx", "B") == 66 and p.ti.token_balance("tokx", "C") == 30
    p.teardown()


def test_names_that_fit_no_key_are_skipped(tmp_path):
    long = "n" * 600
    p = _live(tmp_path, {1: [
        _row(1, "A", "A", "i1", "token:issue", long + ":5"), _row(1, "A", "A", "i2", "token:issue", ":5"),
        _row(1, "A", "A", "i3", "token:issue", "nosupply"), _row(1, "A", "B", "t1", "token:transfer", long + ":1"),
        _row(1, "A", "B", "t2", "token:transfer", ""), _row(1, "A", "A", "a1", "", "alias=" + long),
        _row(1, "A", "A", "a2", "", "alias="), _row(1, "A", "A", "a3", "alias:free", long),
        _row(1, "A", "A", "a4", "alias:transfer", "B"), _row(1, "A", "A", "a5", "alias:register", "ok")]})
    assert p.ti.tokens_list() == [] and p.ti.aliases_of("A") == ["ok"] and p._anchor() == 1
    p.teardown()


def test_store_of_an_older_version_resumes_at_its_lower_anchor(tmp_path):
    chain = _token_chain(30)
    p = _live(tmp_path, chain)
    want = _state(p.ti)
    with p.ti.store.txn(write=True) as txn:                      # an interrupted run: transfers missing, anchor high
        txn.put(p.ti.meta, b"version", b"2")
        txn.put(p.ti.meta, b"alias_anchor", b"0")
        for h in range(3, 10, 3):
            txn.delete(p.ti.seen, b"t%d" % h)
    p.ti.close()
    p.setup(p.ctx)
    p.backfill()
    assert _state(p.ti) == want and p.ti.token_balance("tokx", "B") == 9
    p.teardown()
