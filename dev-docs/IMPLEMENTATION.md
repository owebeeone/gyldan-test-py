# Reference implementation

The first implementation is an installable `gyldan_testing` package exporting
only `MemoryStorage`. Runtime dependencies are `gyldan-core-py` and the Python
standard library. The MacBook probe was inspected as reference material; its
scratch directories and alternate indexing backends were not copied.

## Public object-layer additions

Test Py now implements Core Py PYC-43/PYC-44, including public session close,
runtime membership tokens, state inspection, keyed enumeration/removal, own
definitions, snapshots, schema/instance descriptions and combined readings.
See [the shared API](../../gyldan-core-py/dev-docs/OBJECT_LAYER_API.md).
Readings can reuse a matching cached result without fetching a scalar again;
misses include defaults and cold-reference class metadata in one captured view.
The evaluator consumes the one shared Python Query AST directly. Query keys
retain their kinds, and a wrapped no-key selector retains scalar semantics.

## Delivered behavior

- One immutable publication history per unit, with append-ordered slot events
  and standard-library bisect lookup; no B+ tree/dictionary backend choice.
- Per-unit change counters and complete ancestry `Version` values. Transactions
  pin their starting parent view; COW children pin their creation-time ancestry,
  while overlays capture current ancestry between operations.
- Private changed-slot staging, tombstones, rollback, no-change commits and
  preparation-before-publication. Store properties are unit-local and historical.
- UUID identities, injectable deterministic ID generation, shared built-in
  fixtures, named errors and per-unit nonblocking writer guards. Short registry
  locks coordinate view capture/publication, not whole application transactions.
- Schema stored as ordinary properties, inherited definitions with diamond
  deduplication, cycle/conflict checks, shared definition revision, required/default
  reads and atomic builders/helpers.
- Full/selected child-to-parent merge with recursive creation/reference
  dependencies, retained IDs and one atomic destination commit. Selected merges
  can restore an inherited COW value over a newer parent value.
- Scan evaluation of the Core Py condition tree, exact integer/real comparisons,
  NaN nonmatches, distinct absence/null/null-reference, typed keyed selectors and
  owned recursive schema metadata. Predicates see staged values; class metadata
  uses the transaction's starting committed schema. Pending concepts explicitly
  lack class metadata until committed. Returned instances retain their original
  handle; retained cursors freeze membership/metadata, not later property reads.

Root naming and bootstrap install together. Separate private session fixtures
exercise owner sharing, writer contention, session invalidation and process
guards without adding public store/folder methods. A memory owner never simulates
durable publication, journal replay, rebuilding or uncertain disk commits.

## Validation

See [the platform results](VALIDATION.md) for the completed GCI qualification.

Tests include Core Py's reusable provider suite, independent seeded seven-layer
models, mixed key and float-bit cases, historical defaults, snapshot distinctions,
schema cycles/diamonds, recursive references/descriptors, preparation failure,
writer guards, outcomes, deterministic replay and session/fork checks.

`tools/check.py BUILD_DIRECTORY` builds both sibling wheels, installs them into
an isolated environment, checks dependencies and a clean runtime import, then
runs both test suites against installed packages. Source import paths are removed
from subprocess environments. A CMake/CTest bridge lets the current C++-oriented
GCI runner transport and invoke these checks; CMake compiles no Python extension
and is not required to install either package. Debug/Release in this bridge are
GCI configuration labels, not different Python compilation modes.

## Explicit first-version limits

Cross-layer `previous` and property-history iteration return the named
`unsettled_cross_layer_history` refusal when they need the still-open Core policy.
Same-layer history works. The selected merge dependency policy is implemented
and tested for new schema/referenced instances, but its final provider-wide
acceptance remains a contract handshake. Exact-concept lookup retains the
baseline; derived instances are included in listing and condition queries.

The deferred catalogue and folder opening/provider APIs are not supplied;
the required object-facing APIs are now provided under PYC-43.
No persistence or interprocess sharing is claimed. Native durability, OS fault
and rebuild checks remain native-provider work. This is a working first version,
not a declaration that every TPY/PYC acceptance row is complete.
