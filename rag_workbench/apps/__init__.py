"""The two services' entry points.

Each is a small FastAPI app with its own ledger; neither mounts the WebUI, the
document table or the other plane's routes. They run on the same code tree and
the same `.env` as `rag-workbench`, so a change to a splitter or an index reaches
both without a release step -- which is the only way the downloaded slices and
the indexed slices stay the same bytes.
"""
