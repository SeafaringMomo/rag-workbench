# `tests/split` intermittently fails when the suite runs

**Status:** fixed (2026-12-22). Root cause found and pinned with a test that
fails without the fix.

## Symptom

Running `python -m pytest tests/split -q` fails intermittently, and fails more
often **immediately after a full-suite run in the same shell**. The failing test
varies between runs:

| Observed failure | Assertion |
|---|---|
| `test_the_original_is_kept_for_download` | reading the staged original gives `UnicodeDecodeError` (invalid UTF-8 at offset 3093) |
| `test_mineru_is_used_only_when_the_box_is_ticked` | `assert calls == [False, True]` got `[False, True, False]` — `parse_document` ran three times |
| (earlier) | the original file read back as `b""` |

The common thread is a test seeing **state it did not create**: a file whose
content belongs to another artifact, or an extra call recorded on a lambda the
test just installed.

## What is ruled out

- **Not the split tests' own staging.** `data/staging/` is clean before and
  after `pytest tests/split`; no `d1`/`d2`/`doc1` appear. Every test in
  `test_staging.py` takes the `root` fixture, and `test_split_service.py`'s
  `env` fixture patches `staging.settings`.
- **Not `test_split_service.py` alone.** 18/18 pass, repeatedly.
- **Not `test_staging.py` + `test_split_service.py`.** 29/29, repeatedly.
- **Not `test_split_app.py` + `test_split_service.py`.** 22/22, repeatedly.
- **Not `control` before `split`.** `tests/control tests/split` and the reverse
  both pass (282), so it is not that pair in one process.
- **No stray threads.** No `Thread`/`submit`/executor use in `tests/split`.

## What remains

The failure only shows up as a **separate process invocation after the full
suite** has run in the same shell — i.e. something the full suite leaves on
disk, not in process memory. `data/staging/` looks unchanged, so the candidate
is elsewhere: a ledger (`data/*.sqlite3`), `data/services.json`, a token file,
or a file under `data/` that a split test globs.

The `UnicodeDecodeError` at **offset 3093** is a strong clue: that is the size
of a `chunks.jsonl`/`text.txt`-shaped artifact, not a `b"body"` original. A
`source_path()` glob or a `document_dir()` resolving against the wrong root
would produce exactly that.

## Root cause

`POST /v1/jobs` hands the work to the process pool and returns immediately.
The test that submitted it then ends, `monkeypatch` restores the deployment's
`staging.settings`, and the pool thread is *still running*. When it reached
`staging_root()` it therefore read the restored value and wrote into the real
`data/staging`.

That is where `data/staging/d1` came from: a 3093-byte `chunks.jsonl` written
by a job whose test had already finished. The next run's
`test_the_original_is_kept_for_download` globbed `source.*` in that same
directory and read `chunks.jsonl` as its original — hence `UnicodeDecodeError`
at offset 3093. The other symptom (`parse_document` called three times) is the
same class: a job from an earlier test still running while the next test
installed its own spy.

The tests' own fixtures were correct. The bug was that a **job body resolved a
process-global path at run time**, so it could not survive the submitter
going away.

## Fix

`shared/staging.py` gained `bind_root()`: a context variable that
`staging_root()` prefers over `settings.staging_dir`. `run_split_job` and
`run_qa_job` take a `staging_root` argument, and the routes resolve
`str(staging.staging_root())` **on the request thread** and pass it in. A late
pool thread now carries the root it was submitted with, so a reverted patch —
or a settings change mid-job — cannot redirect it.

This also removes a real (if narrow) production hazard: a settings save during
a build would have split one document across two roots.

## Pin

`tests/split/test_split_app.py::test_a_submitted_job_writes_only_under_the_root_it_was_submitted_with`
drives the app, undoes the patch in `finally`, then checks the real root. It
fails without the fix (`AssertionError: the job wrote into the real staging
root .../data/staging`) and passes with it.

## Historical next steps (kept for the record)

1. Record the exact test order and the failing test's stack **with the full
   suite run first in the same shell**, capturing `-vv --tb=long`.
2. Before the failing run, snapshot `data/` (`find data -newermt`) so the
   leftover file is named rather than guessed.
3. Check `split.py`'s `parse_document` call for a path that can run twice
   (`_capture_mineru` on failure, a retry, or `documents_service.parse_document`
   being patched twice).
4. If it is a real ordering bug, pin it with a test that fails deterministically
   (e.g. run the two affected tests in that order in one file).

## Why this is a branch of its own

The grouping and the token-refresh fix (commit `739570e`) are complete and
verified; this flake predates the grouping and is unrelated to it. Keeping it
separate stops a green-but-shaky suite from blocking that work, without
pretending the flake is solved.
