"""Restart admission uses real locks and survives an uncertain restart."""

import os
import select
import signal
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

from ferenda.lib import restartguard

SOURCE = Path(__file__).resolve().parents[1] / "ferenda/lib/restartguard.py"
ATTEMPT = """
import runpy
import sys
from pathlib import Path

guard = runpy.run_path(sys.argv[1])
try:
    handle = guard[sys.argv[3]](Path(sys.argv[2]))
except guard['Held']:
    print('denied', flush=True)
    sys.exit(75)
with handle:
    print('locked', flush=True)
    if sys.argv[3] == 'maintenance':
        guard['finish'](handle)
"""
CONTENDER = """
import runpy
import sys
from pathlib import Path

guard = runpy.run_path(sys.argv[1])
assert sys.stdin.readline() == 'start\\n'
try:
    handle = guard[sys.argv[3]](Path(sys.argv[2]))
except guard['Held']:
    print('denied', flush=True)
    sys.exit(75)
with handle:
    print('locked', flush=True)
    assert sys.stdin.readline() == 'release\\n'
    if sys.argv[3] == 'maintenance':
        guard['finish'](handle)
"""
ORPHAN = """
import os
import runpy
import sys
import time
from pathlib import Path

guard = runpy.run_path(sys.argv[1])
registration = guard['writer'](Path(sys.argv[2]))
pid = os.fork()
if pid == 0:
    # External tools and forkserver children do not retain the main process FD.
    registration.abandon()
    for descriptor in (0, 1, 2):
        os.close(descriptor)
    trigger = Path(sys.argv[3])
    deadline = time.monotonic() + 5
    while not trigger.exists():
        if time.monotonic() >= deadline:
            os._exit(2)
        time.sleep(0.01)
    output = Path(sys.argv[4])
    staged = output.with_name(output.name + '.tmp')
    staged.write_text('orphan still writes')
    staged.replace(output)
    os._exit(0)
print(pid, flush=True)
sys.stdin.readline()
"""
POOL = """
import os
import runpy
import signal
import sys
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from multiprocessing import get_context
from pathlib import Path

guard = runpy.run_path(sys.argv[1])

def initialize():
    guard['protect_worker']()

def job():
    Path(sys.argv[2]).write_text('job ran')
    return os.getpid()

if __name__ == '__main__':
    pool = ProcessPoolExecutor(max_workers=1, mp_context=get_context('forkserver'),
                               initializer=initialize)
    try:
        try:
            pid = pool.submit(job).result(timeout=5)
        except BrokenProcessPool:
            print('denied', flush=True)
            sys.exit(75)
        print(pid, flush=True)
        command = sys.stdin.readline()
        if command == 'kill\\n':
            os.kill(pid, signal.SIGKILL)
        else:
            assert command == 'release\\n'
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
"""
CLASSIC_POOL = """
import os
import runpy
import sys
from multiprocessing import get_context
from pathlib import Path

guard = runpy.run_path(sys.argv[1])

def initialize():
    guard['protect_worker']()

def job():
    Path(sys.argv[2]).write_text('job ran')
    return os.getpid()

if __name__ == '__main__':
    pool = get_context('forkserver').Pool(processes=1, initializer=initialize)
    try:
        pid = pool.apply_async(job).get(timeout=5)
        print(pid, flush=True)
        assert sys.stdin.readline() == 'release\\n'
    except BaseException:
        pool.terminate()
        pool.join()
        raise
    else:
        pool.close()
        pool.join()
"""
EXTERNAL_WRITER = """
import os
import sys
import time
from pathlib import Path

ready = Path(sys.argv[1])
staged = ready.with_name(ready.name + '.tmp')
staged.write_text(str(os.getpid()))
staged.replace(ready)
trigger = Path(sys.argv[2])
deadline = time.monotonic() + 5
while not trigger.exists():
    if time.monotonic() >= deadline:
        sys.exit(2)
    time.sleep(0.01)
output = Path(sys.argv[3])
staged = output.with_name(output.name + '.tmp')
staged.write_text('external writer still runs')
staged.replace(output)
"""
RUN_ORPHAN = """
import runpy
import subprocess
import sys

guard = runpy.run_path(sys.argv[1])
guard['run']([sys.executable, '-I', '-c', sys.argv[2], *sys.argv[3:]],
             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
             stderr=subprocess.DEVNULL, check=True, timeout=5)
"""


@pytest.fixture
def directory(tmp_path):
    (tmp_path / "admission.lock").touch(mode=0o660)
    (tmp_path / "writers").mkdir()
    return tmp_path


@contextmanager
def child(*arguments):
    process = subprocess.Popen(
        [sys.executable, "-I", *map(str, arguments)], stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        yield process
    finally:
        if process.poll() is None:
            process.kill()
        process.communicate(timeout=5)


def line(process):
    ready, _, _ = select.select([process.stdout], [], [], 5)
    assert ready, "guard subprocess did not answer within five seconds"
    return process.stdout.readline()


def attempt(directory, mode):
    return subprocess.run(
        [sys.executable, "-I", "-c", ATTEMPT, str(SOURCE), str(directory), mode],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5,
    )


def stop_process_group(process):
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        assert process.poll() is not None
    process.communicate(timeout=5)


def test_a_writer_prevents_maintenance_in_another_process(directory):
    with restartguard.writer(directory):
        result = attempt(directory, "maintenance")
        assert result.returncode == 75
        assert result.stdout == "denied\n"
        assert (directory / "admission.lock").read_bytes() == b""


def test_maintenance_prevents_new_writers_in_another_process(directory):
    with restartguard.maintenance(directory) as maintenance:
        assert (directory / "admission.lock").read_bytes() == b"restart pending\n"
        result = attempt(directory, "writer")
        assert result.returncode == 75
        assert result.stdout == "denied\n"
        restartguard.finish(maintenance)
        # A cleared marker alone is insufficient: maintenance still holds EX.
        assert attempt(directory, "writer").returncode == 75
    assert attempt(directory, "writer").returncode == 0


def test_multiple_writers_can_hold_admission_together(directory):
    with restartguard.writer(directory):
        assert attempt(directory, "writer").returncode == 0


@pytest.mark.parametrize("round_number", range(5))
def test_simultaneous_writer_and_restart_never_both_enter(directory, round_number):
    with child("-c", CONTENDER, SOURCE, directory, "writer") as writer:
        with child("-c", CONTENDER, SOURCE, directory, "maintenance") as maintenance:
            for process in (writer, maintenance):
                process.stdin.write("start\n")
                process.stdin.flush()
            answers = [line(writer), line(maintenance)]
            assert sorted(answers) == ["denied\n", "locked\n"]
            winner = (writer, maintenance)[answers.index("locked\n")]
            output, error = winner.communicate(input="release\n", timeout=5)
            assert winner.returncode == 0, (output, error)
    assert attempt(directory, "writer").returncode == 0


def test_writer_process_death_keeps_a_persistent_registration(directory):
    with child("-c", CONTENDER, SOURCE, directory, "writer") as writer:
        writer.stdin.write("start\n")
        writer.stdin.flush()
        assert line(writer) == "locked\n"
        assert attempt(directory, "maintenance").returncode == 75
        writer.kill()
        writer.communicate(timeout=5)
    assert len(list((directory / "writers").iterdir())) == 1
    assert attempt(directory, "maintenance").returncode == 75


def test_maintenance_process_death_leaves_restart_blocked(directory):
    with child(SOURCE, "maintenance", directory) as maintenance:
        assert line(maintenance) == "locked\n"
        maintenance.kill()
        maintenance.communicate(timeout=5)
    assert (directory / "admission.lock").read_bytes() == b"restart pending\n"
    assert attempt(directory, "writer").returncode == 75
    assert attempt(directory, "maintenance").returncode == 75


def test_closing_maintenance_without_finish_requires_operator_recovery(directory):
    maintenance = restartguard.maintenance(directory)
    maintenance.close()
    assert (directory / "admission.lock").read_bytes() == b"restart pending\n"
    with pytest.raises(restartguard.Held):
        restartguard.writer(directory)
    with pytest.raises(restartguard.Held):
        restartguard.maintenance(directory)


def test_successful_cli_handshake_clears_marker_without_replacing_inode(directory):
    before = (directory / "admission.lock").stat().st_ino
    with child(SOURCE, "maintenance", directory) as maintenance:
        assert line(maintenance) == "locked\n"
        output, error = maintenance.communicate(input="release\n", timeout=5)
        assert maintenance.returncode == 0, error
        assert output == "released\n"
    assert (directory / "admission.lock").read_bytes() == b""
    assert (directory / "admission.lock").stat().st_ino == before
    with restartguard.writer(directory):
        pass


@pytest.mark.parametrize("input_text", ["", "release", "clear\n", "release now\n"])
def test_eof_or_invalid_cli_reply_keeps_restart_blocked(directory, input_text):
    with child(SOURCE, "maintenance", directory) as maintenance:
        assert line(maintenance) == "locked\n"
        output, error = maintenance.communicate(input=input_text, timeout=5)
        assert maintenance.returncode != 0, (output, error)
        assert output != "released\n"
    assert (directory / "admission.lock").read_bytes() == b"restart pending\n"
    assert attempt(directory, "writer").returncode == 75


@pytest.mark.parametrize("mode", ["writer", "maintenance"])
def test_missing_gate_is_an_error_and_is_not_created(tmp_path, mode):
    with pytest.raises(FileNotFoundError):
        getattr(restartguard, mode)(tmp_path)
    assert not (tmp_path / "admission.lock").exists()


@pytest.mark.parametrize("kind", ["symlink", "dangling-symlink", "directory",
                                  "hardlink", "world-writable", "fifo"])
@pytest.mark.parametrize("mode", ["writer", "maintenance"])
def test_unsafe_gate_is_denied_without_changing_its_target(tmp_path, kind, mode):
    gate = tmp_path / "admission.lock"
    target = tmp_path / "target"
    target.write_bytes(b"sentinel")
    if kind == "symlink":
        gate.symlink_to(target)
    elif kind == "dangling-symlink":
        gate.symlink_to(tmp_path / "missing")
    elif kind == "directory":
        gate.mkdir()
    elif kind == "hardlink":
        os.link(target, gate)
    elif kind == "world-writable":
        gate.touch()
        gate.chmod(0o666)
    else:
        os.mkfifo(gate)
    # A FIFO must also fail promptly, rather than hanging in open().
    result = attempt(tmp_path, mode)
    assert result.returncode != 0, result.stdout
    assert result.stdout != "locked\n"
    assert target.read_bytes() == b"sentinel"
    assert not (tmp_path / "missing").exists()


@pytest.mark.parametrize("mode", ["writer", "maintenance"])
def test_unknown_gate_content_is_never_read_as_free(directory, mode):
    gate = directory / "admission.lock"
    gate.write_bytes(b"unknown or incomplete state")
    with pytest.raises(restartguard.Held):
        getattr(restartguard, mode)(directory)
    assert gate.read_bytes() == b"unknown or incomplete state"
    # After an operator resolves the marker, a failed acquisition must not
    # retain a descriptor lock that blocks the next maintenance operation.
    gate.write_bytes(b"")
    with restartguard.maintenance(directory) as maintenance:
        restartguard.finish(maintenance)


@pytest.mark.parametrize("mode", ["writer", "maintenance"])
def test_open_failure_does_not_admit_work(directory, mode, monkeypatch):
    def denied(*arguments, **keywords):
        raise PermissionError("admission file cannot be opened")

    monkeypatch.setattr(restartguard.os, "open", denied)
    with pytest.raises(PermissionError):
        getattr(restartguard, mode)(directory)
    assert (directory / "admission.lock").read_bytes() == b""


def test_sync_failure_does_not_report_maintenance_ready(directory, monkeypatch):
    def failed_sync(descriptor):
        raise OSError("admission state cannot be synchronized")

    monkeypatch.setattr(restartguard.os, "fsync", failed_sync)
    with pytest.raises(OSError):
        restartguard.maintenance(directory)
    assert (directory / "admission.lock").read_bytes() == b"restart pending\n"
    with pytest.raises(restartguard.Held):
        restartguard.writer(directory)


def test_normal_writer_close_removes_only_its_own_registration(directory):
    first = restartguard.writer(directory)
    second = restartguard.writer(directory)
    assert first.fileno() >= 0
    assert len(list((directory / "writers").iterdir())) == 2
    first.close()
    assert first.closed
    first.close()
    assert len(list((directory / "writers").iterdir())) == 1
    with pytest.raises(restartguard.Held):
        restartguard.maintenance(directory)
    second.close()
    assert not list((directory / "writers").iterdir())
    with restartguard.maintenance(directory) as maintenance:
        restartguard.finish(maintenance)


def test_abandon_closes_descriptor_but_keeps_registration(directory):
    writer = restartguard.writer(directory)
    writer.abandon()
    assert writer.closed
    assert len(list((directory / "writers").iterdir())) == 1
    with pytest.raises(restartguard.Held):
        restartguard.maintenance(directory)


@pytest.mark.parametrize("kind", ["directory", "file", "symlink", "fifo"])
def test_any_abandoned_writer_entry_denies_restart_without_age_takeover(directory, kind):
    marker = directory / "writers" / "unknown-writer"
    if kind == "directory":
        marker.mkdir()
    elif kind == "file":
        marker.write_bytes(b"not a registration")
    elif kind == "symlink":
        marker.symlink_to(directory / "missing")
    else:
        os.mkfifo(marker)
    os.utime(marker, (1, 1), follow_symlinks=False)
    with pytest.raises(restartguard.Held):
        restartguard.maintenance(directory)
    assert marker.lstat().st_mtime == 1
    assert (directory / "admission.lock").read_bytes() == b""


@pytest.mark.parametrize("mode", ["writer", "maintenance"])
def test_missing_writer_registry_does_not_admit_work(tmp_path, mode):
    (tmp_path / "admission.lock").touch(mode=0o660)
    with pytest.raises(FileNotFoundError):
        getattr(restartguard, mode)(tmp_path)
    assert not (tmp_path / "writers").exists()


@pytest.mark.parametrize("mode", ["writer", "maintenance"])
def test_symlinked_writer_registry_is_not_followed(tmp_path, mode):
    (tmp_path / "admission.lock").touch(mode=0o660)
    target = tmp_path / "outside"
    target.mkdir()
    (tmp_path / "writers").symlink_to(target, target_is_directory=True)
    with pytest.raises((OSError, ValueError)):
        getattr(restartguard, mode)(tmp_path)
    assert not list(target.iterdir())
    assert (tmp_path / "admission.lock").read_bytes() == b""


def test_orphan_can_keep_writing_but_dead_parent_registration_denies_restart(directory):
    trigger = directory / "continue-orphan"
    output = directory / "orphan-output"
    writer = subprocess.Popen(
        [sys.executable, "-I", "-c", ORPHAN, str(SOURCE), str(directory),
         str(trigger), str(output)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, start_new_session=True,
    )
    try:
        orphan_pid = int(line(writer))
        writer.kill()
        writer.communicate(timeout=5)
        trigger.touch()
        deadline = time.monotonic() + 2
        while not output.exists():
            assert time.monotonic() < deadline, "orphan stopped before its parent died"
            time.sleep(0.01)
        assert output.read_text() == "orphan still writes"
        assert orphan_pid != writer.pid
        assert len(list((directory / "writers").iterdir())) == 1
        assert attempt(directory, "maintenance").returncode == 75
    finally:
        stop_process_group(writer)


@pytest.fixture
def pool_script(tmp_path):
    script = tmp_path / "guarded_pool.py"
    script.write_text(POOL)
    return script


def test_forkserver_worker_registers_until_clean_pool_exit(
        directory, pool_script, monkeypatch):
    monkeypatch.setenv("FERENDA_CONTROL_DIR", str(directory))
    job_output = directory / "job-output"
    with child(pool_script, SOURCE, job_output) as pool:
        worker_pid = int(line(pool))
        assert worker_pid != pool.pid
        assert job_output.read_text() == "job ran"
        assert len(list((directory / "writers").iterdir())) == 1
        assert attempt(directory, "maintenance").returncode == 75
        output, error = pool.communicate(input="release\n", timeout=5)
        assert pool.returncode == 0, (output, error)
    assert not list((directory / "writers").iterdir())
    assert attempt(directory, "maintenance").returncode == 0


def test_killed_forkserver_worker_leaves_registration_for_operator(
        directory, pool_script, monkeypatch):
    monkeypatch.setenv("FERENDA_CONTROL_DIR", str(directory))
    job_output = directory / "job-output"
    with child(pool_script, SOURCE, job_output) as pool:
        assert int(line(pool)) != pool.pid
        output, error = pool.communicate(input="kill\n", timeout=5)
        assert pool.returncode == 0, (output, error)
    assert len(list((directory / "writers").iterdir())) == 1
    assert attempt(directory, "maintenance").returncode == 75


def test_forkserver_initializer_denies_job_during_maintenance(
        directory, pool_script, monkeypatch):
    monkeypatch.setenv("FERENDA_CONTROL_DIR", str(directory))
    job_output = directory / "job-must-not-run"
    with restartguard.maintenance(directory) as maintenance:
        result = subprocess.run(
            [sys.executable, "-I", str(pool_script), str(SOURCE), str(job_output)],
            input="", capture_output=True, text=True, timeout=5,
        )
        assert result.returncode == 75, result.stderr
        assert result.stdout == "denied\n"
        assert not job_output.exists()
        assert not list((directory / "writers").iterdir())
        restartguard.finish(maintenance)


def test_worker_guard_is_disabled_without_configuration(tmp_path, monkeypatch):
    monkeypatch.delenv("FERENDA_CONTROL_DIR", raising=False)
    restartguard.protect_worker()
    assert not list(tmp_path.iterdir())


def test_writing_without_configuration_creates_no_registration(tmp_path, monkeypatch):
    monkeypatch.delenv("FERENDA_CONTROL_DIR", raising=False)
    with restartguard.writing() as admission:
        assert admission is None
    assert not list(tmp_path.iterdir())


def test_run_without_configuration_preserves_subprocess_result_and_errors(monkeypatch):
    monkeypatch.delenv("FERENDA_CONTROL_DIR", raising=False)
    command = [sys.executable, "-I", "-c",
               "import sys; print('output'); print('diagnostic', file=sys.stderr); sys.exit(7)"]
    result = restartguard.run(command, capture_output=True, text=True, timeout=5)
    assert result.args == command
    assert (result.returncode, result.stdout, result.stderr) == (7, "output\n", "diagnostic\n")
    with pytest.raises(subprocess.CalledProcessError) as failure:
        restartguard.run(command, capture_output=True, text=True, check=True, timeout=5)
    assert (failure.value.returncode, failure.value.stdout, failure.value.stderr) == (
        7, "output\n", "diagnostic\n")


def test_writing_scope_releases_registration_after_normal_completion(directory, monkeypatch):
    monkeypatch.setenv("FERENDA_CONTROL_DIR", str(directory))
    with restartguard.writing() as admission:
        assert not admission.closed
        assert len(list((directory / "writers").iterdir())) == 1
        with pytest.raises(restartguard.Held):
            restartguard.maintenance(directory)
    assert admission.closed
    assert not list((directory / "writers").iterdir())


def test_completed_external_disk_writer_releases_only_its_registration(directory, monkeypatch):
    monkeypatch.setenv("FERENDA_CONTROL_DIR", str(directory))
    output = directory / "disk-output"
    script = """
import runpy
import sys
from pathlib import Path

guard = runpy.run_path(sys.argv[1])
directory = Path(sys.argv[2])
assert len(list((directory / 'writers').iterdir())) == 2
try:
    guard['maintenance'](directory)
except guard['Held']:
    Path(sys.argv[3]).write_text('complete')
else:
    sys.exit('restart overlapped the external disk writer')
"""
    with restartguard.writer(directory):
        result = restartguard.run(
            [sys.executable, "-I", "-c", script, str(SOURCE), str(directory), str(output)],
            capture_output=True, text=True, check=True, timeout=5,
        )
        assert result.returncode == 0
        assert output.read_text() == "complete"
        assert len(list((directory / "writers").iterdir())) == 1
    assert not list((directory / "writers").iterdir())
    assert attempt(directory, "maintenance").returncode == 0


@pytest.mark.parametrize("failure", ["nonzero-exit", "timeout"])
def test_only_a_killed_external_writer_keeps_its_marker(
        directory, monkeypatch, failure):
    monkeypatch.setenv("FERENDA_CONTROL_DIR", str(directory))
    output = directory / "partial-output"
    script = """
import sys
import time
from pathlib import Path

Path(sys.argv[1]).write_text('partial output')
if sys.argv[2] == 'timeout':
    time.sleep(10)
sys.exit(3)
"""
    expected_error = subprocess.TimeoutExpired if failure == "timeout" else subprocess.CalledProcessError
    with restartguard.writer(directory):
        with pytest.raises(expected_error):
            restartguard.run(
                [sys.executable, "-I", "-c", script, str(output), failure],
                capture_output=True, text=True, check=True,
                timeout=1 if failure == "timeout" else 5,
            )
        assert output.read_text() == "partial output"
        # A writer that exits by itself is finished; a killed one may have
        # descendants that still write.
        left = 1 if failure == "timeout" else 0
        assert len(list((directory / "writers").iterdir())) == 1 + left
    assert len(list((directory / "writers").iterdir())) == left
    assert attempt(directory, "maintenance").returncode == (75 if left else 0)


def test_external_writer_continues_after_run_parent_dies_and_blocks_restart(directory, monkeypatch):
    monkeypatch.setenv("FERENDA_CONTROL_DIR", str(directory))
    ready = directory / "external-ready"
    trigger = directory / "external-continue"
    output = directory / "external-output"
    supervisor = subprocess.Popen(
        [sys.executable, "-I", "-c", RUN_ORPHAN, str(SOURCE), EXTERNAL_WRITER,
         str(ready), str(trigger), str(output)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, start_new_session=True,
    )
    try:
        deadline = time.monotonic() + 2
        while not ready.exists():
            assert time.monotonic() < deadline, "external disk writer did not start"
            time.sleep(0.01)
        external_pid = int(ready.read_text())
        assert external_pid != supervisor.pid
        supervisor.kill()
        supervisor.communicate(timeout=5)
        trigger.touch()
        deadline = time.monotonic() + 2
        while not output.exists():
            assert time.monotonic() < deadline, "external writer died with its supervisor"
            time.sleep(0.01)
        assert output.read_text() == "external writer still runs"
        assert len(list((directory / "writers").iterdir())) == 1
        assert attempt(directory, "maintenance").returncode == 75
    finally:
        stop_process_group(supervisor)


def test_classic_pool_close_join_releases_worker_registration(directory, tmp_path, monkeypatch):
    monkeypatch.setenv("FERENDA_CONTROL_DIR", str(directory))
    script = tmp_path / "classic_pool.py"
    script.write_text(CLASSIC_POOL)
    output_file = directory / "classic-pool-output"
    with child(script, SOURCE, output_file) as pool:
        worker_pid = int(line(pool))
        assert worker_pid != pool.pid
        assert output_file.read_text() == "job ran"
        assert len(list((directory / "writers").iterdir())) == 1
        assert attempt(directory, "maintenance").returncode == 75
        output, error = pool.communicate(input="release\n", timeout=5)
        assert pool.returncode == 0, (output, error)
    assert not list((directory / "writers").iterdir())
    assert attempt(directory, "maintenance").returncode == 0
