# Ported regression suites

These four files come from a downstream agent adapter that carried the sync fixes as a `Sandbox`
subclass. Their `check()` cases are kept verbatim; only the import header changed (`_shim.py` maps
the old module names onto this SDK). Each deviation is marked `PORTED:` / `DEVIATION:` / `LEFT IN THE
ADAPTER:` in the file. They need GNU tar/find/touch/xargs (run them on Linux or in a Linux container).

| File | Kept checks | Left in the adapter (reason) | Deviations |
|---|---|---|---|
| `test_lean_sync.py` | 10 | 2: claim record written / removed (the adapter's sweeper protocol) | push body read from the SDK core |
| `test_pullback_ctime.py` | 23 | 0 | envelope fixture adds the final `checksums` member |
| `test_pullback_bounded.py` | 69 | 2: claim record before / after a retained close (sweeper protocol) | `checksums` member in fixtures; the "old path" baseline is this SDK's 0.4.x core (`_baseline_core_040.py`); a directory-only transfer is ACKed by the host after applying it (`['PULL','MV']`, was `['PULL']`), so a host type conflict never advances the mark; retention TTL and the output note are opt-in (`agent_sandbox_pull_retain_ttl`, `agent_sandbox_pull_note`) and turned on here |
| `test_exec_code_sandbox.py` | 21 | 0 | none |

Not ported (adapter-only): the lazy-claim and hibernation suites drive the adapter's terminal environment
(routed commands, file-tool middleware, its session snapshot and the claim-record sweeper handshake).
The SDK parts they rely on are covered here and in `tests/hibernate_unit.py`.

Run: `python3 tests/ported/<file>.py` (exit 0 = all checks ok).
