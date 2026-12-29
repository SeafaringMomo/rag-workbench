"""The current domain a model call belongs to.

A model call does not know why it is running: `registry.chat` serves chunking,
QA generation, entity extraction and chat alike. Rather than thread a domain
parameter through every layer that can reach the registry, the entry point of a
task sets one here and every `record_usage` call inside picks it up.

`ContextVar` is the carrier for three reasons, all verified against this code:

* `ThreadPoolExecutor.submit()` does **not** copy the caller's context, so a
  task body must `set()` its own scope rather than rely on the submitting
  thread (see the split plane's pool);
* `run_coroutine_threadsafe` **does** copy it, which is what carries the scope
  into LightRAG's dedicated loop thread;
* a nested pool needs `contextvars.copy_context()` explicitly, which the chunk
  and QA pools do.

Every `scoped()` block resets its token, so a scope never leaks into the next
task on a reused worker thread.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar

DOMAIN_OTHER = "other"
# The three domains the UI reports separately. `split` covers every model call a
# split job makes (AI anchors and Q&A pairs); `ingest` covers entity extraction
# and embedding; `chat` covers question answering.
DOMAIN_SPLIT = "split"
DOMAIN_INGEST = "ingest"
DOMAIN_CHAT = "chat"

_domain: ContextVar[str] = ContextVar("usage_domain", default=DOMAIN_OTHER)
_job_id: ContextVar[str] = ContextVar("usage_job_id", default="")


@contextmanager
def scoped(domain: str, job_id: str = ""):
    """Attribute every model call inside the block to `domain` and `job_id`."""
    domain_token = _domain.set(domain or DOMAIN_OTHER)
    job_token = _job_id.set(job_id or "")
    try:
        yield
    finally:
        _job_id.reset(job_token)
        _domain.reset(domain_token)


def current_domain() -> str:
    return _domain.get()


def current_job_id() -> str:
    return _job_id.get()
