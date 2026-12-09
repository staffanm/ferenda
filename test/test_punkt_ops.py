"""Exercise the SSH boundary for punkt without contacting Docker or production."""

import io
import json
import runpy
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from ferenda.lib import restartguard

ROOT = Path(__file__).resolve().parents[1] / "tools/operations/punkt"
GUARD_SOURCE = ROOT.parents[2] / "ferenda/lib/restartguard.py"


@pytest.fixture
def ops():
    return runpy.run_path(str(ROOT / "punkt-ops"))["main"].__globals__


@pytest.fixture
def shell():
    return runpy.run_path(str(ROOT / "punkt-shell"))["main"].__globals__


@pytest.mark.parametrize("command, arguments", [
    ("", ["exec"]), ("status ", ["exec", "status "]), ("status; id", ["exec", "status; id"]),
    ("restart db", ["exec", "restart db"]), ("lagen all all", ["exec", "lagen all all"]),
    ("grep -rn 'två ord' /wiki\nrm x", ["exec", "grep -rn 'två ord' /wiki\nrm x"]),
])
def test_shell_sends_other_commands_whole_to_the_container_shell(
        shell, monkeypatch, command, arguments):
    monkeypatch.setattr(shell["sys"], "argv", ["punkt-shell", "-c", "/usr/local/libexec/punkt-shell"])
    monkeypatch.setenv("SSH_ORIGINAL_COMMAND", command)
    execute = Mock()
    monkeypatch.setattr(shell["os"], "execve", execute)
    monkeypatch.setattr(shell["os"], "chdir", Mock())
    shell["main"]()
    assert execute.call_args.args[1] == [
        "sudo", "-n", "--", "/usr/local/libexec/punkt-ops", *arguments]


@pytest.mark.parametrize("command, arguments", [
    ("status", ["status"]), ("restart nginx", ["restart", "nginx"]),
    ("restart matomo", ["restart", "matomo"]),
    ("restart ferenda", ["restart", "ferenda"]),
])
def test_shell_uses_literal_arguments_and_clean_environment(shell, monkeypatch, command, arguments):
    monkeypatch.setattr(shell["sys"], "argv", ["punkt-shell", "-c", "/usr/local/libexec/punkt-shell"])
    monkeypatch.setenv("SSH_ORIGINAL_COMMAND", command)
    monkeypatch.setenv("DOCKER_HOST", "tcp://untrusted:2375")
    execute = Mock()
    monkeypatch.setattr(shell["os"], "execve", execute)
    monkeypatch.setattr(shell["os"], "chdir", Mock())
    shell["main"]()
    execute.assert_called_once_with(
        "/usr/bin/sudo", ["sudo", "-n", "--", "/usr/local/libexec/punkt-ops", *arguments],
        {"PATH": "/usr/bin:/bin", "HOME": "/var/empty/punkt", "LANG": "C.UTF-8"},
    )


def test_login_shell_rejects_direct_shell_execution(shell, monkeypatch):
    monkeypatch.setattr(shell["sys"], "argv", ["punkt-shell", "-c", "status"])
    monkeypatch.setenv("SSH_ORIGINAL_COMMAND", "status")
    assert shell["main"]() == 126


@pytest.mark.parametrize("arguments", [["status", "extra"], ["restart", "ferenda", "--force"],
                                      ["restart", "nginx;id"], ["restart"], [],
                                      ["restart", "db"], ["exec", "id", "extra"]])
def test_root_helper_rechecks_arguments(ops, monkeypatch, arguments):
    monkeypatch.setattr(ops["sys"], "argv", ["punkt-ops", *arguments])
    monkeypatch.setattr(ops["os"], "geteuid", lambda: 0)
    execute = Mock()
    monkeypatch.setitem(ops, "docker", execute)
    assert ops["main"]() == 126
    execute.assert_not_called()


def test_docker_uses_fixed_socket_config_and_no_stdin(ops, monkeypatch):
    run = Mock(return_value=subprocess.CompletedProcess([], 0, stdout="ok"))
    monkeypatch.setattr(ops["subprocess"], "run", run)
    assert ops["docker"]("container", "ls") == "ok"
    assert run.call_args.args[0] == [
        "/usr/bin/docker", "--config", "/etc/punkt/docker", "--host",
        "unix:///var/run/docker.sock", "container", "ls",
    ]
    assert run.call_args.kwargs["stdin"] == subprocess.DEVNULL
    assert "shell" not in run.call_args.kwargs
    assert "DOCKER_HOST" not in run.call_args.kwargs["env"]


def test_container_selection_checks_labels_and_rejects_duplicates(ops, monkeypatch):
    ident = "a" * 64
    item = {"id": ident, "project": "ferenda", "service": "nginx", "oneoff": "False"}
    monkeypatch.setitem(ops, "docker", Mock(side_effect=[ident, json.dumps(item)]))
    assert ops["containers"]() == {"nginx": item}
    item["project"] = "other"
    monkeypatch.setitem(ops, "docker", Mock(side_effect=[ident, json.dumps(item)]))
    with pytest.raises(ValueError, match="identity"):
        ops["containers"]()
    item["project"] = "ferenda"
    monkeypatch.setitem(ops, "docker", Mock(side_effect=[ident + "\n" + ident,
                                                      json.dumps(item), json.dumps(item)]))
    with pytest.raises(ValueError, match="More than one"):
        ops["containers"]()


def test_status_outputs_only_aggregate_fields(ops, monkeypatch):
    monkeypatch.setattr(ops["os"], "statvfs", lambda path: Mock(
        f_blocks=100, f_frsize=4096, f_bavail=40))
    output = ops["status"]({"nginx": {"state": "running", "health": None,
                                      "restarts": 0, "id": "secret", "env": "secret"}})
    assert output["services"]["nginx"] == {"state": "running", "health": None, "restarts": 0}
    assert output["services"]["mediawiki"] == {"state": "absent"}
    assert "secret" not in json.dumps(output)


def test_restart_pins_id_and_limits_repeated_attempts(ops, monkeypatch, tmp_path):
    execute = Mock(return_value="")
    monkeypatch.setitem(ops, "docker", execute)
    monkeypatch.setattr(ops["time"], "monotonic", lambda: 1000)
    items = {"nginx": {"id": "a" * 64, "state": "running"}}
    with (tmp_path / "lock").open("w+") as lock:
        assert ops["restart"](items, "nginx", lock)["result"] == "restart-command-completed"
        execute.assert_called_once_with("container", "restart", "--time", "30", "a" * 64)
        with pytest.raises(ValueError, match="cooldown"):
            ops["restart"](items, "nginx", lock)
    assert execute.call_count == 1


def test_failed_restart_also_consumes_cooldown(ops, monkeypatch, tmp_path):
    execute = Mock(side_effect=subprocess.TimeoutExpired("docker", 60))
    monkeypatch.setitem(ops, "docker", execute)
    monkeypatch.setattr(ops["time"], "monotonic", lambda: 1000)
    items = {"matomo": {"id": "b" * 64, "state": "running"}}
    with (tmp_path / "lock").open("w+") as lock:
        with pytest.raises(subprocess.TimeoutExpired):
            ops["restart"](items, "matomo", lock)
        with pytest.raises(ValueError, match="cooldown"):
            ops["restart"](items, "matomo", lock)
    assert execute.call_count == 1


def test_absent_or_stopped_container_never_starts(ops, monkeypatch):
    execute = Mock()
    monkeypatch.setitem(ops, "docker", execute)
    with pytest.raises(KeyError):
        ops["restart"]({}, "nginx", io.StringIO())
    with pytest.raises(ValueError, match="running"):
        ops["restart"]({"nginx": {"state": "exited"}}, "nginx", io.StringIO())
    execute.assert_not_called()


@pytest.fixture
def ferenda_item():
    return {"id": "a" * 64, "image": "sha256:" + "b" * 64,
            "state": "running", "health": "healthy", "restarts": 0,
            "project": "ferenda", "service": "ferenda", "oneoff": "False",
            "started": "2026-12-06T12:00:00Z"}


@pytest.fixture
def private_guard(ops, monkeypatch, tmp_path):
    directory = tmp_path / "control"
    directory.mkdir()
    (directory / "writers").mkdir()
    (directory / "admission.lock").touch(mode=0o660)
    monkeypatch.setitem(ops, "CONTROL", str(directory))
    monkeypatch.setitem(ops, "validate_guard", Mock())
    original_popen = subprocess.Popen
    workers = []

    def launch(arguments, **keywords):
        assert arguments == ["/usr/bin/python3", "-I", ops["GUARD"],
                             "maintenance", str(directory)]
        assert keywords.pop("user") == 1001
        assert keywords.pop("group") == 3362
        assert keywords.pop("extra_groups") == ()
        assert keywords["stdin"] == subprocess.PIPE
        assert keywords["stdout"] == subprocess.PIPE
        assert keywords["stderr"] == subprocess.DEVNULL
        assert keywords["env"] == ops["ENV"]
        worker = original_popen(
            [sys.executable, "-I", str(GUARD_SOURCE), "maintenance", str(directory)],
            **keywords,
        )
        workers.append(worker)
        return worker

    monkeypatch.setattr(ops["subprocess"], "Popen", launch)
    yield directory, workers
    for worker in workers:
        if worker.poll() is None:
            worker.kill()
            worker.wait(timeout=5)


def test_ferenda_restart_holds_private_guard_through_health_check(
        ops, monkeypatch, tmp_path, ferenda_item, private_guard):
    directory, workers = private_guard
    calls = []

    def execute(*arguments):
        calls.append(arguments)
        with pytest.raises(restartguard.Held):
            restartguard.writer(directory)
        assert (directory / "admission.lock").read_bytes() == b"restart pending\n"
        if arguments[:2] == ("container", "inspect"):
            return json.dumps({**ferenda_item, "started": "2026-12-06T12:01:00Z"})
        return ""

    monkeypatch.setitem(ops, "docker", execute)
    with (tmp_path / "operation.lock").open("w+") as lock:
        result = ops["guarded_restart"](ferenda_item, lock)
    assert result == {"service": "ferenda", "result": "restarted-and-healthy"}
    assert calls == [
        ("container", "exec", "--user", "1001:3362", ferenda_item["id"],
         "/app/.venv/bin/python", "-m", "ferenda.lib.writerlock"),
        ("container", "restart", "--time", "30", ferenda_item["id"]),
        ("container", "inspect", "--format", ops["STATE_FORMAT"], ferenda_item["id"]),
    ]
    assert workers[0].returncode == 0
    assert (directory / "admission.lock").read_bytes() == b""
    with restartguard.writer(directory):
        pass


def test_legacy_writer_denies_restart_before_mutation_and_releases_guard(
        ops, monkeypatch, tmp_path, ferenda_item, private_guard):
    directory, workers = private_guard
    execute = Mock(side_effect=subprocess.CalledProcessError(3, ["docker", "exec"]))
    monkeypatch.setitem(ops, "docker", execute)
    with (tmp_path / "operation.lock").open("w+") as lock:
        with pytest.raises(subprocess.CalledProcessError) as failure:
            ops["guarded_restart"](ferenda_item, lock)
        assert failure.value.returncode == 3
        lock.seek(0)
        assert lock.read() == ""
    assert execute.call_count == 1
    assert execute.call_args.args[:2] == ("container", "exec")
    assert workers[0].returncode == 0
    assert (directory / "admission.lock").read_bytes() == b""


def test_restart_timeout_leaves_private_guard_marker_and_consumes_attempt(
        ops, monkeypatch, tmp_path, ferenda_item, private_guard):
    directory, workers = private_guard
    execute = Mock(side_effect=["", subprocess.TimeoutExpired("docker", 60)])
    monkeypatch.setitem(ops, "docker", execute)
    with (tmp_path / "operation.lock").open("w+") as lock:
        with pytest.raises(subprocess.TimeoutExpired):
            ops["guarded_restart"](ferenda_item, lock)
        lock.seek(0)
        assert "ferenda" in json.load(lock)
    assert execute.call_count == 2
    assert workers[0].returncode != 0
    assert (directory / "admission.lock").read_bytes() == b"restart pending\n"
    with pytest.raises(restartguard.Held):
        restartguard.writer(directory)


@pytest.mark.parametrize("updates", [
    {"health": "starting", "started": "2026-12-06T12:01:00Z"},
    {"state": "exited", "started": "2026-12-06T12:01:00Z"},
    {},  # Healthy with the old start time is not proof of a restart.
])
def test_unknown_restart_completion_keeps_writers_blocked(
        ops, monkeypatch, tmp_path, ferenda_item, private_guard, updates):
    directory, workers = private_guard
    execute = Mock(side_effect=["", "", json.dumps({**ferenda_item, **updates})])
    monkeypatch.setitem(ops, "docker", execute)
    clock = iter((1000, 1000, 1091))  # Attempt, health deadline, expired check.
    monkeypatch.setitem(ops, "time", SimpleNamespace(
        monotonic=lambda: next(clock),
        sleep=Mock(side_effect=AssertionError("unexpected health-check wait")),
    ))
    with (tmp_path / "operation.lock").open("w+") as lock:
        with pytest.raises(ValueError, match="completion is unknown"):
            ops["guarded_restart"](ferenda_item, lock)
    assert workers[0].returncode != 0
    assert (directory / "admission.lock").read_bytes() == b"restart pending\n"
    with pytest.raises(restartguard.Held):
        restartguard.writer(directory)


@pytest.mark.parametrize("field, changed", [
    ("id", "c" * 64), ("image", "sha256:" + "c" * 64),
    ("project", "other"), ("service", "other"), ("oneoff", "True"),
])
def test_changed_container_identity_keeps_guard_marker(
        ops, monkeypatch, tmp_path, ferenda_item, private_guard, field, changed):
    directory, _ = private_guard
    current = {**ferenda_item, "started": "2026-12-06T12:01:00Z", field: changed}
    monkeypatch.setitem(ops, "docker", Mock(side_effect=["", "", json.dumps(current)]))
    with (tmp_path / "operation.lock").open("w+") as lock:
        with pytest.raises(ValueError, match="identity changed"):
            ops["guarded_restart"](ferenda_item, lock)
    assert (directory / "admission.lock").read_bytes() == b"restart pending\n"


def test_active_writer_prevents_any_docker_operation(
        ops, monkeypatch, tmp_path, ferenda_item, private_guard):
    directory, workers = private_guard
    execute = Mock()
    monkeypatch.setitem(ops, "docker", execute)
    with restartguard.writer(directory):
        with (tmp_path / "operation.lock").open("w+") as lock:
            with pytest.raises(ValueError, match="coordinator refused"):
                ops["guarded_restart"](ferenda_item, lock)
            lock.seek(0)
            assert lock.read() == ""
    execute.assert_not_called()
    assert workers[0].returncode != 0
    assert (directory / "admission.lock").read_bytes() == b""


@pytest.fixture
def guard_installation(ops, monkeypatch):
    details = {
        "env": ["FERENDA_CONTROL_DIR=/run/ferenda-control", "SECRET=must-not-be-output"],
        "mounts": [{"Destination": "/run/ferenda-control", "Type": "bind",
                    "Source": ops["CONTROL"], "RW": True}],
    }

    def metadata(path):
        if path == ops["CONTROL"] + "/writers":
            return SimpleNamespace(st_uid=1001, st_gid=3362,
                                   st_mode=stat.S_IFDIR | 0o770)
        if path == ops["CONTROL"] + "/admission.lock":
            return SimpleNamespace(st_uid=0, st_gid=3362, st_nlink=1,
                                   st_mode=stat.S_IFREG | 0o660)
        mode = stat.S_IFREG if path == ops["GUARD"] else stat.S_IFDIR
        return SimpleNamespace(st_uid=0, st_gid=0, st_nlink=1, st_mode=mode | 0o755)

    def execute(*arguments):
        if arguments[:2] == ("image", "inspect"):
            return "1\n"
        assert arguments[:2] == ("container", "inspect")
        return json.dumps(details)

    monkeypatch.setattr(ops["os"], "lstat", metadata)
    findmnt = Mock(return_value=subprocess.CompletedProcess([], 0, stdout="ext4\n"))
    monkeypatch.setattr(ops["subprocess"], "run", findmnt)
    worker = Mock(side_effect=AssertionError("validation must finish before launching a worker"))
    monkeypatch.setattr(ops["subprocess"], "Popen", worker)
    monkeypatch.setitem(ops, "docker", Mock(side_effect=execute))
    return details, findmnt, worker


def test_guard_validation_inspects_immutable_image_and_fixed_local_mount(
        ops, ferenda_item, guard_installation):
    _, findmnt, worker = guard_installation
    ops["validate_guard"](ferenda_item)
    assert ops["docker"].call_args_list[0].args[-1] == ferenda_item["image"]
    assert ops["docker"].call_args_list[1].args[-1] == ferenda_item["id"]
    assert findmnt.call_args.args[0] == [
        "/usr/bin/findmnt", "-rn", "-o", "FSTYPE", "-T", ops["CONTROL"],
    ]
    worker.assert_not_called()


def test_old_image_is_rejected_before_launching_worker(
        ops, monkeypatch, ferenda_item, guard_installation):
    _, _, worker = guard_installation
    inspect_image = Mock(return_value="<no value>\n")
    monkeypatch.setitem(ops, "docker", inspect_image)
    with pytest.raises(ValueError, match="does not support"):
        ops["guarded_restart"](ferenda_item, io.StringIO())
    assert inspect_image.call_count == 1
    worker.assert_not_called()


@pytest.mark.parametrize("problem", ["missing-env", "wrong-env", "duplicate-env", "missing-mount",
                                     "wrong-source", "read-only", "volume", "code-overlay",
                                     "lock-overlay", "registry-overlay"])
def test_bad_container_guard_configuration_is_rejected_before_worker(
        ops, ferenda_item, guard_installation, problem):
    details, _, worker = guard_installation
    if problem == "missing-env":
        details["env"] = []
    elif problem == "wrong-env":
        details["env"] = ["FERENDA_CONTROL_DIR=/elsewhere"]
    elif problem == "duplicate-env":
        details["env"].append("FERENDA_CONTROL_DIR=/run/ferenda-control")
    elif problem == "missing-mount":
        details["mounts"] = []
    elif problem == "wrong-source":
        details["mounts"][0]["Source"] = "/elsewhere"
    elif problem == "read-only":
        details["mounts"][0]["RW"] = False
    elif problem == "volume":
        details["mounts"][0]["Type"] = "volume"
    else:
        target = {"code-overlay": "/app/ferenda/lib",
                  "lock-overlay": "/run/ferenda-control/admission.lock",
                  "registry-overlay": "/run/ferenda-control/writers"}[problem]
        details["mounts"].append({"Destination": target, "Type": "bind", "Source": "/elsewhere", "RW": True})
    with pytest.raises(ValueError):
        ops["guarded_restart"](ferenda_item, io.StringIO())
    worker.assert_not_called()


def test_network_filesystem_is_rejected_before_worker(
        ops, ferenda_item, guard_installation):
    _, findmnt, worker = guard_installation
    findmnt.return_value.stdout = "nfs4\n"
    with pytest.raises(ValueError, match="local filesystem"):
        ops["guarded_restart"](ferenda_item, io.StringIO())
    worker.assert_not_called()



@pytest.mark.parametrize("args, argv", [
    ([], ["/bin/bash"]), (["lagen all all"], ["/bin/bash", "-c", "lagen all all"]),
])
def test_exec_runs_bash_with_the_whole_command(ops, args, argv):
    assert ops["shell_argv"](args) == argv

def test_exec_runs_in_ferenda_as_app_user_without_lock(ops, monkeypatch):
    item = {"id": "a" * 64, "state": "running"}
    monkeypatch.setitem(ops, "containers", Mock(return_value={"ferenda": item}))
    monkeypatch.setattr(ops["os"], "geteuid", lambda: 0)
    monkeypatch.setattr(ops["os"], "chdir", Mock())
    monkeypatch.setattr(ops["os"], "open", Mock(side_effect=AssertionError("no lock")))
    monkeypatch.setattr(ops["syslog"], "syslog", Mock())
    run = Mock(return_value=subprocess.CompletedProcess([], 3))
    monkeypatch.setattr(ops["subprocess"], "run", run)
    monkeypatch.setattr(ops["sys"], "argv", ["punkt-ops", "exec", "lagen all all"])
    assert ops["main"]() == 3
    assert run.call_args.args[0] == [
        "/usr/bin/docker", "--config", "/etc/punkt/docker", "--host",
        "unix:///var/run/docker.sock", "container", "exec", "--interactive",
        "--user", "1001:3362", "--workdir", "/app", "a" * 64,
        "/bin/bash", "-c", "lagen all all"]
    assert "stdin" not in run.call_args.kwargs
    assert "capture_output" not in run.call_args.kwargs


def test_exec_needs_a_running_ferenda(ops, monkeypatch):
    monkeypatch.setitem(ops, "containers", Mock(return_value={
        "ferenda": {"id": "a" * 64, "state": "exited"}}))
    with pytest.raises(ValueError, match="does not run"):
        ops["run_in_ferenda"](["/bin/bash"])
