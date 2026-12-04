# Reference implementation

The first implementation is an installable `gyldan_testing` package exporting
only `MemoryStorage`. Runtime dependencies are `gyldan-core-py`,
`gyldan-validator` and the Python standard library. The MacBook probe was
inspected as reference material; its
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
- Per-unit change counters and graph-shaped `Version` values. Transactions pin
  their starting capture. COW links retain their creation-time captures and
  overlay links follow live ancestry between operations. Only the first parent
  lists the child. Outside the receiver's local writes, slot reads select the
  causally maximal write and use ordered links to break ties. Version encoding
  constructs one memoized capture DAG without intermediate ancestor versions.
- Private changed-slot staging, tombstones, rollback, no-change commits and
  preparation-before-publication. Store properties are unit-local and historical.
- UUID identities, injectable deterministic ID generation, shared built-in
  fixtures, named errors and per-unit nonblocking writer guards. Short registry
  locks coordinate view capture/publication, not whole application transactions.
- Schema stored as ordinary properties, inherited definitions with diamond
  deduplication, cycle/conflict checks, shared definition revision, required/default
  reads and atomic builders/helpers. Multi-parent birth checks the combined
  effective concept ancestry before registry installation, including all-COW
  direct links, and reports `concept_cycle` on refusal. Single-parent birth
  retains its existing validation scope.
- Full and selected child-to-parent merge with recursive creation/reference
  dependencies, retained IDs and one atomic destination commit. A child with
  several parents requires an explicit direct destination. Selected merges can
  restore an inherited COW value over a newer parent value. The destination
  records the captured source as causal evidence.
- Selected-layer history is bounded by the branch occurrence. Effective history
  replays source changes at captured birth and transaction boundaries and retains
  its reconstruction in immutable receiver-bound entries. Integer and exact
  version reopening both enforce that retained capture's ancestry cutoff;
  a reconstruction before real birth cannot reopen a newer birth at change zero.
- Scan evaluation of the Core Py condition tree, exact integer/real comparisons,
  NaN nonmatches, distinct absence/null/null-reference, typed keyed selectors and
  owned recursive schema metadata. Predicates see staged values; class metadata
  uses the transaction's starting committed schema. Pending concepts explicitly
  lack class metadata until committed. Returned instances retain their original
  handle; retained cursors freeze membership/metadata, not later property reads.

Root naming and bootstrap install together. The public `MemoryCatalog` supplies independent sessions sharing one owner,
named create/list/open selectors, read-only mode and refusal/writer fixtures.
Private fixtures additionally exercise session invalidation and process guards. A memory owner never simulates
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

## Catalogue and layer additions

`MemoryCatalog(DatabaseCatalog)` models any number of named databases with
immutable inventory diagnostics. Creation installs its entry only after all
candidate allocations succeed. Every open selects from the complete inventory;
no-selector opens require exactly one database and duplicate-root UUID claims
are refused. Repeated sessions share committed publications and per-unit writer
guards; closing one leaves the others usable. Read-only sessions cannot mutate
or perform unit lifecycle operations. Public refusal and writer-reservation
fixtures set up unavailable-database and per-handle contention cases.

Explicit `layer_uuid` selects history, previous values, last changes and
property-history iteration. Changed-property enumeration uses the requested
publication and fixed views exclude later history. Ordered multiple parents
use first-parent precedence, retain tombstones and require a direct merge
destination. Child installation prepares every registry/list update before
publication and releases acquired guards after failures. Conflicting frozen
versions of a shared ancestor are refused rather than misrepresented.

Derived lookup is opt-in. Raw scalar absence can return a supplied default,
without substituting schema defaults or masking provider errors. Keyed store
writes retain the same typed keys as ordinary properties. ObjectHandle forwards
additional parents through this public Core Py API.

The common contract and examples are in
[Core Py's API addendum](../../gyldan-core-py/dev-docs/CATALOG_AND_HISTORY_API.md).

## Migration preflight

The reference provider implements read-only proposal preparation and
assessment. It pins committed ancestry and inherited overlay views under
the short owner lock, then projects detached schema slots and trials outside
that lock. COW boundaries remain anchored to creation. Trials stream Core Py
report rows, including blocking structural fallback conflicts, and use the
shared canonical evidence and token encoding. Each retained COW boundary
contributes a scan digest for its unchanged capture without trialing records.
Following a reference records the referenced record's existence. Accessing
its schema adds the captured graph to the read evidence.
The publisher must be idle. Independent read-only and fixed endpoints can
still assess their committed views. The callback guard covers report
cancellation decisions, transaction lifecycle, edits and builder buffers
across endpoints. Preflight creates no transaction attempts or publications.

## Live conversion

The reference provider stores transition definitions and receipts as ordinary
model records. A migrated read opens one receiving attempt or uses its caller's
attempt. Detached step results feed the next exact schema transition. Queries
and graph reads see the conversion before matching or projecting a record.
Commit retains the accepted values and their receipt. Rollback discards both.
Committed, fixed and retained captures can evaluate older records transiently.
The live-conversion tests seed application schema transitions through a private
fixture while guarded schema publication is under development.

## Provider limits

No persistence or interprocess sharing is claimed. Native directory scanning,
durability, OS fault and rebuild checks remain native-provider work. A memory
refusal fixture proves error propagation only. Native implementation agreement
on merge dependencies and the added APIs requires its own conformance runs.
