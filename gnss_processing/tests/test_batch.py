"""
Tests of the batch runner (D-117): the batch-file checks, the task expansion, the
command lines, the state file (resume, retry, block), and the time limit.

The notebooks do not run here.  A stand-in runner or a short Python command
takes their place, so the tests need no data and no Jupyter kernel.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest
import yaml

from batch.config import BatchConfigError, load_batch
from batch.jobs import build_command, expand
from batch.runner import BatchPaths, run_batch, run_command
from batch.state import BLOCKED, FAILED, PASSED, PENDING, RUNNING, BatchLock, BatchState

DEFAULTS = {"job_timeout_s": 60, "cell_timeout_s": 30, "retries": 0, "min_free_gb": 0}


class FakeCatalog:
    """Two experiments: 'A' (exp 0, channels 0 and 1) and 'B' (exp 1, channel 0)."""

    def __init__(self):
        self.experiments = {"A": (0, [0, 1]), "B": (1, [0])}

    def experiment_index(self, experiment):
        entry = self.experiments.get(experiment)
        return None if entry is None else entry[0]

    def channel_indices(self, experiment):
        return list(self.experiments[experiment][1])


def write_batch(tmp_path: Path, jobs: list[dict], **extra) -> Path:
    data = {"batch_name": "t", "defaults": dict(DEFAULTS), "jobs": jobs, **extra}
    path = tmp_path / "batch.yml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def nb_job(name, **kw):
    return {"name": name, "kind": "notebook", "notebook": "03", **kw}


# ---------------------------------------------------------------- config checks

def test_load_valid_batch(tmp_path):
    cfg = load_batch(write_batch(tmp_path, [
        {"name": "p", "kind": "pipeline", "experiment": "A", "channels": [1]},
        nb_job("n", set={"DATA_MODE": '"synthetic"'}, after=["p"]),
    ], collects_dir="data"))
    assert cfg.jobs[0].channels == (1,)
    assert cfg.jobs[1].overrides == {"DATA_MODE": '"synthetic"'}
    assert cfg.collects_dir == (tmp_path / "data").resolve()


@pytest.mark.parametrize("jobs, text", [
    ([nb_job("a b")], "name"),
    ([{"name": "x", "kind": "shell"}], "kind"),
    ([nb_job("x", notebook="09")], "notebook"),
    ([nb_job("x", tiemout_s=5)], "tiemout_s"),
    ([nb_job("x"), nb_job("x")], "unique"),
    ([nb_job("x", after=["y"]), nb_job("y")], "not a job above"),
    ([{"name": "p", "kind": "pipeline", "experiment": "A", "notebooks": ["03"]}], "notebooks"),
    ([{"name": "p", "kind": "pipeline", "experiment": "A", "channels": [-1]}], "channels"),
    ([{"name": "s", "kind": "script", "script": "scripts/no_such_file.py"}], "script"),
])
def test_bad_batch_is_refused_with_the_key_name(tmp_path, jobs, text):
    with pytest.raises(BatchConfigError, match=text):
        load_batch(write_batch(tmp_path, jobs))


def test_missing_default_is_refused(tmp_path):
    path = write_batch(tmp_path, [nb_job("x")])
    data = yaml.safe_load(path.read_text())
    del data["defaults"]["min_free_gb"]
    path.write_text(yaml.safe_dump(data))
    with pytest.raises(BatchConfigError, match="defaults.min_free_gb"):
        load_batch(path)


# ---------------------------------------------------------------- expansion

def test_expand_makes_one_task_per_channel_and_links_dependencies(tmp_path):
    cfg = load_batch(write_batch(tmp_path, [
        {"name": "p", "kind": "pipeline", "experiment": "A"},
        {"name": "q", "kind": "pipeline", "experiment": "Z"},
        {"name": "r", "kind": "pipeline", "experiment": "B", "channels": [0, 5]},
        nb_job("n", after=["p"]),
    ]))
    tasks = {t.task_id: t for t in expand(cfg, FakeCatalog())}
    assert list(tasks) == ["p.ch0", "p.ch1", "q", "r.ch0", "r.ch5", "n"]
    assert "not in the collects folder" in tasks["q"].error
    assert tasks["r.ch0"].error is None and "channel 5" in tasks["r.ch5"].error
    assert tasks["n"].depends_on == ("p.ch0", "p.ch1")


def test_commands(tmp_path):
    cfg = load_batch(write_batch(tmp_path, [
        {"name": "p", "kind": "pipeline", "experiment": "B", "signals": ["GpsL5"],
         "args": ["--reference", "1, 2, 3"]},
        nb_job("n", set={"PRN": "5"}, stop_before="## 6. Tracking"),
    ]))
    tasks = expand(cfg, FakeCatalog())
    pipeline = build_command(tasks[0], cfg, FakeCatalog(), "py", tmp_path)
    assert pipeline == ["py", "-m", "pipeline_gui", "--experiment", "1", "--channel", "0",
                        "--notebooks", "00,01,02", "--cell-timeout-s", "30", "--signals", "GpsL5",
                        "--reference", "1, 2, 3"]
    notebook = build_command(tasks[1], cfg, FakeCatalog(), "py", tmp_path)
    assert notebook[:3] == ["py", str(Path("scripts") / "run_notebook.py"), "03"]
    assert "PRN=5" in notebook and str(tmp_path / "n.ipynb") in notebook
    assert notebook[-2:] == ["--stop-before", "## 6. Tracking"]


# ---------------------------------------------------------------- runner and state

class FakeRunner:
    """Pass or fail each task from a table; record the order of the calls."""

    def __init__(self, results):
        self.results = results
        self.calls = []

    def __call__(self, cmd, log_path, timeout_s, env):
        task_id = Path(log_path).stem
        self.calls.append(task_id)
        outcome = self.results.get(task_id, 0)
        if isinstance(outcome, list):
            outcome = outcome.pop(0)
        return outcome, "" if outcome == 0 else f"exit code {outcome}"


def run(tmp_path, jobs, results, **kw):
    cfg = load_batch(write_batch(tmp_path, jobs))
    tasks = expand(cfg, FakeCatalog())
    paths = BatchPaths(tmp_path / "out")
    runner = FakeRunner(results)
    code = run_batch(cfg, tasks, FakeCatalog(), paths, runner=runner, say=lambda _m: None, **kw)
    state = json.loads(paths.state.read_text())["tasks"]
    return code, runner.calls, {k: v["status"] for k, v in state.items()}, paths


def test_failure_does_not_stop_other_tasks_and_blocks_dependents(tmp_path):
    jobs = [nb_job("a"), nb_job("b", after=["a"]), nb_job("c")]
    code, calls, status, paths = run(tmp_path, jobs, {"a": 1})
    assert calls == ["a", "c"]
    assert status == {"a": FAILED, "b": BLOCKED, "c": PASSED}
    assert code == 1
    assert "| a | failed |" in paths.summary.read_text()
    assert not paths.lock.exists()


def test_second_start_resumes_and_retry_failed_runs_failed_again(tmp_path):
    jobs = [nb_job("a"), nb_job("b", after=["a"]), nb_job("c")]
    run(tmp_path, jobs, {"a": 1})
    _code, calls, status, _ = run(tmp_path, jobs, {})
    assert calls == []                                  # c passed; a failed and is not retried
    assert status["a"] == FAILED and status["b"] == BLOCKED
    code, calls, status, _ = run(tmp_path, jobs, {}, retry_failed=True)
    assert calls == ["a", "b"] and code == 0
    assert set(status.values()) == {PASSED}


def test_retries_from_the_batch_file(tmp_path):
    _code, calls, status, _ = run(tmp_path, [nb_job("a", retries=2)], {"a": [1, 1, 0]})
    assert calls == ["a", "a", "a"] and status["a"] == PASSED


def test_running_task_in_old_state_runs_again(tmp_path):
    path = tmp_path / "state.json"
    path.write_text(json.dumps({"tasks": {"a": {"status": RUNNING, "attempts": 1}}}))
    state = BatchState(path, ["a", "b"])
    assert state.tasks["a"].status == PENDING and "interrupted" in state.tasks["a"].message
    assert state.tasks["b"].status == PENDING


def test_low_disk_stops_the_batch(tmp_path):
    cfg_path = write_batch(tmp_path, [nb_job("a")])
    data = yaml.safe_load(cfg_path.read_text())
    data["defaults"]["min_free_gb"] = 1e12
    cfg_path.write_text(yaml.safe_dump(data))
    cfg = load_batch(cfg_path)
    runner = FakeRunner({})
    code = run_batch(cfg, expand(cfg, FakeCatalog()), FakeCatalog(), BatchPaths(tmp_path / "out"),
                     runner=runner, say=lambda _m: None)
    assert code == 3 and runner.calls == []


def test_lock_refuses_a_live_runner(tmp_path):
    lock = BatchLock(tmp_path / "batch.lock")
    lock.acquire()                         # this process holds it
    with pytest.raises(RuntimeError, match="another runner"):
        BatchLock(tmp_path / "batch.lock").acquire()
    lock.release()
    BatchLock(tmp_path / "batch.lock").acquire()


def test_run_command_logs_and_stops_at_time_limit(tmp_path):
    log = tmp_path / "logs" / "x.log"
    code, message = run_command([sys.executable, "-c", "print('hello')"], log, 30, dict(os.environ))
    assert code == 0 and "hello" in log.read_text()
    code, message = run_command([sys.executable, "-c", "import time; time.sleep(30)"], log, 1, dict(os.environ))
    assert code is None and "time limit" in message


def test_status_read_keeps_a_running_task_running(tmp_path):
    """`python -m batch status` reads while a runner works: it must not show "interrupted"."""
    path = tmp_path / "state.json"
    state = BatchState(path, ["a"])
    state.tasks["a"].status = RUNNING
    state.save()
    assert BatchState(path, ["a"], recover=False).tasks["a"].status == RUNNING
    assert BatchState(path, ["a"]).tasks["a"].status == PENDING
