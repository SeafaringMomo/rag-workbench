"""The control plane's view of the split and ingest services.

The three processes are one code tree with one operator. Everything that crosses
a process boundary lives here, so the route layer says "call the split service"
rather than building an HTTP request: the clients make failures readable, and
`jobs` merges what the two services report with what this process owns.
"""
