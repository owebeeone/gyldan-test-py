# gyldan-test-py

A readable, pure Python 3.12+ in-memory reference database. Its runtime imports
only `gyldan-core-py` and the standard library. Install with pip; no native build
is required. It is test support, not a persistent product database.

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
Each handle numbers its own changes. COW children retain their creation-time
parent view; overlay children follow the parent between operations and pin it
for a transaction. History and query metadata retain immutable views. Query
results remain bound to the original handle for subsequent property reads.

For a sibling workspace checkout, `uv sync --extra test` installs the local
Core Py dependency, and `uv run pytest` runs the tests. See
[implementation notes](dev-docs/IMPLEMENTATION.md) for scope and remaining
cross-layer history decisions. The folder catalogue remains deferred.

The public object-facing reading, snapshot, tagged-key and membership APIs are
specified in [Core Py's API addendum](../gyldan-core-py/dev-docs/OBJECT_LAYER_API.md).
