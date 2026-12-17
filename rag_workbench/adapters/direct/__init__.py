"""The direct backend: the Milvus / MinIO / Neo4j SDKs.

Kept as the fallback for a deployment the store cannot reach, and as the range
of behaviour the store adapter is held to. `rag_workbench.runtime` chooses
between the two; nothing here chooses for itself.
"""
