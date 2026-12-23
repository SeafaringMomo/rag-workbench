"""The LightRAG engine stack: the model bridge, the engine and the ingest step.

`bridge.py` adapts the workbench model registry to LightRAG's `llm_model_func` /
`EmbeddingFunc` contracts, `engine.py` owns one LightRAG instance and the event
loop it runs on, and `ingest.py` feeds a staged document through it. The import
order is one-way (`ingest -> engine -> bridge`); a reader of the engine never
needs the ingest step.
"""
from __future__ import annotations
