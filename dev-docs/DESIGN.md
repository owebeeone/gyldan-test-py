# gyldan-test-py design

Status: 17 November 2026. A first implementation and tests now exist; see
[implementation notes](IMPLEMENTATION.md). This design describes the full
first-build target, including explicitly named provider decisions that remain
open; it does not claim every acceptance row is complete.

## Current public API

The object layer now uses the implemented Core Py PYC-43/PYC-44 calls, documented
in [the API addendum](../../gyldan-core-py/dev-docs/OBJECT_LAYER_API.md). The older
proposed spelling/provider-handshake remarks below are superseded for those
calls. The catalogue and native provider work remain deferred.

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
references, not dependencies. Runtime code remains inside this boundary.

Keep exactly one history representation and one implementation. Do not add
dictionary and tree backends, copy native data structures into Python, or
reuse the production engine's record-application code as the reference. The
deferred in-memory folder catalogue remains deferred (TPY-20 through TPY-23).
Neither a public `MemoryCatalog` stub nor filesystem-shaped opening methods
are needed to run the first-build semantic suite.

## Package and public contract

| Module | Responsibility |
| --- | --- |
| `gyldan_testing.__init__` | Export `MemoryStorage`; no additional public function or eager test imports. |
| `storage` | Database owner, sessions, named root lookup, lifecycle and test-factory bindings. |
| `state` | Frozen publication, unit, instance, parent-edge and history-event records. |
| `history` | Sorted-history predecessor lookup and unit-qualified history selection. |
| `views` | Complete ancestry capture, fixed views and transaction revision checks. |
| `transactions` | Private staged changes, validation, no-op comparison and candidate publication. |
| `model` | Handle, concept-instance and builder implementations; schema and reference checks. |
| `queries` | Readable scan evaluator, captured matching state and owned result/schema metadata, without index planning. |
| `merge` | Selected/full child effect collection, dependency closure and atomic parent application. |

These are cohesion boundaries, not a requirement for a large number of tiny
files. A small implementation can combine closely related records/helpers
until their independent responsibilities justify splitting them.

`MemoryStorage(ids=None)` creates the in-memory owner. Its first
`get_handle(name)` creates the database's one root and fixes that name, as
TPY-2 and PYC-3 map the call to CORE-24. Prepare the root and core-py's fixed
built-in manifest as one private candidate, then install the name and complete
initial graph together before returning the handle. A failed bootstrap leaves
no visible root or claimed name. Serialize only this initial registry action
so concurrent first requests cannot create two roots. Later requests for the
same name return the same root; any other name raises the shared key error,
including through another session over the owner. No `main` name is selected
implicitly. Do not generate different built-in identities or infer the
manifest from native code at import time.

Every model ABC is implemented. TPY-19 defers only calls still deferred by
core-py; PYC-42 now requires condition trees, listing, query execution and
result metadata. Consume these through core-py's interface rather than adding
reference-only extensions. Exact new cursor/result/descriptor spellings remain
provider-owned proposals; the semantics are specified below. Other interface
additions still marked deferred by core-py remain deferred here. No object-layer
code reaches private helpers.
TPY-17 permits no extra public store, handle or instance method and no extra
module-level function. Conformance factory adapters and fault controls remain
private test fixtures. Optional provider protocols remain proposals owned by
core-py; they do not authorize a public `MemoryStorageProvider` here.

The following public behavior is part of the reference, not native emulation:

- Storage/handle/instance/builder objects implement the shared interfaces.
- Values, keys, conditions and exceptions are the actual core-py types, not
  lookalike classes declared here.
- Use core-py's canonical built-in UUIDs without introducing identity aliases,
  as its requirements and design specify. Domain text accepts Unicode
  scalar values only; reject unpaired surrogates before it could disagree with
  native UTF-8 validation. Text is otherwise unnormalized, including embedded NUL.
- ID source output is canonical UUID text, apart from core-py's reserved
  built-in aliases. Validate supplied IDs and reject collisions deterministically.
  The default source uses standard-library UUID generation; tests inject a
  deterministic source. Stored identity never uses a process address.
- If core-py's proposed lifecycle surface is adopted, `opened()` reports
  `AS_FOUND` and `is_read_only()` reflects the session access mode. No repair
  or rebuild step runs here. There is no folder and no persistence after the
  final database owner is released or the process ends.
- The object-layer test fixture adapts `MemoryStorage` construction to its
  factory contract without adding a folder provider or public reference API.

## State representation and sorted histories

Use ordinary dictionaries, immutable tuples and frozen records. Avoid a
third-party sorted collection: the standard `bisect` module plus append-ordered
tuples meets the settled sorted-history requirement.

The in-memory database owner contains the root-name registry, stable unit
registry, injectable ID source, attempt-outcome records and per-unit writer
guards. It also supplies a runtime membership token shared by its sessions.
Different owners remain distinct even when deterministic fixtures produce the
same logical UUIDs; persisted UUID equality alone never establishes runtime
membership. A session points to that owner and carries a session epoch,
process marker, access state and at most one active
transaction. A handle identifies a unit plus live/fixed view mode; copies of
one handle facade share its transaction/close state as the interface requires.
An instance facade identifies its UUID and retains the handle/view through
which it is read. Facades store no mutable copy of an instance's data.

Each unit publication is immutable and contains:

- Its unit identity, local change number and immutable direct-parent UUID list,
  with the child mode and recorded parent view kept separately.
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

An append to a property's history refuses a change that is not strictly greater
than its last event; commit coalesces repeated edits to one final event first.
Predecessor lookup binary-searches event change numbers and selects the final
event at or before the requested local cutoff. Values use core-py's immutable
tagged representation, so sharing one value between events cannot mutate
history. Keep change-number arrays beside event arrays only if a single owned
record updates both atomically; a tuple of events with a `bisect` key is the
simpler starting point. The same sorted structure supplies exact lookup,
strict predecessor, inclusive/exclusive successor and forward iteration;
history queries never silently clamp a missing exact position.

## Views and child semantics

A read operation captures one view at entry and passes it to every internal
lookup. Reads must not reacquire the latest publication halfway through schema
resolution, value-with-definition lookup, a query or instance enumeration.

The view is a chain of immutable unit publications. A root has one element.
Its direct-parent list is empty; a first-build child has one parent in the
same logical database. Reject self-parenting, indirect cycles and a list with
more than one parent, rather than silently selecting its first element.
The root handle UUID may equal the logical database UUID. This direct-parent
metadata is distinct from a complete `Version` and from concept inheritance.
These model checks need no common file header or filesystem implementation.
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
handle. `get_version()` returns core-py's `Version`, ordered from this handle
to the root, with one `LayerChange` pair per layer; an open transaction returns
its captured start version. `at(n)` selects this unit's exact retained publication and the ancestor
view recorded with it. A current overlay `fixed()` and `at(current_local_n)`
may therefore read different parent revisions; their tokens differ. Invalid,
future or foreign-unit positions are refused, not clamped. `at(Version)` and
`record_at` validate and use the supplied complete version. On a fixed handle,
`at` may select its own layer only at or before that handle's fixed cutoff.
Each transaction captures its complete starting view and never refreshes
ancestors while open.

Lookup searches the selected child's history first. A value is returned as-is;
a tombstone returns absence; no local event falls through to the captured
parent. Schema, concept ancestry and store-property reads use the same view
rules. A write in a COW child records the child's own value/tombstone and does
not mutate or copy the parent's full database. An overlay's own overrides also
mask later parent changes until changed in that child.
An ordinary property read resolves only that property, without gathering the
instance's other properties. Explicit batch and query calls inspect only their
requested selections. A transaction retains only changed slots and its pinned
base, not an eagerly materialized copy of each instance it touches.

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

Allocate a fresh transaction UUID at the start of each attempt. The owner keeps
an attempt entry keyed by handle UUID and transaction UUID, with active,
committed or definitely ended status. Prepare any terminal entry before
publication so recording an outcome cannot fail after the model becomes
visible. `transaction_outcome` is a read-only lookup: a completed effective
commit reports its handle-local change, an unnumbered lifecycle commit has no
number, and a rollback or successful no-change attempt is `not_committed`.
An active attempt that may still commit is `unknown`. Absence can mean
`not_committed` only when the queried handle belongs to this owner and its
complete attempt history supplies sufficient evidence; invalid/foreign
identities follow the provider's named error contract. Lookup never retries or
changes an attempt. This is memory-owned outcome evidence, not a simulated
journal. Retrying takes a new UUID; only numbered commits consume local changes.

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
private staging and releases the guard; already captured query cursors retain
their matching state and metadata without changing their owning handles.
Abandoned
handle/session cleanup has the same effect. Assigned IDs may have been consumed
from the supplied source; they were never visible as committed instances.
The deterministic test includes the same failed/abandoned calls in both traces.

This implementation has no durable commit and no natural uncertain commit
outcome. It must not simulate durability or raise `CommitOutcomeUnknown`
arbitrarily. A private fault fixture can exercise PYC-39's shared lifecycle
contract: commit I/O failure permanently marks the session stale, freezes its
captured base and complete pending overlay, and releases its writer guard
without discarding that read ownership. Existing handles and instances keep
reading their captured values, including unread properties, collections,
references, schema, creations and removals. Retained state is not evidence that
an attempt committed and never follows later publications.

A stale session refuses mutation, transaction operations, new handle/fixed-view
opening and in-place reopening with the shared named state reason, proposed
as `stale_after_io_failure`. A fresh session is a separate object and cannot
revive or rebind retained objects. Explicit close and ordinary rollback keep
their separate contracts. Tests use internal fixtures, not a new public
failure-control method. Native repositories own actual I/O, uncertain durable
outcomes and crash recovery; reference tests cannot prove their correctness.

The reference has no rebuild operation. PYC-41 therefore adds no filesystem,
lock or replay algorithm here. Shared provider tests must refuse affected new
current reads/transactions until complete rebuilt state and its final change
are published, while an already captured immutable view can finish. Reference
immutable-view tests cover that retention semantic; the paused-rebuild refusal
and lock behavior are exercised against the folder provider.

Query/list cursors retain their matching state and captured metadata. Inside a
transaction, copy the staged values, schema effects, removals and creations at
run start into an owned immutable overlay over the pinned start view. Predicates
and membership use that overlay. Separately retain the starting committed view
for class construction; staged schema edits never replace it. Outside a
transaction, the class-schema view is the appropriate captured committed view.
Carry both view identities explicitly, plus transaction UUID/revision in the
matching token where applicable; a session-local token is not a durable
historical change.

Later edits, commit or rollback do not change cursor membership or metadata.
They can change subsequent reads through the original requesting handle.
Returned `ConceptInstance` facades remain bound to that exact handle;
gyldan-python's original `ObjectHandle` uses its canonical object registry.
No public query handle or permanently read-only query object is created, and
an existing object is never rebound to a run. Later property reads follow the
owner's normal live, fixed, transaction, rollback and stale-session rules.
For example, a run can retain a match for a transaction-created instance after
rollback while later normal owner reads refuse its now-absent instance.
Session close retains its ordinary invalidation behavior.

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
Validate every assignment when its public call is made. Lists and maps are
keyed collections of single values; refuse either as one property value.
Use core-py's tagged keys, keeping `1`, `1.0`, `True` and `"1"` distinct,
normalizing float negative zero and rejecting NaN keys. An entry is identified
only by its key; list positions are ordinary integer keys, with no separate
stored length, moved-entry matching or rank metadata.

Raw `try_get_property` does not require a current definition. It returns
absence for an absent slot but still refuses an unknown instance or malformed
key. A stored slot remains readable after its definition is detached.
`reading(name)` requires the visible definition and returns the raw optional
value, required flag and optional default from the same view. It never writes
a default into storage. The core-py `ConceptInstance.get_property` convenience
applies PYC-14: for an absent scalar, refuse an undefined or required property
even if it has a default; otherwise return its default or raise `NotThere`.
An absent keyed entry raises `NotThere` regardless of required/default metadata;
the no-key selector follows scalar rules. A malformed property name is
`NotAcceptable`. Distinguish an explicit null default from no default and read
the definition's default at the selected version. Changing a default adds no
instance touch history. Gyldan-python may implement its own object facade
policy over the same raw metadata operation, but that does not replace these
required reference `ConceptInstance` methods.

### Query result metadata and class views

Implement PYC-42's [required query result contract](../../gyldan-core-py/dev-docs/DESIGN.md#required-query-support-and-remaining-interface-decisions)
for both listing and condition queries. Each result supplies its instance UUID,
actual concept UUID, captured matching-view identity, and a reference to owned
class/schema metadata with an explicit class-schema view and stamp. These
semantics match CORE-122/146 and ENG-69; no native provider code is imported.
The descriptor graph contains the actual concept, its ancestry, property
definitions, names, shapes, types, defaults and target-schema identities needed
for class construction. These are logical records, not generated Python code.
They are derived from ordinary model histories; no parallel schema database or
YIDL import belongs here.

The cursor owns a finite graph keyed by concept identity and class-schema stamp.
Before exposing each result, complete the descriptor closure needed for that
result. Use a work queue and visited identity/stamp set: create identity edges
before expanding targets, so recursive reference types terminate and repeated
concepts share descriptors. Never follow arbitrary referenced instance data or
gather every property of a matched instance. Predicate evaluation reads only
the slots its conditions need; class construction reads only schema metadata.
Retained result metadata owns its graph records after cursor advancement or
destruction, and neither later writes nor changed caches mutate those records.
An empty class cache can construct a cold derived class without any follow-up
instance-identification, concept or definition read. Cache reuse verifies the
explicit class-schema view/stamp, never just the actual concept UUID.

Inside a transaction, determine the actual concept from the captured matching
state but obtain class descriptors from the starting committed schema. If that
concept is not present there, return an explicit unavailable-class-metadata
state together with the matched instance/concept identities. Keep the match
and its provider order. The object layer then raises PY-86's materialization
refusal without a second lookup or fallback to staged schema. The reference's
core-py result remains bound to the requesting handle and carries the facts
needed for this decision; it does not itself generate a class or filter out
the result.

This contract enriches query/list results. It does not establish an arbitrary
scalar `read_property_contents` API, require a collection batch, or change the
owning handle used by subsequent attribute reads. Core-py separately records
the unresolved cold scalar-reference and value-cache integration boundaries;
they are not prerequisites for returning complete query metadata.

### Model builders

A builder collects immutable typed candidate values privately. `build()`
validates completeness and all property/reference rules, then stages one
creation plus its values atomically in the caller's active transaction. It
does not open or commit a transaction. Successful builders become consumed;
a second `build()` or a later value assignment is a named state error.
Its supplied name is an ordinary `name` property: reject a nonempty name if
the concept has no such property, and reject an empty or duplicate name when
creating a concept. A builder obtained from a non-concept fails at `build()`.
`create_instance` uses the same path with no name or initial assignments.
Failed validation publishes and stages
nothing. The same prepared-effect mechanism implements definition helpers.
Implement core-py's `define_property` and `use_property` plus its proposed
compound creation contract. `define_property` examines own definitions only:
an existing own name revises that same definition UUID, including for concepts
sharing it; a new name creates and attaches a definition. Remove the old
default before a type revision and remove it when no new default is supplied.
Validate nonempty text name, property type, exact boolean `required` and the
default's type before installing anything. `use_property` requires an existing
property-definition instance with valid name/type/required fields and attaches
under its own name. Definition readers include inherited properties, and a
missing named definition raises `NotAcceptable`. Build a private delta
from the current staged-state checkpoint, validate affected schema/value and
reference effects, then install replacement pending maps once. This checkpoint
is an internal snapshot of Python staging records, not a new public savepoint
API. A failure preserves all prior staged work and its revision. An external ID
source may have advanced, but no failed helper ID, object or record becomes
observable; do not promise to rewind an arbitrary callback.

### Query evaluation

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
Both paths return the same complete metadata contract before exposing each
result. The reference evaluates the full AST; no object-facade filtering is
needed or allowed by PYC-42/PY-41.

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
shared numeric policy. Cross-family ordered bounds are refused. Stored float
values preserve every binary64 bit, including signed zero and NaN payloads,
as ENG-114 requires of the shared model. Do not canonicalize NaNs on write,
read, commit or history lookup. Core-py's type/content equality and hashing
fixtures govern value identity; query equality still treats every NaN as
unequal. Do not use ordinary Python equality as a substitute for tagged stored
value identity or for the cross-numeric query rules.

## History, administration and merge

History keeps sorted slot events plus independent instance-touch entries.
Slot histories alone cannot answer an instance's previous change efficiently
or identify creation events that changed no property. History selectors select
exact normalized PropertyKeys, combine matching positions without duplicates,
and retain the view used for selection.

Changes in different units are not one scalar timeline. Adopt the coordinated
proposal for inherited history ordering: ancestor-first, then ascending local
changes within a unit. Core/core-py own acceptance of that ordering and the
view selected for an inherited event. Public `last_change_number` returns
core-py's `LayerChange(handle UUID, local change)`; `get_version` returns its
complete `Version`. Commit returns the target-unit scalar, and merge returns
the parent's scalar. `at` and `record_at` accept either a complete `Version` or
a scalar belonging to the receiving handle's layer. A parent position must
never be passed to a child's scalar `at`. Internal history entries retain
their complete view as well as the qualified change; exact helper spelling
does not introduce an alternative public coordinate type.
`previous(instance)` returns an instance bound to the selected event's view,
not a live instance or a child handle retargeted with an unrelated number.
It returns `None` when there is no earlier touch. `record_at` refuses an
instance absent from the selected historical view. `iterator` visits the
handle then descendants depth first in child creation order; `iterator_for`
deduplicates changes touching its normalized selectors and visits each layer
oldest first under the coordinated cross-layer ordering. Fixed-handle history
never observes changes after its captured version.

Child creation, unit close and merge are administrative transactions of their
own; they refuse an already-active caller transaction. Child creation prepares
the child's initial publication and immutable one-element parent list,
validates the acyclic same-database relationship, then publishes the parent's
child-list event. The new child is not returned before both are visible as one
completed administrative action. The reference may serialize the short
unit-registry installation with a registry guard; that guard must not be held
through ordinary unit transactions or used as a database-wide writer lock.

Unit close is idempotent and persistent in memory: all facades for that unit
refuse later writes, child creation and merges from or into it, while valid
reads/history remain available. Closing with a transaction open is a state
error and changes nothing (CORE-27 through PYC-3). Closing a
storage session instead invalidates that session's handles and rolls back its
active transaction without closing the shared unit. A private conformance
factory can retain the owner and make a fresh session with a new epoch over
the same in-memory state; old handles stay invalid. It can likewise make two
sessions over one owner to test contention and visibility. These test fixtures
do not add a public reopen method or folder catalogue. Stale-session retention
is a distinct state and is never reset by manufacturing a fresh session.

Record a process marker from the standard library when a session is made and
check it before every operation through that session, handle or transaction.
After `fork`, inherited objects refuse with core-py's named state error.
Child cleanup drops only child-local ownership and does not perform model
rollback or publish anything. The parent and its open transaction remain
usable. A changed-marker fixture exercises the same guard where `fork` is
unavailable; this adds no file, native or cross-process sharing dependency.

For merge, take child and parent writer guards nonblocking in stable UUID order,
releasing any acquired guard on failure. Refuse a root or fixed child, either
closed unit, or a transaction already open on either unit; CORE-27/107 apply
through PYC-3 even though closed-unit reads remain valid. Capture both complete
views. Full merge selects the child's local written slots and creations.
Selected merge instead reads every named normalized slot from the complete
child view, including inherited values: a COW child's older inherited value
can replace a newer parent value (CORE-100). Copy a removal when the child has
no selected value and the parent has one. Include required creation, schema and
reference dependencies; a selected absence alone creates no instance. Build
that dependency closure with an explicit visited identity set so cycles in
ordinary instance references terminate.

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
capturing its transaction overlay costs work proportional to staged logical
state. Descriptor construction costs the distinct schema nodes and edges it
visits, and metadata ownership retains that graph rather than every matched
instance's property values. Merge costs the selected effects and their dependency
closure. Whole retained
publications can use substantial memory. These are conscious simplicity
choices, not native engine performance guarantees. No optimization changes the
one-store representation or introduces indexes merely to match native timings.
Query indexing is optional for alpha and is expected as a near-term native
post-alpha release need. This reference remains a simple scan implementation
under TPY-4; it provides the semantic comparison for an indexed native path,
not an index implementation prerequisite.

## Acceptance and requirement coverage

Run core-py's complete model conformance suite unmodified against the private
fixture that constructs `MemoryStorage`.
The suite's small oracle is separate from this production reference: do not
import this repository's history/merge/query helpers into that oracle. This
repository adds isolated tests for its private invariants and injected failures.
Gyldan-python owns object facade tests and runs them over this store;
folder-provider tests run against a folder provider, since TPY-20 through
TPY-23 remain deferred. Its YIDL dependency does not become an import here.

| Requirement | Design coverage | Acceptance evidence to implement |
| --- | --- | --- |
| TPY-1 | Boundary and package | Build/install/import on Python 3.12+ without a compiler/native module; audit runtime imports. |
| TPY-2 | Public contract and model algorithms | Instantiate every core-py ABC; run the full current semantic suite, including PYC-42 listing/query metadata, without backend-specific skips. |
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
| TPY-13 | Ordinary schema records and histories | Define/read/revise concepts and definitions through ordinary property calls; historical reads recover names, attachments, types, flags and defaults. |
| TPY-14 | Inherited definitions and validation | Own/inherited reads and writes agree; diamond identity deduplicates; cycles, duplicate-name conflicts and invalid `extends`/`properties` edits refuse atomically. |
| TPY-15 | Tagged single-value/keyed representation | Every key kind round-trips, moved positions have no extra identity, and lists/maps as one value are refused. |
| TPY-16 | Property-wise fallback, staging and no-op commit | Instrument a one-property read for no unrelated property gathering; inspect local changed-slot histories; verify call-time type checks, store-property ownership and no new change for no-op. |
| TPY-17 | Public contract boundary | Compare exported functions and store/handle/instance methods with core-py's accepted interface; factory/fault adapters remain private test fixtures. |
| TPY-18 | ID source and bootstrap manifest | Validate UUID source results, identical built-in IDs in several owners, deterministic collisions/refusals and distinct runtime membership despite matching logical test IDs. |
| TPY-19 | Deferred calls follow core-py | Implement required PYC-42 queries/listing and outcome calls; keep deferred interface additions and PYC-32's long random-query extension outside first-build completion. |
| TPY-20, TPY-21, TPY-22, TPY-23 | Explicitly deferred catalogue | No first-build claim for folder simulation, refusal injection or catalogue reopening; preserve capability-specific future acceptance tests separately. |
| TPY-24 | Definition helpers, builders and scalar/keyed reads | Match every PYC-14/15/21–25 acceptance/refusal, default removal/revision with stable shared definition identity, builder reuse and atomic failure preserving earlier staging. |
| TPY-25 | Complete versions and recorded parent bases | Diverging local sequences in a handle tree; `get_version`, integer/Version `at`, fixed-history bounds and `record_at` match an independent model of every change's base. |

Test the sorted-history helper independently for exact entry, inclusive/strict
predecessor and successor, walking forward from the first event, and refusal
of nonincreasing append. Run the required seven-handle tree: two chains of
three below the root, with COW-over-overlay and overlay-over-COW arrangements.
Rewrite visible values through different handles, compare every read against
an independent model, then merge top-down and in repeated seeded random orders.

Additional seam tests cover typed numeric/key collisions, bit-for-bit signed
zero and distinct NaN payload preservation versus query equality, arbitrary
integer round trips, absent raw reads
after definition detach, one-view metadata reads, same-unit refusal versus
independent-unit progress, stable query membership/metadata after staged edits,
commit or rollback,
builder reuse, closed unit
reads and invalid old session handles. Exercise controlled capture/publication
interleavings to prove no mixed ancestor view escapes. Fail candidate-build
steps before publication and verify every old view and the next usable writer.
Test first `get_handle` naming, concurrent same/different first names, failed
bootstrap and later wrong-name refusal through fresh sessions. Test closed
child and closed parent merge refusal separately, plus root/fixed/active-
transaction refusals, with no publication on any refused operation. A selected
merge of a COW child's inherited slot must restore its captured older value
over a newer parent value.
Exercise empty-root/one-parent lineage, runtime-owner separation, root UUID
equal to database UUID and refusal of foreign parents, cycles and unsupported
multiple-parent input. No file-header or directory-copy machinery belongs in
these model fixtures.

Outcome fixtures cover committed numbered and unnumbered operations, rollback,
no-change success, still-active lookup, fresh retry UUIDs and local number
reuse only when no intervening numbered commit took it. Through private failure
fixtures, verify retained base plus pending reads after commit I/O failure,
including values not previously read, permanent mutation/reopen refusal and
fresh-session independence. Keep explicit-close and ordinary-rollback cases
separate. Run real-fork refusal on supporting systems and marker-change tests
elsewhere; neither test implies sharing a memory database between processes.

For each compound helper, fail validation and each allocation before
installation; verify earlier staged writes, revision and existing query metadata
are unchanged, no candidate identity is visible, and the transaction remains
usable. ID-source call counts may increase on a failed helper.

Query integration checks specifically cover PY-37 through PY-41: no read while
building/validating a condition, AST delivery without facade filtering, flush
of dirty object edits before each run, no-condition enumeration, `first()`, and
repeated runs before/after both committed and staged changes. PYC-42 cases add
cold derived concepts, inherited definitions, recursive type links, repeated
concept descriptor sharing and metadata lifetime after cursor destruction.
Count the provider boundary: wrapping a match performs no follow-up identity,
concept or schema read, and no query/list run eagerly gathers every property
of each result or referenced target.

Within a transaction, stage value changes and schema edits independently.
Check that matching sees pending values while descriptor view/stamps identify
the starting committed schema, including after an overlay's parent commits.
A pending new concept yields an explicit unavailable-class-metadata result;
the object facade refuses its materialization without dropping the match or
reading another view. Retain cursor metadata through later edits, commit and
rollback and verify membership, identities and descriptors remain unchanged.
Separately verify later object attributes follow the original handle's normal
rules, including a transaction-created instance becoming absent on rollback.
Through gyldan-python, lookup/query/reference paths reuse the same canonical
object and repeated runs do not create sibling handles/classes or rebind it.

Focused query conformance and these integration cases are required now.
PYC-32's long randomized query extension remains deferred; the existing seeded
model traces remain required without silently promoting that extension.

Differential runs are orchestrated by core-py/gyldan-python: label created IDs
in traces if native identity injection is unavailable and compare their graph
through a bijection. Do not add a native dependency to run this repository's
own suite. Native durability, interprocess readers, OS faults and three-platform
native builds are outside what this reference can validate.

## Implementation sequence

The shared [design rationale](../../dev-docs/DESIGN_RATIONALE.md) supplies
cross-component reasoning; the behavior and algorithms needed here are defined
in the sections above.

1. Confirm core-py values/errors, built-in manifest, `Version`/`LayerChange`,
   required additions and proposed lifecycle spellings with its owner. Add
   the pure package and private construction fixture; verify TPY-17's public
   boundary and no native/YIDL/filesystem dependency.
2. Implement frozen state records, sorted history lookup, root bootstrap and
   first-request naming, with simple cutoff reads and deterministic ID fixtures.
3. Implement private transactions, validation, attempt outcomes, no-op comparison
   and immutable publication. Test mutation/build failures, rollback, stale
   retained views and process guards before adding children.
4. Add full views, immutable direct-parent lists, both child modes and qualified
   histories, with controlled concurrent-publication tests, the seven-handle
   model fixture and independent-unit writer guards.
5. Add schema helpers, builders, query evaluation and atomic merge. Implement
   PYC-42 listing/query results with owned descriptors, separate matching and
   class-schema views, explicit unavailable-class metadata and original-handle
   binding. Run focused query conformance and existing seeded differential
   model traces; keep PYC-32's long random-query extension deferred.
6. Bind gyldan-python's object suite to the private construction fixture.
   Validate lifecycle/provider separation and packaging on supported Python
   targets; folder tests stay with their provider.

Completion requires every nondeferred TPY acceptance row, complete model ABC
coverage and the Python-only conformance suite to pass. Provider/consumer
handshakes still needed are cross-layer history ordering/view selection,
bootstrap fixtures, selected-merge dependency ordering and proposed
result/type spellings. They do not authorize a catalogue, native backend,
migration subsystem or external dependency in this repository.

## Provider decisions and scope findings

Core-py's open decision 1 does not yet choose whether `get_concept_instance`
accepts a derived concept or exact concept only. The reference must use the
provider's eventual rule and matching conformance case; query listing's
required inclusion of derived instances does not settle this separate call.
Core/core-py also retain a decision about cross-layer history ordering and the
view chosen for an inherited event. The ancestor-first policy above is a
coordinated design proposal, not a new requirement imposed by this member.
These decisions affect corresponding acceptance cases, while ordinary
same-layer reads, writes and history can be implemented independently.

PYC-42 settles query/list identity and class-metadata delivery. Its exact
Python result/graph accessor spellings remain a core-py handshake, not a
missing capability or a reason to add permanent query handles. It does not
settle the separate cold scalar-reference or live value-cache boundaries
recorded in core-py's design. Those affect broader object-attribute guarantees;
returning complete query metadata and focused query conformance do not depend
on adding a scalar batch API.

TPY-20 through TPY-23 and the current deferred core-py provider interface do
not authorize an in-memory folder catalogue in this pass. The practical
limitation is that this reference cannot validate folder selection, directory
discovery or paused-rebuild repair; those tests use the native folder provider.
This does not block the required memory model or object-layer tests. Adding
that catalogue requires a separate scope decision when its requirements are
promoted. No external dependency change is required or established here.
