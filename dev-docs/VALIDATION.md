# First-version validation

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
Cross-layer history policy, native provider integration and deferred APIs are
not converted into completion claims by this validation.
