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


def test_backfill_alias_order_matches_on_block(tmp_path):
    # live: on_block per committed block
    live_ctx = _ctx(tmp_path, "live")
    live = _load_plugin()
    live.setup(live_ctx)
    for h in sorted(BLOCKS):
        live.on_block(h, BLOCKS[h])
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
