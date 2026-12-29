"""The two chunkers both planes share.

The split plane produces slices; the ingest plane renders and indexes the same
slices. Both need to agree on which unit an engine measures in, and on the
exact splitter an engine would apply — so the chunkers live in the contract
layer, below both planes rather than in either one.

* :mod:`units` names each engine's unit;
* :mod:`char` holds the workbench character chunker;
* :mod:`token` holds LightRAG's own token chunker, its tokenizer and the
  vendored tiktoken cache adoption.
"""
