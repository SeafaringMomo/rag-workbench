"""Helpers shared by tests in more than one group.

Test files are grouped by the plane they exercise (`control/`, `split/`,
`ingest/`, `storage/`), so a helper one group needs must not live in a test
module of another group -- importing `tests.control.test_x` from
`tests/ingest/` couples two suites that are meant to run apart.
"""
from __future__ import annotations


def run_inline(monkeypatch, module, name: str, *, function: bool = False):
    """Swap a module's pool for an inline executor and run the submitted body.

    The runners submit to a `ThreadPoolExecutor`, whose `submit()` does not copy
    contextvars -- the point of the test is that the *body* opens the scope
    itself rather than inheriting one.
    """
    from concurrent.futures import ThreadPoolExecutor as _Pool

    class Inline:
        def submit(self, fn, *args, **kwargs):
            return _Pool(max_workers=1).submit(fn, *args, **kwargs)

    # `pool` is a function that returns the executor; `split_pool` in the old
    # route module was the executor itself. Both are supported so a call site
    # can move without rewriting its test.
    monkeypatch.setattr(module, name, (lambda: Inline()) if function else Inline())
