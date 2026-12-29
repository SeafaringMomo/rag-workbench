"""The clients for the split and ingest services.

Everything that crosses a process boundary lives here, so the route layer says
"call the split service" rather than building an HTTP request: the clients make
failures readable. The job fan-out stays in the control plane, which owns the
`jobs` tables it merges.
"""
