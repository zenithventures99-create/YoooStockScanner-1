# YoooStockScanner-1
Yooo

## Durability / snapshot backend swap

Project Artha keeps every mutation in a local SQLite ledger
(`artha/ledger.py`, WAL mode). The remote snapshot backend is selected by one
factory: `artha.ledger.get_snapshot_store(env)`.

* `GITHUB_TOKEN` present -> `GitHubStateStore` (repo from `GITHUB_REPOSITORY`,
  branch from `STATE_BRANCH`).
* otherwise -> `LocalStateStore` at `STATE_PATH`.

The scanner loads that backend exactly once at run start, hydrates a
`LedgerStore`, and writes `ledger.export()` back exactly once at run end (also
on early returns). Per-mutation writes never touch the network.

To swap GitHub for a free-tier database later, change **only**
`get_snapshot_store()`: return any object implementing
`load() -> (StateData, sha)` and `save(state, sha) -> bool`. No engine, parser,
report or scanner changes are required.

Quarantined bytes live in `quarantine/{sha256}.{ext}` with rows in the ledger;
reprocess them with `python scripts/reprocess_quarantine.py`. Verify the
append-only audit chain with `python scripts/verify_audit_trail.py`.
