"""Storage adapters.

One directory per backend. An adapter implements a port from
`rag_workbench.ports` and is the only place a storage SDK or HTTP client is
touched; nothing above this layer knows which backend is in use.
"""
