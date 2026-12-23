# 30 — The ledger checkpoint

Settled history is **data**, not something to validate again. One record in the code
(`ledger_checkpoint.MAINNET`) commits to every ledger row up to a height. Below it a ledger is compared with the
record. Above it every block is judged by the consensus rules. No block belongs to both, and there are no exceptions
inside either.

## Why

Early mainnet cannot be re-derived from today's rules. Fees and rewards followed schedules that changed several times,
some blocks were stored in another order than they were hashed in, some hold openfields above the later limit, and a
few were edited by hand (coin rescues, fixes around a fork). Teaching the validator each of these cases puts code for
blocks nobody will ever produce again into the path that decides about new ones.

A block hash is not enough either: it covers neither the fee nor the reward of a transaction, and balances come from
both. The checkpoint digest covers every stored column.

## The record

| field | meaning |
|---|---|
| `height`, `block_hash` | the checkpoint block |
| `difficulty` | the difficulty recorded for it, which the controller continues from |
| `digest` | commits to all rows of blocks `1..height`, in stored order |
| `fork_height` | the hf2 activation height, once that is at or below the checkpoint |

The digest is a chain of blake2b-256: `state = H(state ‖ H(block rows))`, starting from 32 zero bytes. Amounts, fees
and rewards enter as integer units, so the storage mode does not matter. Because it is a chain, the digest of a longer
history is computed from the previous record without reading what that record covers.

Ledgers of older versions also hold 16 rows at height 0 ("salvage"), manual balance corrections from 2017-2018 that
belong to no block. They are not part of the history here, so nine dormant addresses show another balance than on
such a node.

Only mainnet has a checkpoint. Testnet and regnet start from the genesis block. A private chain can set
`node.ledger_checkpoint`.

## How a node uses it

* **Opening** (`node_init.open_ledger`): a ledger must hold the checkpoint block, by hash. Without one the node
  installs a peer's snapshot and keeps asking until a peer has a valid one.
* **Snapshot** (`snapshot_p2p`, [43](43-p2p-snapshot.md)): the digest is recomputed over the whole download. Blocks
  above the checkpoint are dropped and arrive through the ordinary sync, so there is one validator for new blocks.
* **Finality** (`ledger_checkpoint.floor`): no rollback reaches the checkpoint block. `DbHandler.rollback_under`
  refuses it whoever asks; fork resolution ([47](47-fork-resolution.md)), the difficulty self-heal
  ([35](35-difficulty-divergence-selfheal.md)) and `rollback_to` stop above it.
* **`verify = true`** (`node.verify`): recomputes the digest of the node's own ledger and checks every signature above
  the checkpoint. `replay_verify.py` re-hashes blocks, from the checkpoint by default.

A mainnet node cannot sync from block 1. Peers do not serve history that deep over the block protocol anyway.

## Moving it up

The nearer the checkpoint is to the tip, the less a fresh node has to sync. Move it with a release:

```bash
python3 tools/make_checkpoint.py static/blockstore-ledger.db <height>
```

It prints the new record, extending the digest from the current one. Choose a height far below the tip: every node
that upgrades treats it as final. Compare the output of two nodes that were synced independently. `--from-genesis`
reads the whole ledger and thereby proves the current record too. Pass `--fork-height` once hf2 is active at or below
the height.

## Manual deep rollback: the `rollback_to` file

Automatic rollbacks are gated ([14](14-known-issues-and-improvements.md)). To rewind a node by hand, write a height into a file
`rollback_to` in the node directory. The node rolls back to it once, deletes the file and syncs forward. A height
below the checkpoint is raised to it.

Tests: `tests/test_snapshot_verify.py`.
