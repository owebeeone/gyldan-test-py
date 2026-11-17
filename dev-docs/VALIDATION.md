# Catalogue and layer qualification

Validated 17 November 2026 against installed Core Py, Test Py and Python object
layer wheels. All five GCI environments passed Debug and Release configurations
in parallel. Each Unix configuration passed 169 pytest cases; each Windows
configuration passed 168 with the real-fork case skipped. The process-marker
fork guard still runs on Windows. Python 3.12 minimum-version checks also pass
with warnings treated as errors: 168 passed, one fork skip.

| Environment | Test interpreter | Configurations |
| --- | --- | --- |
| Linux x86-64 under WSL | Python 3.14.4 | Debug, Release |
| Raspberry Pi Linux ARM64 | Python 3.13.5 | Debug, Release |
| macOS ARM64 | Python 3.14.3 | Debug, Release |
| Windows x86-64 | Python 3.15.2 | Debug, Release |
| Additional Windows x86-64 environment | Python 3.14.0rc3 | Debug, Release |

The additional Windows interpreter is a release candidate. Intel macOS was not
qualified. Configuration labels come from the existing GCI bridge; no native
Python extension is compiled. Each configuration builds all three wheels,
installs them in isolation, checks dependencies and clean imports, verifies
the generated object-layer artifact and runs all three suites.

New shared cases cover empty/one/many database inventories, names and selectors,
read-only and independent sessions, per-handle writers, explicit per-layer
history and fixed bounds, ordered parents, tombstones, explicit merge targets,
derived lookup and raw absence defaults. Provider cases cover complete
inventory selection, retained diagnostics, duplicate-root claims, writer
fixture cleanup and allocation-failure atomicity. Two independent 700-operation
Query traces cover simultaneous transactions, seven-layer trees, full/selected
merges, mixed typed values and keys, NaNs, fixed queries and property history.
A dedicated regression prevents full-version reads from escaping an active
transaction's captured ancestor bounds.

Runtime, test and build files were compared byte for byte with the final GCI
snapshot. Ruff checks pass. The catalogue is in memory: these results do not
prove native directory scanning, persistent recovery or interprocess locking.
See [the API](../../gyldan-core-py/dev-docs/CATALOG_AND_HISTORY_API.md) for its
contract and remaining native-provider boundary.

## Earlier foundation validation

The expanded object-layer qualification is recorded in
[gyldan-python validation](../../gyldan-python/dev-docs/VALIDATION.md).
The results below retain the original foundation-run scope.

Validated 17 November 2026 against the installed Core Py and Test Py wheels.

| Environment | GCI configurations | Result |
| --- | --- | --- |
| Linux x86-64 under WSL | Debug, Release | Passed |
| Raspberry Pi Linux ARM64 | Debug, Release | Passed |
| macOS ARM64 | Debug, Release | Passed |
| Windows x86-64, first host | Debug, Release | Passed |
| Windows x86-64, second host | Debug, Release | Passed |

GCI sent one source snapshot to the targets and ran them in parallel. Each
configuration built both pure-Python wheels, installed them in an isolated
environment, ran `pip check`, checked clean runtime imports and ran both pytest
suites. The aggregate CTest check contains 68 pytest cases: 68 pass on Unix;
67 pass and the real-fork case is skipped on Windows. A process-marker test
also covers the fork guard where real fork is unavailable. Debug/Release are
the existing GCI harness labels; no native Python extension is compiled.
An Intel macOS interpreter was not tested; the ARM64 run does not imply Intel
or Rosetta qualification. CMake's compiler architecture is not Python's runtime
architecture.

The shared suite covers an independent seeded seven-handle model in both
child-mode arrangements, repeated staged/committed writes, rollback, selected
merge, live/fixed reads and retained full versions. Focused cases cover required
and default reads, keyed absence, numeric/NaN semantics, typed keys, float payload
bits, schema inheritance/conflicts, recursive references/descriptors and pending
class-metadata unavailability. Fault fixtures cover atomic helper/commit failure
and retained unread state after an injected commit I/O error. They do not prove
native durability or crash recovery.

The same suites also pass on the Python 3.12 minimum with warnings treated as
errors. Ruff checks pass. Runtime, build and test files were compared byte for
byte with the successful GCI snapshot after the final run. Subsequent changes
were documentation only.

Core Py's standalone wheel/install/value checks also passed through GCI on
WSL in both configurations.

The remaining limits in [IMPLEMENTATION.md](IMPLEMENTATION.md) still apply.
The later qualification above adds explicit per-layer history and the promoted
APIs. Native provider integration remains separately required.
