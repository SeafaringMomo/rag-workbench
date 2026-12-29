"""The control plane starts and stops the two services; it owns nothing inside them."""
from __future__ import annotations

import dataclasses
import subprocess
import threading
from pathlib import Path

import pytest

from rag_workbench.api import services as services_module


class FakeProc:
    def __init__(self, pid: int):
        self.pid = pid
        self._alive = True
        self.returncode = None

    def poll(self):
        return None if self._alive else 0

    def terminate(self):
        self._alive = False

    def kill(self):
        self._alive = False

    def wait(self, timeout=None):
        self._alive = False
        return 0


@pytest.fixture()
def control(tmp_path, monkeypatch):
    """A control object with its state files under a temp directory."""
    monkeypatch.setattr(services_module, "STATE_DIR", tmp_path)
    # `Settings` is a frozen dataclass, so a shortened wait is a replaced
    # instance rather than an attribute write. Production code still reads
    # `settings.service_start_timeout`.
    monkeypatch.setattr(services_module, "settings", dataclasses.replace(
        services_module.settings,
        service_start_timeout=0.2, service_stop_timeout=0.2))
    spawned: list[tuple] = []
    procs: list[FakeProc] = []

    def fake_popen(argv, **kwargs):
        proc = FakeProc(1000 + len(procs))
        spawned.append((argv, kwargs))
        procs.append(proc)
        return proc

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    # A freshly spawned service is "healthy" immediately: probing is a port
    # check and these tests have no server.
    monkeypatch.setattr(services_module, "_healthy", lambda url: True)
    # Nothing is listening on these ports in the suite.
    monkeypatch.setattr(services_module, "_port_open", lambda url: False)
    return services_module.ServiceControl(), spawned, procs


def test_start_spawns_the_service_module_and_records_the_pid(control) -> None:
    ctl, spawned, procs = control

    result = ctl.start("split")

    assert result["status"] == "running" and result["managed"] is True
    assert result["pid"] == procs[0].pid
    argv, kwargs = spawned[0]
    assert argv[1:] == ["-m", "rag_split.app"]
    assert kwargs["start_new_session"] is True

    ctl.start("ingest")
    ingest_argv, _ = spawned[1]
    # The ingest service moved into its own package: the spawn module is
    # `rag_ingest.app`, not the retired `rag_workbench.apps.ingest_app`.
    assert ingest_argv[1:] == ["-m", "rag_ingest.app"]


def test_starting_a_service_that_is_already_up_is_a_no_op(control, monkeypatch) -> None:
    ctl, spawned, _ = control
    monkeypatch.setattr(services_module, "_port_open", lambda url: True)

    result = ctl.start("split")

    assert spawned == []
    assert result["status"] == "external" and result["managed"] is False


def test_stop_terminates_only_a_managed_process_and_clears_the_record(control) -> None:
    ctl, _, procs = control
    ctl.start("split")

    result = ctl.stop("split")

    assert procs[0].poll() is not None
    assert result["status"] == "stopped"
    assert ctl._managed == {}


def test_stop_of_an_external_service_is_refused(control, monkeypatch) -> None:
    ctl, _, _ = control
    monkeypatch.setattr(services_module, "_port_open", lambda url: True)
    with pytest.raises(services_module.ServiceConflict, match="external"):
        ctl.stop("split")


def test_stop_with_jobs_in_flight_is_refused_unless_forced(control, monkeypatch) -> None:
    ctl, _, procs = control
    ctl.start("split")
    monkeypatch.setattr(ctl, "busy", lambda name: 2)

    with pytest.raises(services_module.ServiceBusy) as exc:
        ctl.stop("split")
    assert exc.value.count == 2
    assert procs[0].poll() is None, "a refused stop must not signal the process"

    assert ctl.stop("split", force=True)["status"] == "stopped"


def test_a_second_control_instance_cannot_manage_the_same_services(control, tmp_path, monkeypatch) -> None:
    ctl, _, _ = control
    other = services_module.ServiceControl()

    assert ctl.acquire() is True
    assert other.acquire() is False
    ctl.release()


def test_an_unknown_service_name_is_rejected(control) -> None:
    ctl, _, _ = control
    with pytest.raises(KeyError):
        ctl.start("worker")


def test_a_service_that_never_answers_is_reported_running_with_an_error(
        control, monkeypatch) -> None:
    """A spawned process is not healthy just because it exists.

    The button must stay useful when the child dies on import: status says
    running (the PID is live), and `error` says health never came up.
    """
    ctl, _, procs = control
    monkeypatch.setattr(services_module, "_healthy", lambda url: False)

    result = ctl.start("split")

    assert result["status"] == "running"
    assert "health" in result["error"].lower()
    assert procs[0].poll() is None


def test_shutdown_leaves_a_busy_service_running(control, monkeypatch) -> None:
    """A control-plane exit must not discard work the button would refuse to.

    `stop(force=True)` on shutdown skipped the busy guard, so Ctrl-C on a
    running split cancelled it with no 409, no count and no confirm. An idle
    service is still cleaned up; a busy one is left to finish (it is detached,
    and the next control plane sees it as external).
    """
    ctl, _, procs = control
    ctl.start("split")
    ctl.start("ingest")
    monkeypatch.setattr(ctl, "busy", lambda name: 2 if name == "split" else 0)

    ctl.shutdown()

    assert procs[0].poll() is None, "split had jobs in flight; it must survive"
    assert procs[1].poll() is not None, "ingest was idle and is stopped"
    assert list(ctl._managed) == ["split"]


def test_autostart_starts_both_services_concurrently(control, monkeypatch) -> None:
    """The spec says concurrent; serially a failing pair blocks startup 2x."""
    ctl, _, _ = control
    seen: list[str] = []
    overlapped: list[bool] = []
    started = threading.Event()

    def slow_start(name):
        seen.append(name)
        if len(seen) == 1:
            # Held until the other start has begun. A serial implementation
            # never gets there, and the timeout is recorded rather than
            # raised: `autostart` swallows per-service errors by design.
            overlapped.append(started.wait(timeout=1.0))
        started.set()
        return {"name": name, "status": "running", "error": ""}

    monkeypatch.setattr(ctl, "start", slow_start)
    ctl.autostart()
    assert sorted(seen) == ["ingest", "split"]
    assert overlapped == [True], "the two starts ran one after the other"


def test_two_threads_of_one_process_share_the_lock(control, monkeypatch) -> None:
    """Autostart starts one thread per service and both call `acquire()`.

    `flock` is per open file description, so two descriptors from the *same*
    process do conflict. Without a thread mutex the slower autostart thread lost
    the probe and reported "another control plane is managing the services"
    about its own process, leaving that service stopped -- the split service
    was missing from `/api/services` on every start in `logs/app.log` before
    this was fixed. `start` is real here (Popen is faked); only the two calls
    that need a live server are stubbed.
    """
    ctl, _, procs = control
    errors: list[str] = []
    results: dict[str, dict] = {}
    barrier = threading.Barrier(2, timeout=5)

    def start(name):
        barrier.wait()          # both threads reach acquire() together
        try:
            results[name] = ctl.start(name)
        except services_module.ServiceConflict as exc:
            errors.append(f"{name}: {exc}")

    threads = [threading.Thread(target=start, args=(name,))
               for name in ("split", "ingest")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert errors == [], "a thread called this process's own lock foreign"
    assert set(results) == {"split", "ingest"}
    assert all(result["status"] == "running" for result in results.values())
    assert len(procs) == 2
