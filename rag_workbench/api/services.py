"""Starting and stopping the two services from the control plane.

The control plane owns no engine and runs neither plane; this module only
decides whether the `rag-split` / `rag-ingest` processes are up. It never reads
or writes their ledgers, job rows or settings — the only calls it makes are
`GET /v1/healthz` and `GET /v1/jobs`, and the only file it writes is its own
record of the PIDs it started.

Three states matter to the UI, and they are deliberately distinct:

- `running`  — a child of this process, alive right now.
- `external` — something answers on the port that this process did not start
  (a manual `python -m rag_split`, a systemd unit, or a
  child left behind by a previous control plane). It is observed, never
  adopted and never stopped.
- `stopped`  — nothing answers.

A second control plane must not manage the same services, so every mutating
call takes an exclusive `flock` on `data/services.lock`; the loser reports a
conflict instead of racing the winner's children.
"""
from __future__ import annotations

import errno
import fcntl
import json
import logging
import os
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from rag_core.config import settings
from rag_core.paths import DATA_DIR, LOGS_DIR, PROJECT_ROOT
from rag_core.proxy.client import ServiceClient, ServiceError

logger = logging.getLogger(__name__)

STATE_DIR: Path = DATA_DIR
STATE_FILE = "services.json"
LOCK_FILE = "services.lock"


@dataclass(frozen=True)
class ServiceProcess:
    name: str
    label: str
    url: str
    module: str

    @property
    def log_path(self) -> Path:
        return LOGS_DIR / f"services-{self.name}.log"


SERVICES: dict[str, ServiceProcess] = {
    "split": ServiceProcess(name="split", label="切分服务",
                            url=settings.split_service_url,
                            module="rag_split.app"),
    "ingest": ServiceProcess(name="ingest", label="入库服务",
                             url=settings.ingest_service_url,
                             module="rag_ingest.app"),
}

RUNNING_JOB_STATES = {"running", "queued"}


class ServiceConflict(RuntimeError):
    """The request cannot be carried out without taking over someone's process."""


class ServiceBusy(RuntimeError):
    """The service has jobs in flight; stopping it would cancel them."""

    def __init__(self, count: int):
        super().__init__(f"{count} job(s) are still running")
        self.count = count


def _port_open(url: str) -> bool:
    parsed = urlparse(url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 80
    try:
        with socket.create_connection((host, port), timeout=0.5):
            return True
    except OSError:
        return False


def _healthy(url: str) -> bool:
    """`/v1/healthz` within 2s — cheap, and only ever a loopback port."""
    import httpx

    try:
        ServiceClient(base_url=url, timeout=httpx.Timeout(2.0), name=url).request(
            "GET", "/v1/healthz")
        return True
    except ServiceError:
        return False


class ServiceControl:
    """The registry. One instance per process; `service_control()` returns it."""

    def __init__(self) -> None:
        self._managed: dict[str, subprocess.Popen] = {}
        self._pids: dict[str, int] = {}
        self._lock_fd: int | None = None
        # `flock` is advisory per open file description, so two threads of THIS
        # process holding two descriptors on the same file still conflict. The
        # autostart below starts one thread per service, and both call
        # `acquire()`: without this mutex the slower thread loses the probe and
        # reports "another control plane is managing the services" about its
        # own process, leaving that service stopped. Seen four times in
        # `logs/app.log` before this lock existed.
        self._acquire_lock = threading.Lock()

    # ------------------------------------------------------------- locking
    def acquire(self) -> bool:
        """Take the cross-process lock. False means another *process* owns it."""
        with self._acquire_lock:
            if self._lock_fd is not None:
                return True
            STATE_DIR.mkdir(parents=True, exist_ok=True)
            fd = os.open(STATE_DIR / LOCK_FILE, os.O_RDWR | os.O_CREAT, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                os.close(fd)
                if exc.errno in (errno.EACCES, errno.EAGAIN):
                    return False
                raise
            self._lock_fd = fd
            return True

    def release(self) -> None:
        with self._acquire_lock:
            if self._lock_fd is None:
                return
            try:
                fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
            finally:
                os.close(self._lock_fd)
                self._lock_fd = None

    # -------------------------------------------------------------- state
    def _record(self) -> dict[str, int]:
        try:
            return json.loads((STATE_DIR / STATE_FILE).read_text())
        except (OSError, ValueError):
            return {}

    def _write_record(self) -> None:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        (STATE_DIR / STATE_FILE).write_text(json.dumps(self._pids))

    def _alive(self, name: str) -> bool:
        proc = self._managed.get(name)
        return proc is not None and proc.poll() is None

    def status(self) -> list[dict]:
        return [self._status_of(name) for name in SERVICES]

    def _status_of(self, name: str) -> dict:
        spec = SERVICES[name]
        if self._alive(name):
            return {"name": name, "label": spec.label, "status": "running",
                    "managed": True, "pid": self._managed[name].pid,
                    "url": spec.url, "busy": self._busy_or_zero(name), "error": ""}
        if _port_open(spec.url):
            return {"name": name, "label": spec.label, "status": "external",
                    "managed": False, "pid": self._record().get(name),
                    "url": spec.url, "busy": self._busy_or_zero(name), "error": ""}
        return {"name": name, "label": spec.label, "status": "stopped",
                "managed": False, "pid": None, "url": spec.url, "busy": 0,
                "error": ""}

    def _busy_or_zero(self, name: str) -> int:
        try:
            return self.busy(name)
        except Exception:  # a probe must never take a page down
            logger.debug("busy probe failed for %s", name, exc_info=True)
            return 0

    def busy(self, name: str) -> int:
        """Jobs in flight, from the service's own ledger. Never cached.

        A service that does not answer has no jobs we can see, so an
        unreachable probe counts as zero: the caller is deciding whether to
        stop a process, and "could not ask" must not read as "busy forever".
        """
        spec = SERVICES[name]
        try:
            body = ServiceClient(base_url=spec.url, timeout=5,
                                 name=spec.label).request(
                "GET", "/v1/jobs", params={"limit": 200})
        except ServiceError:
            return 0
        return sum(1 for job in body.get("jobs") or []
                   if job.get("status") in RUNNING_JOB_STATES)

    # -------------------------------------------------------------- start
    def start(self, name: str) -> dict:
        spec = SERVICES[name]  # KeyError for an unknown name, before any side effect
        if not self.acquire():
            raise ServiceConflict("another control plane is managing the services")
        if self._alive(name):
            return self._status_of(name)
        if _port_open(spec.url):
            logger.info("service %s already answers on %s; not starting it",
                        name, spec.url)
            return self._status_of(name)

        spec.log_path.parent.mkdir(parents=True, exist_ok=True)
        with open(spec.log_path, "ab") as log:
            proc = subprocess.Popen(
                [sys.executable, "-m", spec.module],
                cwd=str(PROJECT_ROOT),
                env=os.environ.copy(),
                stdout=log, stderr=subprocess.STDOUT,
                # Detached: a control-plane restart must not kill a service
                # that is halfway through a job.
                start_new_session=True,
            )
        self._managed[name] = proc
        self._pids[name] = proc.pid
        self._write_record()
        logger.info("started %s (pid %d)", name, proc.pid)

        error = ""
        if not self._wait_healthy(spec.url):
            error = ("service started but its health check never came up; "
                     f"see {spec.log_path}")
            logger.warning("%s pid %d: %s", name, proc.pid, error)
        result = self._status_of(name)
        result["error"] = error
        return result

    def _wait_healthy(self, url: str) -> bool:
        deadline = time.monotonic() + float(settings.service_start_timeout)
        while time.monotonic() < deadline:
            if _healthy(url):
                return True
            time.sleep(0.2)
        return False

    # --------------------------------------------------------------- stop
    def stop(self, name: str, *, force: bool = False) -> dict:
        spec = SERVICES[name]
        if not self.acquire():
            raise ServiceConflict("another control plane is managing the services")
        if not self._alive(name):
            if _port_open(spec.url):
                raise ServiceConflict(
                    f"{name} is external: it was not started by this process")
            return self._status_of(name)

        count = self.busy(name)
        if count and not force:
            raise ServiceBusy(count)

        proc = self._managed[name]
        proc.terminate()
        try:
            proc.wait(timeout=float(settings.service_stop_timeout))
        except subprocess.TimeoutExpired:
            logger.warning("%s did not exit in %.0fs; killing it", name,
                           settings.service_stop_timeout)
            proc.kill()
            proc.wait(timeout=5)
        self._managed.pop(name, None)
        self._pids.pop(name, None)
        self._write_record()
        logger.info("stopped %s", name)
        return self._status_of(name)

    # ------------------------------------------------------- lifecycle
    def shutdown(self) -> None:
        """Stop the children this process started, except any with work in flight.

        The button refuses a busy stop for a reason; a control-plane exit is the
        same action without a user to answer it, so an idle service is stopped
        and a busy one is left running. It was started detached and reports its
        outcome to the control plane's `documents` table, so leaving it costs
        nothing but a process the next control plane finds as `external`.
        """
        for name in list(self._managed):
            try:
                if self.busy(name):
                    logger.warning(
                        "leaving %s running: it has jobs in flight (pid %d)",
                        name, self._managed[name].pid)
                    continue
                self.stop(name, force=True)
            except Exception:
                logger.exception("shutdown could not stop %s", name)
        self.release()

    def autostart(self) -> None:
        """Bring both services up; a failure is logged, never raised."""
        # Concurrently: serially, two services that never become healthy would
        # delay the server's first request by twice the start timeout.
        def one(name: str) -> None:
            try:
                result = self.start(name)
                if result.get("error"):
                    logger.warning("autostart %s: %s", name, result["error"])
            except Exception:
                logger.exception("autostart failed for %s", name)

        threads = [threading.Thread(target=one, args=(name,), daemon=True)
                   for name in SERVICES]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()


_control: ServiceControl | None = None


def service_control() -> ServiceControl:
    global _control
    if _control is None:
        _control = ServiceControl()
    return _control
