"""The control plane's job fan-out over the split and ingest services.

The three processes are one code tree with one operator. The clients that cross
a process boundary live in `rag_core.proxy.client`; `jobs` here merges what the
two services report with what this process owns.
"""
