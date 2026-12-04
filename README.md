# gyldan-test-py

A readable in-memory reference database for Python 3.12 and later. The
implementation is Python and uses `gyldan-core-py` and `gyldan-validator`.
Validator wheels supply the native regex and Unicode primitives. Building
Validator from source requires a C++ toolchain.

```python
from gyldan_core import PropertyType, PropertyValue
from gyldan_testing import MemoryStorage

store = MemoryStorage()
root = store.get_handle("example")
root.start_transaction()
identity = root.get_concept("concept").get_concept_builder("Item").build()
concept = root.get_instance(identity)
concept.define_property("count", PropertyType.BIGINT, False)
item_id = concept.create_instance()
root.get_instance(item_id).set_property(
    "count", PropertyValue(2 ** 300, PropertyType.BIGINT)
)
root.commit()
```

The first root request chooses its name. Writes require an explicit transaction.
Each handle numbers its own changes. A child can have ordered overlay and COW
links. An overlay follows its parent between operations and pins it for a
transaction. A COW link keeps its complete creation-time view. The first
parent owns creation and lists the child. `Version` captures the full graph,
and `ancestor(path=...)` selects an exact occurrence when a handle appears
through several branches. History and query metadata retain immutable views.
Query results remain bound to the original handle for subsequent property reads.

For a sibling workspace checkout, `uv sync --extra test` installs the local
Core Py and Validator dependencies, and `uv run pytest` runs the tests. See
[implementation notes](dev-docs/IMPLEMENTATION.md) for scope and the
[catalogue/history API](../gyldan-core-py/dev-docs/CATALOG_AND_HISTORY_API.md).

The public object-facing reading, snapshot, tagged-key and membership APIs are
specified in [Core Py's API addendum](../gyldan-core-py/dev-docs/OBJECT_LAYER_API.md).

```python
from gyldan_testing import MemoryCatalog

folder = MemoryCatalog()
store = folder.create("example")
root = store.get_handle("main")
reader = folder.open(name="example", read_only=True)
assert reader.database_id() == store.database_id()
```

The catalogue implements folder selection and session behavior without files.
`folder.databases()` preserves names, UUIDs and diagnostics; multiple databases
require an explicit selector. `refuse` and `hold_writer` are test setup helpers.
