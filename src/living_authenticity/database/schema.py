import pyarrow as pa

VECTOR_DIMENSION = 1024

# The ``position`` field is optional metadata describing where the
# stored text sat in its source file. Tables created before this field
# was introduced simply lack it; writers must tolerate its absence
# rather than rewriting or migrating existing vector data.
#
# The ``is_core`` field preserves explicit, machine-verifiable identity
# and provenance distinguishing Core-derived content from ordinary knowledge
# notes. Tables created without it tolerate its absence.
def knowledge_vector_schema(dimension: int = VECTOR_DIMENSION) -> pa.Schema:
    dim = int(dimension) if isinstance(dimension, int) and not isinstance(dimension, bool) and dimension > 0 else VECTOR_DIMENSION
    return pa.schema([
        pa.field("id", pa.string()),
        pa.field("text", pa.string()),
        pa.field("source", pa.string()),
        pa.field("position", pa.int64(), nullable=True),
        pa.field("is_core", pa.bool_(), nullable=True),
        pa.field("core_hash", pa.string(), nullable=True),
        pa.field("embedding", pa.list_(pa.float32(), dim)),
    ])


KNOWLEDGE_VECTOR_SCHEMA = knowledge_vector_schema(VECTOR_DIMENSION)
