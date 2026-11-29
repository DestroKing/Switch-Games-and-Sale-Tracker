"""Launching workers, and refusing to launch two.

The terminal version of this trap was real: collect finishes, you press Enter
once to clear a pause, then again out of habit, and a multi-minute network
operation restarts with no confirmation. A browser offers three ways to do the
same thing -- double-click, refresh, second tab -- so the guard has three
layers and the authoritative one lives in the database.
"""

from __future__ import annotations

import os
import sqlite3
import sys
import time
from pathlib import Path

import pytest

from switch_tracker.core import db
from switch_tracker.web import runs
from switch_tracker.web.runs import PidLock, RunAlreadyActive, RunLauncher, _default_spawn, _process_alive


@pytest.fixture
def conn(tmp_path: Path) -> sqlite3.Connection:
    connection = db.connect(tmp_path / "r.db")
    db.ensure_schema(connection)
    return connection


@pytest.fixture
def lock(tmp_path: Path) -> PidLock:
    return PidLock(tmp_path / "run.lock")


def launcher(conn: sqlite3.Connection, lock: PidLock, spawned: list[list[str]] | None = None):
    sink = spawned if spawned is not None else []

    def fake_spawn(command: list[str]) -> int:
        sink.append(command)
        # Our own PID, because a REAL spawn returns a live process. Returning
        # a made-up number would make the lock look stale the instant it was
        # written, and reap_stale would helpfully undo the run we just made.
        return os.getpid()

    return RunLauncher(conn, lock, spawn=fake_spawn)


class TestStarting:
    def test_creates_a_run_and_spawns_a_worker(self, conn, lock) -> None:
        spawned: list[list[str]] = []
        handle = launcher(conn, lock, spawned).start("collect")

        assert handle.run_id == 1
        assert handle.pid == os.getpid()
        assert spawned and "collect" in spawned[0]
        assert "--run-id" in spawned[0]

    def test_passes_the_run_id_to_the_worker(self, conn, lock) -> None:
        """The worker must write into the run the dashboard already created."""
        spawned: list[list[str]] = []
        handle = launcher(conn, lock, spawned).start("collect")
        assert str(handle.run_id) in spawned[0]


class TestConcurrencyGuard:
    def test_refuses_a_second_run_while_one_is_active(self, conn, lock) -> None:
        started = launcher(conn, lock)
        started.start("collect")
        with pytest.raises(RunAlreadyActive):
            started.start("collect")

    def test_refuses_across_launcher_instances(self, conn, lock) -> None:
        """A refresh creates a new request, not a new database."""
        launcher(conn, lock).start("collect")
        with pytest.raises(RunAlreadyActive):
            launcher(conn, lock).start("probe")

    def test_permits_a_new_run_after_the_previous_finished(self, conn, lock) -> None:
        first = launcher(conn, lock)
        handle = first.start("collect")
        first.finish(handle.run_id)
        assert launcher(conn, lock).start("collect").run_id == 2

    def test_reports_the_active_run(self, conn, lock) -> None:
        assert launcher(conn, lock).active() is None
        handle = launcher(conn, lock).start("collect")
        assert launcher(conn, lock).active() == handle.run_id

    def test_a_failed_spawn_releases_everything_it_took(self, conn, lock) -> None:
        """Otherwise one bad launch wedges the app until the file is deleted."""

        def exploding_spawn(command: list[str]) -> int:
            raise OSError("cannot start worker")

        failing = RunLauncher(conn, lock, spawn=exploding_spawn)
        with pytest.raises(OSError, match="cannot start worker"):
            failing.start("collect")

        assert lock.read_pid() is None
        assert launcher(conn, lock).active() is None
        row = conn.execute("SELECT status, detail FROM run_store").fetchone()
        assert row is None or row["status"] == "failed"


class TestStalePidReaping:
    def test_a_lock_held_by_a_dead_process_is_reclaimed(self, conn, lock) -> None:
        """A machine that slept or a worker that was killed must not wedge the app.

        A PID check is a fact. A timeout would be a guess -- and a legitimate
        600-second browser run would trip any sane one.
        """
        conn.execute("INSERT INTO run (started_at) VALUES ('t0')")
        lock.write_pid(999_999)  # a PID that cannot be running

        reclaimed = launcher(conn, lock)
        reclaimed.reap_stale()

        assert lock.read_pid() is None
        row = conn.execute("SELECT finished_at FROM run WHERE id = 1").fetchone()
        assert row["finished_at"] is not None

    def test_the_interrupted_run_is_marked_failed_with_a_reason(self, conn, lock) -> None:
        conn.execute("INSERT INTO run (started_at) VALUES ('t0')")
        conn.execute("INSERT INTO store VALUES ('s','S','u','SHOPIFY','INR',2,1)")
        lock.write_pid(999_999)

        launcher(conn, lock).reap_stale()

        kinds = [r["kind"] for r in conn.execute("SELECT kind FROM run_event WHERE run_id=1")]
        assert "run_finished" in kinds

    def test_a_live_lock_is_left_alone(self, conn, lock) -> None:
        conn.execute("INSERT INTO run (started_at) VALUES ('t0')")
        lock.write_pid(os.getpid())  # very much alive
        launcher(conn, lock).reap_stale()
        assert lock.read_pid() == os.getpid()

    def test_start_reaps_before_giving_up(self, conn, lock) -> None:
        """A dead lock must not make the button permanently unusable."""
        conn.execute("INSERT INTO run (started_at) VALUES ('t0')")
        lock.write_pid(999_999)
        handle = launcher(conn, lock).start("collect")
        assert handle.run_id == 2


class TestPidLock:
    def test_round_trips_a_pid(self, lock: PidLock) -> None:
        lock.write_pid(1234)
        assert lock.read_pid() == 1234

    def test_reads_nothing_when_absent(self, lock: PidLock) -> None:
        assert lock.read_pid() is None

    def test_treats_a_corrupt_lock_as_absent(self, lock: PidLock) -> None:
        """A truncated file must not be more permanent than a real lock."""
        lock.path.write_text("not a pid")
        assert lock.read_pid() is None

    def test_knows_its_holder_is_alive(self, lock: PidLock) -> None:
        lock.write_pid(os.getpid())
        assert lock.holder_alive() is True

    def test_knows_its_holder_is_gone(self, lock: PidLock) -> None:
        lock.write_pid(999_999)
        assert lock.holder_alive() is False

    def test_an_empty_lock_reads_as_no_holder(self, lock: PidLock) -> None:
        lock.path.write_text("")
        assert lock.read_pid() is None
        assert lock.holder_alive() is False


class TestLivenessLogicOnEveryPlatform:
    """The Linux liveness rules, with the OS calls simulated -- so they run on
    Windows too, not only in Linux CI. The real-process versions are below."""

    @pytest.fixture
    def posix(self, monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
        monkeypatch.setattr(runs.sys, "platform", "linux")
        monkeypatch.setattr(runs.os, "WNOHANG", 1, raising=False)
        monkeypatch.setattr(runs.os, "kill", lambda pid, sig: None)  # signal 0 "succeeds", as on a zombie
        return monkeypatch

    def test_a_reaped_zombie_is_dead_even_though_signal_0_succeeds(self, posix) -> None:
        posix.setattr(runs.os, "waitpid", lambda pid, flags: (pid, 0), raising=False)
        assert runs._process_alive(4242) is False

    def test_a_running_child_is_alive(self, posix) -> None:
        posix.setattr(runs.os, "waitpid", lambda pid, flags: (0, 0), raising=False)
        assert runs._process_alive(4242) is True

    def test_a_process_that_is_not_our_child_falls_back_to_signal_0(self, posix) -> None:
        def not_ours(pid: int, flags: int) -> tuple[int, int]:
            raise ChildProcessError

        posix.setattr(runs.os, "waitpid", not_ours, raising=False)
        assert runs._process_alive(4242) is True

    def test_start_time_is_parsed_after_the_last_parenthesis(self, tmp_path, monkeypatch) -> None:
        # comm may contain spaces and ")"; field 22 is the start time.
        stat = tmp_path / "stat"
        stat.write_text("77 (odd ) name) S " + " ".join(str(n) for n in range(4, 22)) + " 9876 rest")
        monkeypatch.setattr(runs, "Path", lambda _p: stat)
        assert runs._start_time(77) == "9876"

    def test_no_proc_means_no_start_time(self, monkeypatch, tmp_path) -> None:
        monkeypatch.setattr(runs, "Path", lambda _p: tmp_path / "missing")
        assert runs._start_time(77) is None

    def test_a_lock_written_without_a_start_time_is_a_bare_pid(self, lock, monkeypatch) -> None:
        """Windows has no /proc: the lock file stays byte-identical to the old format."""
        monkeypatch.setattr(runs, "_start_time", lambda pid: None)
        lock.write_pid(1234)
        assert lock.path.read_text(encoding="utf-8") == "1234"

    def test_a_pid_reused_by_another_process_is_not_the_holder(self, lock, monkeypatch) -> None:
        monkeypatch.setattr(runs, "_process_alive", lambda pid: True)
        monkeypatch.setattr(runs, "_start_time", lambda pid: "111")
        lock.write_pid(1234)  # recorded start 111
        monkeypatch.setattr(runs, "_start_time", lambda pid: "222")  # after a reboot
        assert lock.read_pid() == 1234
        assert lock.holder_alive() is False

    def test_the_same_process_is_still_the_holder(self, lock, monkeypatch) -> None:
        monkeypatch.setattr(runs, "_process_alive", lambda pid: True)
        monkeypatch.setattr(runs, "_start_time", lambda pid: "111")
        lock.write_pid(1234)
        assert lock.holder_alive() is True

    def test_reap_stale_clears_a_run_whose_pid_was_reused(self, conn, lock, monkeypatch) -> None:
        conn.execute("INSERT INTO run (started_at) VALUES ('t0')")
        monkeypatch.setattr(runs, "_process_alive", lambda pid: True)
        monkeypatch.setattr(runs, "_start_time", lambda pid: "111")
        lock.write_pid(1234)
        monkeypatch.setattr(runs, "_start_time", lambda pid: "222")

        launcher(conn, lock).reap_stale()

        assert launcher(conn, lock).active() is None
        assert lock.read_pid() is None


_POSIX = pytest.mark.skipif(sys.platform == "win32", reason="POSIX liveness")


def _wait_until_exited(pid: int) -> None:
    deadline = time.monotonic() + 5
    while _process_alive(pid) and time.monotonic() < deadline:
        time.sleep(0.05)


@_POSIX
class TestPosixLiveness:
    def test_a_finished_child_is_not_alive(self) -> None:
        """A zombie still answers signal 0; it must be reaped, not believed."""
        pid = _default_spawn([sys.executable, "-c", "pass"])
        _wait_until_exited(pid)
        assert _process_alive(pid) is False

    def test_a_crashed_worker_does_not_wedge_the_app(self, conn, lock) -> None:
        real = RunLauncher(conn, lock, spawn=lambda _cmd: _default_spawn([sys.executable, "-c", "pass"]))
        handle = real.start("collect")
        _wait_until_exited(handle.pid)

        real.reap_stale()

        assert real.active() is None
        detail = conn.execute(
            "SELECT detail FROM run_event WHERE run_id = ? ORDER BY seq DESC LIMIT 1", (handle.run_id,)
        ).fetchone()["detail"]
        assert "interrupted" in detail

    def test_a_reused_pid_is_not_the_holder(self, lock: PidLock) -> None:
        lock.path.write_text(f"{os.getpid()} 1")
        assert lock.holder_alive() is False

    def test_the_writer_is_recognised_by_its_start_time(self, lock: PidLock) -> None:
        lock.write_pid(os.getpid())
        assert lock.holder_alive() is True
        assert lock.read_pid() == os.getpid()

    def test_a_bare_pid_lock_is_still_honoured(self, lock: PidLock) -> None:
        lock.path.write_text(str(os.getpid()))
        assert lock.holder_alive() is True
