# Service Process Control Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let the control plane start and stop the `rag-split` / `rag-ingest` processes, from its own startup and from buttons on the Overview page, without managing anything inside those services.

**Architecture:** A new `rag_workbench/api/services.py` owns a registry of `subprocess.Popen` handles, guarded by an `fcntl.flock` on `data/services.lock`, with a JSON file recording the PIDs it started. Routes under `/api/services` expose status and start/stop. The FastAPI lifespan starts both services when `AUTO_START_SERVICES` is true. The Overview page renders one row per service with a start/stop button.

**Tech Stack:** Python 3.12 (`subprocess`, `fcntl`, `httpx`), FastAPI, pytest; React 19 + TypeScript, react-query, vitest.

**Spec:** `docs/superpowers/specs/2026-12-22-service-process-control-design.md`

## Global Constraints

- Python 3.12; absolute `from rag_workbench...` imports; `logging`, never `print`; comments and commit messages in English.
- Each task ends with `.venv/bin/python -m pytest tests -q` green (full suite, ~45 s).
- Frontend tasks end with `cd webui && npm test -- --run` green and `npm run build` clean.
- `tests/test_api_surface.py` and `tests/test_web_ui.py` must not be modified; new endpoints are added to `tests/test_api_surface.py`'s pinned list **only** by adding to the existing test (that file is allowed to change — the constraint is that the existing assertions stay), and `endpoints.ts` cross-checks must keep passing.
- New configuration keys go into `.env.example` in the same change.
- The services own their state. This feature must never read or write a service's ledger, job rows or settings. It talks to a service only through `GET /v1/healthz` and `GET /v1/jobs?limit=200`.
- `AUTO_START_SERVICES` defaults to `true`; the test suite runs with it `false`.

## Review Focus

1. **A second control plane must not manage the same services.** Two instances, or a `--reload` restart, must not spawn a second child on the same ports; the loser reports a conflict rather than killing the winner's process.
2. **An externally started service must never be stopped by the control plane.** `managed: false` means observe only; a stop request for one returns 409.
3. **Stop with work in flight must not silently discard it.** A service with `running`/`queued` jobs must refuse a plain stop (409 with a count) and only stop on `force=true`.
4. **The suite must not spawn processes.** `TestClient(app)` runs the lifespan; with `AUTO_START_SERVICES=false` no child is started, and a test that accidentally enables it must fail loudly rather than leave orphans.
5. **A crash or kill of the control plane must not orphan children into a second owner.** PIDs are recorded; on restart a still-live unmanaged PID is reported as external, never adopted and never killed.

---

### Task 1: The process registry

**Files:**
- Create: `rag_workbench/api/services.py`
- Modify: `rag_workbench/config.py` (the three fields this task reads)
- Test: `tests/test_service_processes.py` (new)

**Interfaces:**
- Produces:
  - `class ServiceProcess` with fields `name: str` (`"split"`/`"ingest"`), `label: str`, `url: str`, `module: str`, `log_path: str`.
  - `SERVICES: dict[str, ServiceProcess]` keyed by `"split"` / `"ingest"`.
  - `class ServiceControl` with methods `status() -> list[dict]`, `start(name: str) -> dict`, `stop(name: str, *, force: bool = False) -> dict`, `autostart() -> None`, `shutdown() -> None`, `busy(name: str) -> int`.
  - `service_control() -> ServiceControl` (process-wide singleton).
  - Status dict: `{"name", "label", "status": "running"|"external"|"stopped", "managed": bool, "pid": int|None, "url": str, "busy": int, "error": str}`.
- Consumes: `rag_workbench.config.settings` (`split_service_url`, `ingest_service_url`, `service_start_timeout`, `service_stop_timeout`), `rag_workbench.paths.PROJECT_ROOT`, `LOGS_DIR`, `DATA_DIR`, `rag_workbench.proxy.client.ServiceClient`.
- Also produces in `config.py`: `auto_start_services: bool = _bool("AUTO_START_SERVICES", True)`, `service_start_timeout: int = int(os.getenv("SERVICE_START_TIMEOUT", "90"))`, `service_stop_timeout: int = int(os.getenv("SERVICE_STOP_TIMEOUT", "15"))`, placed beside `split_service_url`. Task 3 only wires the first one.

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_service_processes.py
"""The control plane starts and stops the two services; it owns nothing inside them."""
from __future__ import annotations

import os
import subprocess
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
    # The waits come from settings, so a test shortens them there rather than
    # patching a module constant the implementation would have to duplicate.
    monkeypatch.setattr(services_module.settings, "service_start_timeout", 0.2)
    monkeypatch.setattr(services_module.settings, "service_stop_timeout", 0.2)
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
    assert argv[1:] == ["-m", "rag_workbench.apps.split_app"]
    assert kwargs["start_new_session"] is True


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


def test_stop_of_an_external_service_is_refused(control) -> None:
    ctl, _, _ = control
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
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `.venv/bin/python -m pytest tests/test_service_processes.py -q`
Expected: FAIL — `ModuleNotFoundError: rag_workbench.api.services`

- [ ] **Step 3: Implement the registry in `rag_workbench/api/services.py`**

Key decisions:
- State lives in `STATE_DIR` (module constant `Path`, default `DATA_DIR`), file `services.json`, lock file `services.lock`.
- `acquire()` opens the lock file and calls `fcntl.flock(fd, LOCK_EX | LOCK_NB)`; returns `False` on `BlockingIOError`. `release()` unlocks and closes. The control object holds the fd.
- `start(name)` order: acquire lock → if `_managed[name]` alive, return it → if `_port_open(url)`, return external → `Popen([...], cwd=PROJECT_ROOT, start_new_session=True, stdout=log, stderr=STDOUT)` → record pid in `services.json` → poll `_healthy(url)` until `settings.service_start_timeout` → return status (a spawn whose health never comes up is still `running` but carries `error`).
- `stop(name, force)`: acquire → if not managed, raise `ServiceConflict("external")` → if `busy(name) > 0` and not `force`, raise `ServiceBusy(count)` → `terminate()`, `wait(settings.service_stop_timeout)`, `kill()` on timeout → clear record.
- `busy(name)`: `GET {url}/v1/jobs?limit=200` through `ServiceClient`, count `status in {"running","queued"}`; any `ServiceError` → `0`.
- `_healthy(url)`: `GET {url}/v1/healthz` through `ServiceClient` with a 2 s timeout, returns bool.
- `_port_open(url)`: `socket.create_connection((host, port), timeout=0.5)`.
- `status()`: managed-and-alive → `running`; else `_port_open` → `external`; else `stopped`.
- Exceptions: `class ServiceConflict(RuntimeError)` and `class ServiceBusy(RuntimeError)` with `count: int`.
- `autostart()` starts both, logs failures, never raises.
- `shutdown()` stops only managed processes (best effort; `force=True` so a shutdown does not hang).

- [ ] **Step 4: Run the tests to verify they pass**

Run: `.venv/bin/python -m pytest tests/test_service_processes.py -q`
Expected: PASS (7 tests)

- [ ] **Step 5: Run the full suite**

Run: `.venv/bin/python -m pytest tests -q`
Expected: PASS

- [ ] **Step 6: Commit**

```bash
git add rag_workbench/api/services.py tests/test_service_processes.py
git commit -m "feat: add a process registry for the split and ingest services"
```

---

### Task 2: The HTTP surface

**Files:**
- Create: `rag_workbench/api/routes/services.py`
- Modify: `rag_workbench/api/app.py` (include the router)
- Test: `tests/test_service_routes.py` (new)
- Modify: `tests/test_api_surface.py` (append the three routes to the existing pinned set)

**Interfaces:**
- Consumes: `services.service_control()`, `ServiceConflict`, `ServiceBusy` from Task 1.
- Produces: `GET /api/services`, `POST /api/services/{name}/start`, `POST /api/services/{name}/stop?force=`; error mapping 404 unknown name, 409 conflict/busy (busy body `{"detail": "...", "count": N}`).

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_service_routes.py
"""Start/stop routes: mapping the registry's outcomes onto HTTP."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from rag_workbench.api.app import app
from rag_workbench.api.routes import services as routes
from rag_workbench.api.services import ServiceBusy, ServiceConflict


class Fake:
    def __init__(self):
        self.calls: list[tuple] = []

    def status(self):
        return [{"name": "split", "label": "切分服务", "status": "running",
                 "managed": True, "pid": 11, "url": "http://127.0.0.1:8101",
                 "busy": 0, "error": ""}]

    def start(self, name):
        self.calls.append(("start", name))
        return {"name": name, "status": "running"}

    def stop(self, name, *, force=False):
        self.calls.append(("stop", name, force))
        return {"name": name, "status": "stopped"}


@pytest.fixture()
def fake(monkeypatch):
    instance = Fake()
    monkeypatch.setattr(routes, "service_control", lambda: instance)
    return instance


def test_status_lists_both_services(fake) -> None:
    body = TestClient(app).get("/api/services").json()
    assert body["services"][0]["name"] == "split"


def test_start_forwards_the_name(fake) -> None:
    response = TestClient(app).post("/api/services/split/start")
    assert response.status_code == 200
    assert fake.calls == [("start", "split")]


def test_stop_passes_force(fake) -> None:
    TestClient(app).post("/api/services/ingest/stop?force=true")
    assert fake.calls == [("stop", "ingest", True)]


def test_a_conflict_is_409(fake, monkeypatch) -> None:
    monkeypatch.setattr(fake, "stop", lambda *a, **k: (_ for _ in ()).throw(
        ServiceConflict("split was started outside the control plane")))
    response = TestClient(app).post("/api/services/split/stop")
    assert response.status_code == 409


def test_a_busy_stop_reports_the_count(fake, monkeypatch) -> None:
    monkeypatch.setattr(fake, "stop", lambda *a, **k: (_ for _ in ()).throw(
        ServiceBusy(3)))
    response = TestClient(app).post("/api/services/split/stop")
    assert response.status_code == 409
    assert response.json()["count"] == 3


def test_an_unknown_name_is_404(fake, monkeypatch) -> None:
    monkeypatch.setattr(fake, "start", lambda name: (_ for _ in ()).throw(KeyError(name)))
    assert TestClient(app).post("/api/services/worker/start").status_code == 404
```

- [ ] **Step 2: Run to verify they fail**

Run: `.venv/bin/python -m pytest tests/test_service_routes.py -q`
Expected: FAIL — no module `rag_workbench.api.routes.services`

- [ ] **Step 3: Implement the router and include it**

`routes/services.py` maps `KeyError` → 404, `ServiceConflict` → 409 with its message, `ServiceBusy` → 409 with `{"detail", "count"}`. In `api/app.py`, import and `app.include_router(services.router)` next to the other routers.

- [ ] **Step 4: Run to verify they pass**

Run: `.venv/bin/python -m pytest tests/test_service_routes.py -q`
Expected: PASS (7 tests)

- [ ] **Step 5: Pin the surface**

Append to `tests/test_api_surface.py::test_chat_system_and_usage_surface`'s set:

```python
        ("GET", "/api/services"),
        ("POST", "/api/services/{name}/start"),
        ("POST", "/api/services/{name}/stop"),
```

Run: `.venv/bin/python -m pytest tests/test_api_surface.py -q` → PASS.

- [ ] **Step 6: Run the full suite and commit**

Run: `.venv/bin/python -m pytest tests -q` → PASS.

```bash
git add rag_workbench/api/routes/services.py rag_workbench/api/app.py tests/test_service_routes.py tests/test_api_surface.py
git commit -m "feat: expose start and stop for the two services over HTTP"
```

---

### Task 3: Startup, shutdown, and keeping the suite clean

**Files:**
- Modify: `rag_workbench/api/app.py` (lifespan)
- Modify: `tests/conftest.py` (disable autostart before `config` is imported)
- Modify: `.env.example`
- Test: `tests/test_service_lifecycle.py` (new)

**Interfaces:**
- Consumes: `service_control()`, `ServiceControl.autostart()`, `.shutdown()`.
- Consumes: `settings.auto_start_services` (added in Task 1).

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_service_lifecycle.py
"""The lifespan starts the services when asked and stops only what it started."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from rag_workbench.api import services as services_module


def test_the_suite_never_autostarts(monkeypatch) -> None:
    """conftest sets AUTO_START_SERVICES=false before config is imported."""
    from rag_workbench.config import settings
    assert settings.auto_start_services is False


def test_lifespan_autostarts_and_shuts_down_managed_services(monkeypatch) -> None:
    calls: list[str] = []

    class Fake:
        def autostart(self):
            calls.append("autostart")

        def shutdown(self):
            calls.append("shutdown")

    monkeypatch.setattr("rag_workbench.api.app.services", _ctrl(calls), raising=False)
    from rag_workbench.api.app import app
    with TestClient(app):
        pass
    assert calls == ["autostart", "shutdown"]


def test_autostart_failure_does_not_fail_startup(monkeypatch) -> None:
    class Fake:
        def autostart(self):
            raise RuntimeError("ports taken")

        def shutdown(self):
            return None

    monkeypatch.setattr("rag_workbench.api.app.services", lambda: Fake(), raising=False)
    from rag_workbench.api.app import app
    with TestClient(app) as client:
        assert client.get("/api/config").status_code == 200
```

`_ctrl(calls)` is a factory in the test module: `return lambda: type("C", (), {"autostart": lambda self: calls.append("autostart"), "shutdown": lambda self: calls.append("shutdown")})()`.

- [ ] **Step 2: Run to verify they fail**

Run: `.venv/bin/python -m pytest tests/test_service_lifecycle.py -q`
Expected: FAIL — `settings.auto_start_services` missing / lifespan does not call the registry.

- [ ] **Step 3: Implement**

- `api/app.py` lifespan: after `runtime.startup()`, `if settings.auto_start_services: services().autostart()` wrapped in `try/except Exception: logger.exception(...)`; before `runtime.shutdown()`, `services().shutdown()` in the same guard.
- `tests/conftest.py`, before any `rag_workbench` import: `os.environ["AUTO_START_SERVICES"] = "false"` (module top, above the imports, with a comment saying why).
- `.env.example`: the three keys, under the service-split block.

- [ ] **Step 4: Run to verify they pass**

Run: `.venv/bin/python -m pytest tests/test_service_lifecycle.py -q`
Expected: PASS (3 tests)

- [ ] **Step 5: Run the full suite twice** (the second run catches leaked state files)

Run: `.venv/bin/python -m pytest tests -q && .venv/bin/python -m pytest tests -q`
Expected: PASS both times; no `data/services.json` created.

- [ ] **Step 6: Commit**

```bash
git add rag_workbench/config.py rag_workbench/api/app.py tests/conftest.py .env.example tests/test_service_lifecycle.py
git commit -m "feat: start the services with the control plane and stop them cleanly"
```

---

### Task 4: The Overview page controls

**Files:**
- Modify: `webui/src/api/endpoints.ts` (three functions)
- Modify: `webui/src/api/types.ts` (`ServiceControlRow`)
- Create: `webui/src/components/ServiceControls.tsx`
- Modify: `webui/src/pages/OverviewPage.tsx` (render the card)
- Test: `webui/src/test/service-controls.test.tsx` (new)

**Interfaces:**
- Consumes: `GET /api/services`, `POST /api/services/{name}/start|stop`.
- Produces: `fetchServices()`, `startService(name)`, `stopService(name, force)`; `interface ServiceControlRow { name, label, status: 'running'|'external'|'stopped', managed, pid, url, busy, error }`.

- [ ] **Step 1: Write the failing test**

```tsx
// webui/src/test/service-controls.test.tsx
it('starts a stopped service and shows the result', async () => {
  const calls: string[] = []
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input)
    calls.push(url)
    if (url === '/api/services' ) {
      return json({ services: [{ name: 'split', label: '切分服务',
        status: calls.some(c => c.includes('/start')) ? 'running' : 'stopped',
        managed: true, pid: null, url: 'http://127.0.0.1:8101', busy: 0, error: '' }] })
    }
    return json({ name: 'split', status: 'running' })
  }))
  render(<OverviewPage />)
  fireEvent.click(await screen.findByRole('button', { name: '启动' }))
  await waitFor(() => expect(calls.some(c => c.endsWith('/api/services/split/start'))).toBe(true))
})

it('warns before stopping a service with jobs in flight', async () => {
  const confirm = vi.spyOn(window, 'confirm').mockReturnValue(true)
  // ... status returns busy: 2 ...
  fireEvent.click(await screen.findByRole('button', { name: /停止（取消 2 个任务）/ }))
  expect(confirm).toHaveBeenCalled()
  await waitFor(() => expect(calls.some(c => c.endsWith('/stop?force=true'))).toBe(true))
})
```

- [ ] **Step 2: Run to verify it fails**

Run: `cd webui && npm test -- --run src/test/service-controls.test.tsx`
Expected: FAIL — no such button.

- [ ] **Step 3: Implement**

- `endpoints.ts`: the three functions, URLs written there only.
- `ServiceControls.tsx`: a `useQuery({queryKey: ['services'], queryFn: fetchServices, refetchInterval: 3000})`; one row per service: label, a status badge (`运行中（本进程管理）` / `运行中（外部启动）` / `未运行`), and a button — `启动` when stopped, `停止` when running+managed, `停止（取消 N 个任务）` when `busy > 0`, no button when `external` (title explains). Mutations invalidate `['services']` and toast the result.
- `OverviewPage.tsx`: render `<ServiceControls />` inside the 服务连通状态 card, above `HealthTable`.

- [ ] **Step 4: Run to verify it passes**

Run: `cd webui && npm test -- --run src/test/service-controls.test.tsx` → PASS; then `npm test -- --run` and `npm run build`.

- [ ] **Step 5: Commit**

```bash
git add webui/src/api/endpoints.ts webui/src/api/types.ts webui/src/components/ServiceControls.tsx webui/src/pages/OverviewPage.tsx webui/src/test/service-controls.test.tsx
git commit -m "feat: start and stop the services from the overview page"
```

---

### Task 5: Documentation and a live check

**Files:**
- Modify: `README.md`, `README.en.md` (§5 quick start, §10 limits)
- Modify: `AGENTS.md` (the three-process paragraph)
- Modify: `docs/SPLIT-INGEST-SERVICES.md` (P15 status, decision record)

- [ ] **Step 1: Update the docs** — README quick start gains: "the control plane starts both services itself (`AUTO_START_SERVICES`); the Overview page's 服务 card restarts or stops them. Running the services by hand is still supported and is detected as 外部启动."
- [ ] **Step 2: Verify live** — start only `app.py`, confirm the two services come up, the Overview card turns green, stop and start `split` from the card, and confirm upload→split still works after a restart.
- [ ] **Step 3: Run the full suite and commit**

```bash
git add README.md README.en.md AGENTS.md docs/SPLIT-INGEST-SERVICES.md
git commit -m "docs: describe the service start/stop controls"
```
