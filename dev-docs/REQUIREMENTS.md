# gyldan-test-py: requirements

Status: 16 November 2026. Requirements, with proposed interfaces. A signature
marked *proposed* is a starting point for review, not a decision.

## Purpose

gyldan-test-py is a gyldan database written in plain Python, held in memory,
for tests. It implements the interface of
[gyldan-core-py](../../gyldan-core-py/dev-docs/REQUIREMENTS.md) and nothing
more.

It has two jobs:

- **Speed.** Code written against the Python interface is tested with no
  native build, no folder and no other process.
- **Reference.** It is simple enough to read and be sure of. The same
  conformance tests run against it and against the native database, so a
  difference between them is a fault in one of them.

## Where it sits

- **Uses:** gyldan-core-py, and the Python standard library.
- **Used by:** the tests of
  [gyldan-python](../../gyldan-python/dev-docs/REQUIREMENTS.md), and the
  tests of any program written against the Python interface. See
  [the repository map](../../dev-docs/repo-map.md).
- **Python:** 3.12 or later.

## Requirements

### The store

- **TPY-1.** It is pure Python and imports only the standard library and
  gyldan-core-py. Installing it needs no compiler.
- **TPY-2.** It implements every abstract class of gyldan-core-py and passes
  that repository's conformance suite.
- **TPY-3.** It keeps everything in memory and is gone with the process.
- **TPY-4.** It is written to be read. Where a simple way and a fast way give
  the same answers, it takes the simple one.
- **TPY-5.** It keeps the whole history: a value at any earlier change can be
  read, and a handle can be fixed at any earlier change.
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

### The catalogue

- **TPY-20.** *Later.* It supplies a catalogue in memory that stands for a folder of
  databases, so that code which opens, creates and chooses a database is
  tested without files.
- **TPY-21.** *Later.* The catalogue in memory holds any number of databases, each with
  an id, and gives each as a store of TPY-2.
- **TPY-22.** *Later.* A test can put the catalogue in memory into each state a real
  folder can be in that a caller has to handle: no database; one; several; a
  database that is refused; a database that another writer holds. It then
  behaves as the native database does in that state.
- **TPY-23.** *Later.* A database opened twice from one catalogue in memory is one
  database: what is committed through one is read through the other. A second
  writer is refused while the first has a transaction open.

## Interface (proposed)

Module `gyldan_testing`.

```python
class MemoryStorage(Storage):
    """A database in memory. Implements gyldan_core.Storage."""
    def __init__(self, *, ids: Callable[[], str] | None = None) -> None: ...
    def get_handle(self, key: str) -> Handle: ...


class MemoryCatalog:
    """Stands for a folder of databases (TPY-20)."""
    def __init__(self) -> None: ...

    def create(self, *, database_id: str | None = None) -> MemoryStorage: ...
    def open(self, database_id: str | None = None, *, read_only: bool = False) -> Storage: ...
    def databases(self) -> list[str]: ...

    # Setting up states for a test (TPY-22)
    def refuse(self, database_id: str, reason: str) -> None: ...
    def hold_writer(self, database_id: str) -> ContextManager[None]: ...
```

`open` with no id opens the only database and is refused, with the named
error of gyldan-core-py, if there is none or more than one.

## Tests required

- The conformance suite of gyldan-core-py.
- TPY-8: the same calls twice give the same ids and change numbers.
- TPY-22 and TPY-23: each state set up and seen through the interface.

## Out of scope

- Anything on disk, and anything shared between processes.
- Speed. It is fast because it does little, not because it is tuned.
- The object layer: gyldan-python tests its own on this store.

## Settled choices

Choices that need no further decision.

- **History is indexed by a sorted structure,** searched for the newest entry
  at or before a change.

## Deferred

Not in the first build. Each is an addition that can be made later without
undoing what is built first.

- **The catalogue in memory:** TPY-20 to TPY-23. It is needed only once
  opening a database is part of the Python interface, which is settled with
  gyldan-core-py's additions.

Decisions that go with them, to be made then:

- **Whether the catalogue appears in the Python interface at all.** TPY-20
  to TPY-23 follow from requirement PYC-11 of gyldan-core-py. If opening a
  database stays outside the interface, the catalogue in memory has no user.

## Open decisions

None.
