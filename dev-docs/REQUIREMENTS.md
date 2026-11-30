# gyldan-test-py: requirements

Status: 16 November 2026. Requirements, with proposed interfaces. A signature
marked *proposed* is a starting point, not a decision.

## Purpose

gyldan-test-py is a gyldan database written in plain Python, held in memory,
for tests. It implements the interface of
[gyldan-core-py](../../gyldan-core-py/dev-docs/REQUIREMENTS.md), each call
added to that interface included, and nothing more.

It has two jobs:

- **Speed.** Code written against the Python interface is tested in process
  using an in-memory database and installed Python packages.
- **Reference.** It is simple enough to read and be sure of. The same
  conformance tests run against it and against the native database, so a
  difference between them is a fault in one of them.

## Where it sits

- **Uses:** gyldan-core-py, gyldan-validator and the Python standard library.
- **Used by:** no repository. Tests use it: those of the object layer of
  [gyldan-python](../../gyldan-python/dev-docs/REQUIREMENTS.md), and those
  of any program written against the Python interface. See
  [the repository map](../../dev-docs/repo-map.md).
- **Python:** 3.12 or later.

## Requirements

### The store

- **TPY-1.** Its own implementation is pure Python. Installing from wheels
  needs no compiler. Gyldan Validator supplies the native primitives needed
  by its Python rule evaluator.
- **TPY-2.** It implements every abstract class of gyldan-core-py and passes
  that repository's conformance suite.
- **TPY-17.** It adds no public function or method to a store, a handle or an
  instance beyond the interface of gyldan-core-py. What a test needs beyond
  that interface is in the interface below.
- **TPY-3.** It keeps everything in memory and is gone with the process.
- **TPY-4.** It is written to be read. Where a simple way and a fast way give
  the same answers, it takes the simple one.
- **TPY-5.** It keeps the whole history: a value at any earlier change can be
  read, and a handle can be fixed at any earlier change.
- **TPY-25.** Each handle numbers its own changes, and a view takes the
  change number of every layer it reads when it starts, as gyldan-core-py
  states (PYC-33 to PYC-36). Every change keeps its base, the change number
  of each parent layer its transaction read, and a handle fixed at one of its
  own changes reads its parents at that base.
- **TPY-6.** It supports child handles of both modes and merges.
- **TPY-7.** There is one store here, not two that differ in how they index
  the same data.
- **TPY-8.** Given the same calls and the same source of ids, it gives the
  same ids and the same change numbers on every run.
- **TPY-9.** It raises the error classes of gyldan-core-py, and raises them in
  the same cases as the native database.
- **TPY-10.** It is not shipped as part of a product. It is a dependency of
  tests.
- **TPY-11.** Its own tests are written for `pytest`.
- **TPY-12.** It is installed as `gyldan-test-py` and imported as
  `gyldan_testing`.

### The model it keeps

- **TPY-13.** A concept's name, its properties and the concepts it extends,
  and a definition's name, type, required flag, default and the rest, are
  ordinary property values. Each is read and written through the same calls
  as any value and has history, so that a concept is defined and read on
  this store as on the native database.
  A definition's optional value-only validator is stored as JSON metadata
  and checked when a definition or default is written. Data assignments
  use the validator in the effective definition. The built-in shared name
  definition installs the identifier rule.
- **TPY-14.** It follows extension between concepts as gyldan-core states it:
  inherited properties are written and read like a concept's own, and the
  writes to `extends` and `properties` are checked.
- **TPY-24.** `define_property`, `use_property`, a builder and a read that
  finds no value follow the rules gyldan-core-py states for them (PYC-14,
  PYC-15 and PYC-21 to PYC-25), refusal for refusal, so that code written
  against the interface runs unchanged on this store and on the native
  database.
- **TPY-15.** It holds a list or a map as a keyed property of single values,
  with keys of every kind, and refuses a list or a map given as one value.
  The tagged key identifies the slot. A live keyed entry has an incarnation.
  A map resolves its effective placement from that incarnation, applicable
  activation rows and the captured ordered-parent view. An ordinary value
  update retains authored placement and repeat provenance. A map write that
  adopts a later list entry keeps its effective raw-incarnation position and
  absent recipe.
- **TPY-16.** A child reads through to its parent one property at a time. A
  read of one property reads no other, and no instance is kept gathered. A
  transaction records changes to value, presence or effective map placement,
  and one that changed
  nothing takes no change number. A store property is kept with history
  under its transaction's change number and belongs to one handle. A value
  is checked against its property's type when the call is made. If a
  transaction edits schema that can govern assignments, commit checks surviving
  value writes against the final pending schema, even if the edit was restored.
  Schema activation initializes existing entries before the new binding becomes
  visible. The publisher captures and reserves every affected live overlay
  scope, including shared descendants reached through multiple ordered parents.
  The reservation applies even when the captured population is empty. The
  same frontier is reserved for an existing detached definition changed to
  map, since a live overlay can attach it. The plan respects COW boundaries
  and shares the publisher's rank reservations with final slot effects in
  the same immutable root. If lower schema changes would replace or lose
  placements in a continuing map, the publisher captures the exact prior
  positions and recipes of its surviving incarnations, along with the final
  placements of new incarnations. Historical captures use only placement
  evidence within their selected versions and preserve the existing
  ordered-parent precedence.
- **TPY-18.** An id is the text of a UUID, taken from the source of ids. The
  built-in concepts have the ids gyldan-core-py fixes.
- **TPY-19.** It implements each call added to the interface of
  gyldan-core-py, with the same answers as the native database. The calls
  follow Core Py's current ABCs and API addenda; no separate list is kept here.
- **TPY-26.** Migration prepare and preflight use pinned committed views
  and detached candidate schema and values. They leave model publications,
  history, attempts and writer ownership intact. Assessment includes live
  inheriting overlays and retains COW birth ancestry. Migration preflight
  refuses multiple-parent topologies.
- **TPY-27.** A trial runner receives immutable old records and detached
  target records. Conversion, projection and value validation report through
  the Core Py assessment interface. Supported provider mutations refuse
  reentry while invoking a runner or delivering an assessment report row.
- **TPY-28.** Live reads evaluate stored transitions against a pinned source
  and stage one owned batch of values and receipts in the receiving attempt.
  A migration-read attempt can be adopted by an explicit transaction. Fixed
  views evaluate transiently. Queries and projections read the same captured
  logical values their conversions produce.

### The catalogue

- **TPY-20.** It supplies a catalogue in memory that stands for a folder of
  databases, so that code which opens, creates and chooses a database is
  tested without files.
- **TPY-21.** The catalogue in memory holds any number of databases, each with
  an id, and gives each as a store of TPY-2.
- **TPY-22.** A test can put the catalogue in memory into each state a real
  folder can be in that a caller has to handle: no database; one; several; a
  database that is refused; a handle of a database that another writer
  holds. It then behaves as the native database does in that state. A writer
  holds one handle, never a whole database: the other handles of that
  database can still be written.
- **TPY-23.** A database opened twice from one catalogue in memory is one
  database: what is committed through one is read through the other. A second
  writer of a handle is refused while the first has a transaction open on
  that handle. Writers of different handles are not refused.

## Implemented interface

Module `gyldan_testing`.

```python
class MemoryStorage(StorageIf):
    """A database in memory. Implements gyldan_core.StorageIf."""
    def __init__(self, *, ids: Callable[[], str] | None = None, database_id: str | None = None) -> None: ...   # ids: TPY-8, TPY-18
    def get_handle(self, key: str) -> Handle: ...


class MemoryCatalog(DatabaseCatalog):
    """Stands for a folder of databases (TPY-20)."""
    def __init__(self, *, ids: Callable[[], str] | None = None) -> None: ...

    def create(self, name: str, *, database_id: str | None = None) -> MemoryStorage: ...
    def open(self, database_id: str | None = None, *, name: str | None = None, root_journal: str | None = None, read_only: bool = False) -> StorageIf: ...
    def databases(self) -> list[DatabaseInfo]: ...

    # Setting up states for a test (TPY-22)
    def refuse(self, database_id: str, reason: str) -> None: ...
    def hold_writer(self, database_id: str, handle_id: str) -> ContextManager[None]: ...   # the handle's get_id()
```

`open` with no id opens the only database and is refused, with the
database-refused error of gyldan-core-py (PYC-29), if there is none or more
than one. A database set up with `refuse` is refused with the same error and
the reason given.

The module has no other public function. In particular the instance before
an instance's last change is got with `Handle.previous`.

## Tests required

- The conformance suite of gyldan-core-py.
- TPY-8: the same calls twice give the same ids and change numbers.
- TPY-25: a tree of handles in which each numbers its own changes; the
  version of each; a handle fixed at one of its own changes read against a
  model that keeps each change's base.
- TPY-13 to TPY-16: a concept defined and read back through plain property
  reads and writes; a list and a map as keyed properties, and each refused as
  one value.
- The history index of the settled choice, on its own: the entry at a
  change; the newest at or before a change; the newest strictly before; the
  oldest at or after, and strictly after; walking forward from the first
  entry; and refusal of an entry that is not greater than the last.
- A deep tree of handles: seven handles in two chains of three under the
  root, once with copy-on-write children above overlays and once the other
  way round; values rewritten many times through any handle that can see the
  instance; every read checked against a model; then merges from the top
  down, and several more passes in random order, checked at the root.
- TPY-22 and TPY-23: each state set up and seen through the interface; a
  held handle refuses a second writer while another handle of the same
  database is written.

## Out of scope

- Anything on disk, and anything shared between processes.
- Speed. It is fast because it does little, not because it is tuned.
- The object layer: gyldan-python tests its own on this store.

## Settled choices

Choices that need no further decision.

- **History is indexed by a sorted structure,** one for each property of
  each instance in each layer, searched for the newest entry at or before a
  change.

## Promoted catalogue and layer support

TPY-19 through TPY-23 are implemented. `MemoryCatalog` models a folder without
filesystem access. It preserves immutable diagnostics and shares database
owners across independent sessions. Selection, read-only mode and per-handle
writer guards follow [Core Py's API](../../gyldan-core-py/dev-docs/CATALOG_AND_HISTORY_API.md).
The same update implements explicit per-layer history, ordered multiple parents,
explicit merge destinations, derived lookup and keyed store writes. Core Py's
random-query conformance runs against this provider after each model operation.

Native directory scanning, journal/header validation, durability, rebuilding and
interprocess coordination remain outside this in-memory implementation. The
catalogue's refusal seam tests API error propagation, not real file recovery.

## Open decisions

None for the implemented pure Python scope. Native-provider agreement and
filesystem/fault acceptance require their own implementations and evidence.
