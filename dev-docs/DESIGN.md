# gyldan-test-py design

Status: 16 November 2026. First-build implementation design. This document
does not claim that code, packages or runtime tests already exist.

## Responsibility and boundary

This repository supplies one readable database implementation in ordinary
Python memory. It implements the complete model contract of
[gyldan-core-py](../../gyldan-core-py/dev-docs/DESIGN.md), so the Python object
layer and application tests run without a compiler, native extension, folder
or another process. Its other purpose is an independent reference against
which native behavior can be compared.

[REQUIREMENTS.md](REQUIREMENTS.md) is authoritative. The workspace
[brief](../../dev-docs/DESIGN_BRIEF.md) and
[dependency contracts](../../dev-docs/DEPENDENCY_CONTRACTS.md) govern this design
pass. Production imports are only `gyldan_core` and the Python standard
library. Python is 3.12 or later. `pytest` is a development dependency, never
imported by the runtime root. Install as `gyldan-test-py`, import as
`gyldan_testing`, and do not include it in the native product wheel.

An implementation agent may add this repository's Python package, tests,
packaging and documentation when implementation is authorized. It owns no
native interfaces, engine algorithms, generated classes, YIDL templates,
filesystem abstraction or persistence. C++/engine documents are semantic
references, not dependencies. This task changes documentation only.

Keep exactly one history representation and one implementation. Do not add
dictionary and tree backends, copy native data structures into Python, or
reuse the production engine's record-application code as the reference. The
deferred in-memory folder catalogue remains deferred (TPY-20 through TPY-23).
Neither a public `MemoryCatalog` stub nor filesystem-shaped opening methods
are needed to run the first-build semantic suite.

## Package and public contract

| Module | Responsibility |
| --- | --- |
| `gyldan_testing.__init__` | Export `MemoryStorage` and the small memory-provider factory; no eager test imports. |
| `storage` | Database owner, sessions, named root lookup, lifecycle and test-factory bindings. |
| `state` | Frozen publication, unit, instance, parent-edge and history-event records. |
| `history` | Sorted-history predecessor lookup and unit-qualified history selection. |
| `views` | Complete ancestry capture, fixed views and transaction revision checks. |
| `transactions` | Private staged changes, validation, no-op comparison and candidate publication. |
| `model` | Handle, concept-instance and builder implementations; schema and reference checks. |
| `queries` | Readable scan evaluator over typed conditions, without index planning. |
| `merge` | Selected/full child effect collection, dependency closure and atomic parent application. |

These are cohesion boundaries, not a requirement for a large number of tiny
files. A small implementation can combine closely related records/helpers
until their independent responsibilities justify splitting them.

`MemoryStorage(ids=None)` creates an in-memory database and its initial `main`
root. The factory's optional root-name spelling is a coordinated proposal.
`get_handle(name)` only looks up a root and raises the shared unknown-root
error when absent; it does not perform hidden creation. Factory bootstrap uses
the fixed built-in manifest supplied by core-py and returns only after the
complete initial graph is valid. Do not generate different built-in identities
or infer the manifest from native code at import time.

Every model ABC is implemented, including the proposed additions in core-py's
design: tagged keys, fixed handles, complete read-version tokens, transaction
state, key enumeration, inheritance inspection, complete definitions,
instance enumeration, nonthrowing reads, value-with-definition reads,
condition queries and child enumeration. Exact method spelling is frozen with
core-py before implementation; no object-layer code reaches private helpers.

The following public behavior is part of the reference, not native emulation:

- Storage/handle/instance/builder objects implement the shared interfaces.
- Values, keys, conditions and exceptions are the actual core-py types, not
  lookalike classes declared here.
- Normalize a built-in alias and its canonical UUID to the same logical
  identity before lookup, equality or hashing. Domain text accepts Unicode
  scalar values only; reject unpaired surrogates before it could disagree with
  native UTF-8 validation. Text is otherwise unnormalized, including embedded NUL.
- ID source output is canonical UUID text, apart from core-py's reserved
  built-in aliases. Validate supplied IDs and reject collisions deterministically.
  The default source uses standard-library UUID generation; tests inject a
  deterministic source. There is no process-address identity.
- `opened()` reports `AS_FOUND`; memory storage has no repair or rebuild step.
  `is_read_only()` reflects the session's access mode if a test fixture creates
  a read-only session. There is no folder and no persistence after the final
  database owner is released or the process ends.
- A minimal `MemoryStorageProvider.memory()` supplies core-py's optional
  memory-provider protocol. It does not implement the folder-provider protocol.

## State representation and sorted histories

Use ordinary dictionaries, immutable tuples and frozen records. Avoid a
third-party sorted collection: the standard `bisect` module plus append-ordered
tuples meets the settled sorted-history requirement.

The in-memory database owner contains the root-name registry, stable unit
registry, injectable ID source and per-unit writer guards. A session points to
that owner and carries a session epoch, access state and at most one active
transaction. A handle identifies a unit plus live/fixed view mode; copies of
one handle facade share its transaction/close state as the interface requires.
An instance facade identifies its UUID and retains the handle/view through
which it is read. Facades store no mutable copy of an instance's data.

Each unit publication is immutable and contains:

- Its unit identity, local change number and parent edge, if any.
- Its complete ancestor `ReadVersion` captured for that committed local change.
- A map from `(instance ID, property name, tagged Key)` to an immutable tuple
  of `(local change, value-or-tombstone)` events, sorted by change.
- A separate map of store-property histories, with the same key/event rules.
- Instance identity/concept metadata, local creation order and creation changes.
- Local concept-name and child-handle metadata, plus the unit's closed state.
- Per-instance and per-slot touch histories and ordered local change entries.

A tombstone is a private named singleton distinct from absence, explicit NULL
and null-reference. A local tombstone masks an inherited value. Having no local
event at the selected cutoff permits parent fallback. An instance is not
deleted by a slot tombstone; there is no new instance-deletion API here.

Retain every committed unit publication in a map indexed by local change.
Publish one immutable envelope containing the current publication and its
retained-history index; do not expose a newly indexed future change before
that envelope becomes current.
Unchanged maps/tuples may be shared read-only. On commit, shallow-copy affected
maps and append to a new tuple for each changed history. Never append in place
to a tuple/list reachable from an old publication. This deliberately spends
memory to keep history and rollback easy to inspect; no reclamation is added.

Predecessor lookup binary-searches event change numbers and selects the final
event at or before the requested local cutoff. Values use core-py's immutable
tagged representation, so sharing one value between events cannot mutate
history. Keep change-number arrays beside event arrays only if a single owned
record updates both atomically; a tuple of events with a `bisect` key is the
simpler starting point.

## Views and child semantics

A read operation captures one view at entry and passes it to every internal
lookup. Reads must not reacquire the latest publication halfway through schema
resolution, value-with-definition lookup, a query or instance enumeration.

The view is a chain of immutable unit publications. A root has one element.
A COW child uses the parent view captured when it was created. A live overlay
uses the latest parent view at the start of each operation. For nested chains,
apply each edge's mode rather than flattening all ancestors to their current
state.

For a coherent live overlay capture, collect publication identities down the
chain, then collect the mutable overlay identities again. Accept only if the
identities and ancestry are unchanged; otherwise retry. Publication identities
are never reused. The accepted immutable chain supplies core-py's opaque
`ReadVersion`. This mirrors the semantic consistent-cut contract without
sharing native capture code. It is not a wait-free promise under endless
concurrent publication. The reference tests controlled interleavings; it does
not certify the native memory model or interprocess atomic operations.

`fixed()` captures committed state in one operation and returns a read-only
handle. `at(n)` selects this unit's exact retained publication and the ancestor
view recorded with it. A current overlay `fixed()` and `at(current_local_n)`
may therefore read different parent revisions; their tokens differ. Invalid,
future or foreign-unit positions are refused, not clamped. Each transaction
captures its complete starting view and never refreshes ancestors while open.

Lookup searches the selected child's history first. A value is returned as-is;
a tombstone returns absence; no local event falls through to the captured
parent. Schema, concept ancestry and store-property reads use the same view
rules. A write in a COW child records the child's own value/tombstone and does
not mutate or copy the parent's full database. An overlay's own overrides also
mask later parent changes until changed in that child.

Instance listings traverse captured ancestry in the coordinated ancestor-first
order, then each unit's local creation order, yielding each visible UUID once.
An instance visible in more than one layer is not returned twice. A concept
query includes derived-concept instances and pending creations; ancestry
membership is resolved in that query's view. No dictionary iteration order is
used as an accidental global creation clock.

## Transactions and failure atomicity

Each independently written unit has a nonblocking writer guard. Beginning a
transaction takes that guard, validates the session/unit state and captures
the base view. Contention on the same unit raises `WriterBusy` immediately.
Different units have different guards. A session may refuse a second active
transaction, but must not prevent another session from writing an independent
unit. The Python GIL is not the database's writer ownership mechanism.

The open transaction holds private ordered creations, normalized slot/store
edits, schema effects and a revision counter. Reads consult that private state
before the captured base. Repeated assignment to one slot records the final
candidate value while retaining the deterministic operation/creation order
needed for comparison and history. Nothing is installed in a publication while
ordinary mutating calls run.

Each mutating operation validates its whole effect before installing it in the
staging state. For multi-effect helpers, construct replacement private maps
first and swap them only when complete. An invalid call, builder validation
error or allocation failure in a compound helper leaves prior staged model
state unchanged and the transaction usable. Preparing the candidate separately
makes restoration independent of a further allocation; no failed helper is
allowed to leave partial work or force rollback of earlier valid staged work.

Commit follows these steps:

1. Resolve staged edits against the pinned start view using tagged Value
   identity. Integer 1 and real 1.0 differ; setting then restoring the original
   value leaves no final slot effect. Retain tombstones when needed to mask
   inheritance. Validate affected schema topology, reference dependencies and
   staged effects; do not introduce deferred whole-database migration checks.
2. If there are no effective model changes, end the transaction, release its
   guard and return the starting local change. Do not allocate a new published
   change or add empty touch histories.
3. Otherwise compute the next local change and construct a complete immutable
   candidate publication in private memory. Append exactly one event per
   effective changed slot at this change, plus ordered creation and touch
   records. Prepare the retained-publication index in the candidate envelope
   before publication.
4. Under the held unit writer guard, replace its current publication with the
   completed candidate envelope and end the transaction. No user callback, allocation
   or model validation occurs after the new publication is installed.
5. Release the guard and return the new local change.

Commit preparation failure publishes nothing. End or mark the attempt
rollback-only according to core-py's definite-failure contract, release ownership
on the terminal path, and preserve all earlier publications. Rollback discards
private staging and releases the guard; already captured query result views
retain their owned immutable overlays. Abandoned
handle/session cleanup has the same effect. Assigned IDs may have been consumed
from the supplied source; they were never visible as committed instances.
The deterministic test includes the same failed/abandoned calls in both traces.

This implementation has no durable commit and no natural uncertain outcome.
It must not simulate durability or raise `CommitOutcomeUnknown` arbitrarily.
Its error/lifecycle objects support the common write-poisoned state for test
doubles, while real uncertainty and crash recovery tests belong to the native
repositories. A reference test passing cannot prove native durable commit.

Committed iterators retain their immutable view. A query/list run inside a
transaction copies the current staged values, schema and creations into an
owned immutable overlay over the pinned start view. The returned cursor exposes
that read-only `result_view()` so yielded object wrappers bind to the same
snapshot. Later edits, commit or rollback do not alter its matches or object
reads, including reads of an instance created only in that captured transaction.
The snapshot token includes transaction UUID and revision; it is session-local
and cannot be used as a durable historical change. Session close still invalidates
its handles. This snapshot rule follows PY-39/PY-40; transaction mutation does
not invalidate an already captured cursor.

## Schema, builders and query evaluation

Concepts and property definitions are ordinary instances in the core-py
bootstrap model. A concept's attachment map refers to definition instances;
inherited definitions are resolved by walking its ancestry in one view.
The same definition UUID reached through several paths appears once. Distinct
definition UUIDs attached under one name are a conflict, including own versus
inherited attachments; there is no implicit override precedence. Edits to
`extends` or `properties` validate affected descendants for cycles/conflicts.
There is no second hidden schema database.

Writes check that the instance exists, that the property is attached to its
concept or inherited, that the typed value is accepted, and that a non-null
reference names an instance of the required target concept. `UNKNOWN` is a
schema declaration accepting concrete value alternatives, never a stored
UNKNOWN value. Reference target checks include pending creations. Definition
changes use ordinary staged model operations. Do not add first-build migration
enforcement against all existing instances; migrations are deferred.

Raw `try_get_property` does not require a current definition. It returns
absence for an absent slot but still refuses an unknown instance or malformed
key. A stored slot remains readable after its definition is detached.
`reading(name)` requires the visible definition and returns the raw optional
value, required flag and optional default from the same view. The store never
materializes defaults during a read; the object layer owns that policy.

Implement the coordinated `read_property_contents` batch as one operation on
one captured view. It returns raw optional scalar or ordered typed entries,
required/default metadata, reference/default targets' actual concept IDs and
the logical SchemaGraph needed for their generated classes. The graph follows
schema/ancestry/type references by ID, never arbitrary instance properties;
cycles are finite identity edges. Derive a node's SchemaStamp from its immutable
schema revision/identity metadata. Validate caller-known stamps against the
captured view, including their originating views, and omit matching descriptors without rereading their definition
fields. Cache hits cannot substitute a descriptor from another revision.
Return the captured token/read-only `result_view` with owning immutable records;
an empty known-schema cache receives a self-contained graph, and a cache hit
still receives every identity edge needed to reach verified cached nodes.
No YIDL import or template semantics belong
here. The object layer can then wrap cold/derived reference targets with one
store call and no additional concept/schema lookups.

Use the shared `selection` and `known_schemas` contract in core-py's
[required interface additions](../../gyldan-core-py/dev-docs/DESIGN.md#required-interface-additions),
including the same snapshot boundary for scalar, collection and default data.
Maintain the provider-defined schema stamps alongside immutable schema metadata
and update affected concepts/descendants in staged candidates. At graph build,
visit each concept/stamp once and emit identity edges for repeated references;
do not recursively traverse target instance data. A query result's contents
batch reads its retained `result_view`, not the current transaction revision.

A builder collects immutable typed candidate values privately. `build()`
validates completeness and all property/reference rules, then stages one
creation plus its values atomically in the caller's active transaction. It
does not open or commit a transaction. Successful builders become consumed;
a second `build()` is a named error. Failed validation publishes and stages
nothing. The same prepared-effect mechanism implements definition helpers.
Implement `create_instance_with_values`, `define_property` and `attach_property`
with the same semantics as the core-py provider contract. Build a private delta
from the current staged-state checkpoint, validate affected schema/value and
reference effects, then install replacement pending maps once. This checkpoint
is an internal snapshot of Python staging records, not a new public savepoint
API. A failure preserves all prior staged work and its revision. An external ID
source may have advanced, but no failed helper ID, object or record becomes
observable; do not promise to rewind an arbitrary callback.

The query evaluator walks the core-py condition tree directly. It scans visible
candidate instances in the specified order, resolving definitions and selector
shape once where independent of the candidate. Evaluate `all`, `any` and
negation recursively; empty all is true and empty any is false. A leaf selects
the single slot, one tagged key, or each live keyed entry. Existence distinguishes
present null from absence. Equality/membership/range use raw stored values, not
defaults. Missing selected values do not satisfy a leaf.

The object facade owns lazy query construction and validation against its
generated class (PY-27, PY-37 and PY-38). This backend is called only when an
iteration or `first()` run begins. It captures the run view at that point,
after the facade has flushed dirty object edits into the store transaction
(PY-40). Each new run captures again; merely constructing a query reads no
store. A no-condition query uses `instances_of` through the same snapshot path.
No facade-side filtering is needed or allowed by PY-41.

The condition tree lowers the fluent operators without changing their meaning:
`contains(value)` uses any-entry equality; `has_key(key)` uses entry existence;
one-entry terms use the tagged-key selector; missing is negated existence;
and the coordinated proposed `!=` is negated equality, including an absent
slot. Ordered comparisons lower to inclusive/exclusive range bounds, while
reference ranges are invalid. Test nested `&`, `|` and `~`, missing values,
typed-key collisions and foreign-class/view rejection through the object-layer
suite. Backend validation still rejects malformed direct AST calls, but early
class/view checks remain the facade's responsibility.

Numeric query comparison is exact across integer, bigint and real alternatives,
with booleans outside that family. Compare finite reals using their exact
integer ratio when needed, so a large integer is never rounded to float before
comparison. NaN is unequal and outside ordered ranges; infinities follow the
shared numeric policy. Cross-family ordered bounds are refused. Value identity
remains tagged and bit-sensitive under core's proposed signed-zero/canonical-NaN
rules; do not use ordinary Python equality as a substitute.

## History, administration and merge

History keeps sorted slot events plus independent instance-touch entries.
Slot histories alone cannot answer an instance's previous change efficiently
or identify creation events that changed no property. History selectors select
exact normalized PropertyKeys, combine matching positions without duplicates,
and retain the view used for selection.

Changes in different units are not one scalar timeline. Adopt the coordinated
`HistoryPosition(unit UUID, local change)` and a history entry's complete
`ReadVersion`. Present inherited history ancestor-first, then ascending local
changes within a unit. `at`, `get_version` and commit results remain target-unit
scalars. A parent position must never be passed to a child's scalar `at`.
The revised core-py history method return/argument spellings are an integration
handshake; methods that expose inherited changes use qualified positions.
`previous(instance)` returns an instance bound to the selected event's view,
not a live instance or a child handle retargeted with an unrelated number.

Child creation, unit close and merge are administrative transactions of their
own; they refuse an already-active caller transaction. Child creation prepares
the child's initial publication and parent edge, then publishes the parent's
child-list event. The new child is not returned before both are visible as one
completed administrative action. The reference may serialize the short
unit-registry installation with a registry guard; that guard must not be held
through ordinary unit transactions or used as a database-wide writer lock.

Unit close is idempotent and persistent in memory: all facades for that unit
refuse later writes, while valid reads/history remain available. Closing a
storage session instead invalidates that session's handles and rolls back its
active transaction without closing the shared unit. Reopen advances the
session epoch and retains the in-memory database while its owner remains alive;
old handles stay invalid. A test-factory hook may make two sessions over one
owner to test contention and visibility. This is not a public folder catalogue.

For merge, take child and parent writer guards nonblocking in stable UUID order,
releasing any acquired guard on failure. A readable closed child can be a source
if the parent is writable. Capture both complete views. Full merge considers
the child's recorded local additions/edits/tombstones; selected merge restricts
them to the named normalized slots, then includes required creation, schema and
reference dependencies. Build that dependency closure with an explicit visited
identity set so cycles in ordinary instance references terminate.

Resolve all candidate effects before touching the parent. The child's selected
state wins for those slots; preserve IDs when an instance first becomes visible
in the parent. Append newly visible creations in the coordinated deterministic
order. Validate the complete destination graph; missing or incompatible
dependencies refuse the whole operation. Stage resolved creations, values and
tombstones into one parent candidate, then use the ordinary commit path. The
child's data/view is unchanged. A repeat merge with no effective changes returns
the parent's existing change. Tests must pin the exact selected-dependency
policy with core/core-py; no automatic merge conflict algorithm is invented here.

## Determinism and cost

Given the same ordered call trace, including failures/rollbacks, and the same ID
source, identity requests, creation order, changes, query order and exceptions
are deterministic. Sort external sets of merge/property selectors by the shared
logical key order before processing. Never use hash iteration or thread timing
to choose identity order. Concurrent traces are compared with their actual
operation ordering; TPY-8 does not promise the same outcome for different
interleavings of independent calls.

With `h` events in a slot, predecessor lookup is O(log h) plus one lookup per
ancestor visited. Commit may copy maps proportional to unit state and history
tuples proportional to changed histories. A query scans candidate instances;
merge costs the selected effects and their dependency closure. Whole retained
publications can use substantial memory. These are conscious simplicity
choices, not native engine performance guarantees. No optimization changes the
one-store representation or introduces indexes merely to match native timings.

## Acceptance and requirement coverage

Run core-py's complete model conformance suite unmodified against this factory.
The suite's small oracle is separate from this production reference: do not
import this repository's history/merge/query helpers into that oracle. This
repository adds isolated tests for its private invariants and injected failures.
Gyldan-python owns object/folder facade tests and runs them over this store;
its YIDL dependency does not become an import here.

| Requirement | Design coverage | Acceptance evidence to implement |
| --- | --- | --- |
| TPY-1 | Boundary and package | Build/install/import on Python 3.12+ without a compiler/native module; audit runtime imports. |
| TPY-2 | Public contract and model algorithms | Instantiate every core-py ABC; run the full semantic suite without backend-specific skips. |
| TPY-3 | Owner/session lifetime | No path/file/process collaborator; contents survive session reopen only while owner lives and disappear with owner/process. |
| TPY-4 | Simple frozen maps/tuples | Review one readable history representation, no production-engine helper reuse or tuning-only subsystem. |
| TPY-5 | Sorted histories, retained publications, views | Read every prior cutoff after many later changes; distinguish fixed overlay capture from recorded historical ancestry. |
| TPY-6 | Child semantics and merge | Both modes, nested ancestry, inherited schema, tombstones, creations, selected merges, failure atomicity and repeated no-op merge. |
| TPY-7 | One store | Package exposes one implementation; every test fixture uses it rather than an alternate index backend. |
| TPY-8 | ID injection and ordered effects | Replay identical traces twice, including rollback, helpers and selected sets, comparing all IDs/changes/order/errors. |
| TPY-9 | Shared types and errors | Negative cases match core-py class/reason; absent/null/null-reference stay distinct; no bare backend exceptions escape. |
| TPY-10 | Test-only distribution | Dependency metadata and native product build exclude this package from runtime dependencies. |
| TPY-11 | Test ownership | Isolated and conformance entry points run with pytest; package import does not import pytest. |
| TPY-12 | Packaging | Wheel has only `gyldan_testing` as import root and coexists with `gyldan_core` and `gyldan`. |
| TPY-20, TPY-21, TPY-22, TPY-23 | Explicitly deferred catalogue | No first-build claim for folder simulation, refusal injection or catalogue reopening; preserve capability-specific future acceptance tests separately. |

Additional seam tests cover typed numeric/key collisions, signed-zero/NaN
identity versus query equality, arbitrary integer round trips, absent raw reads
after definition detach, one-view metadata reads, same-unit refusal versus
independent-unit progress, stable query snapshots after staged edits/commit/rollback,
builder reuse, closed unit
reads and invalid old session handles. Exercise controlled capture/publication
interleavings to prove no mixed ancestor view escapes. Fail candidate-build
steps before publication and verify every old view and the next usable writer.

For `read_property_contents`, test scalar/collection/default cases, derived
reference targets, recursive schema graphs and matching/stale schema stamps.
Instrument the public provider boundary to show one call supplies cold class
metadata and warm caches omit unchanged descriptors without follow-up getters
(PY-24). For each compound helper, fail validation and each allocation before
installation; verify earlier staged writes, revision and existing query views
are unchanged, no candidate identity is visible, and the transaction remains
usable. ID-source call counts may increase on a failed helper.

Query integration checks specifically cover PY-37 through PY-41: no read while
building/validating a condition, AST delivery without facade filtering, flush
of dirty object edits before each run, no-condition enumeration, `first()`, and
repeated runs before/after both committed and staged changes. Retain a yielded
object after rollback and confirm it still reads its captured run state until
the session closes. These are shared semantics tests on reference and native,
not a requirement that their snapshot representations match.

Differential runs are orchestrated by core-py/gyldan-python: label created IDs
in traces if native identity injection is unavailable and compare their graph
through a bijection. Do not add a native dependency to run this repository's
own suite. Native durability, interprocess readers, OS faults and three-platform
native builds are outside what this reference can validate.

## Implementation sequence

The shared [design rationale](../../dev-docs/DESIGN_RATIONALE.md) supplies
cross-component reasoning; the behavior and algorithms needed here are defined
in the sections above.

1. Freeze core-py values/errors, built-in manifest, history-position and lifecycle
   spellings with its owner. Add the pure package and memory factory; verify
   no native/YIDL/filesystem dependency.
2. Implement frozen state records, sorted history lookup, root bootstrap and
   simple reads with cutoffs and deterministic ID fixtures.
3. Implement private transactions, validation, no-op comparison and immutable
   publication. Test mutation/build failures and rollback before adding children.
4. Add full views, both child modes and qualified histories, with controlled
   concurrent-publication tests and independent-unit writer guards.
5. Add schema helpers, builders, query evaluation and atomic merge; run the
   unchanged conformance suite and seeded differential model traces.
6. Bind gyldan-python's object/folder suite to the memory factory. Validate
   lifecycle/provider separation and packaging on supported Python targets.

Completion requires every nondeferred TPY acceptance row, complete model ABC
coverage and the Python-only conformance suite to pass. Provider/consumer
handshakes still needed are exact history method signatures, bootstrap fixtures,
selected-merge dependency ordering and provider result/type spellings. They
are shared contract details, not reasons to add a catalogue, native backend,
migration subsystem or external dependency to this repository.
