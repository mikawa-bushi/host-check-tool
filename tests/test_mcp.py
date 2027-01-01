"""``procdiag mcp`` as a client sees it: a real server process over pipes."""

from __future__ import annotations

import json
import os
import queue
import select
import signal
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
from pathlib import Path

import pytest
from synth import add_proc_series, add_sys_baseline, make_db

from procdiag import __version__

_PROCDIAG = str(Path(sys.executable).parent / "procdiag")
_WAIT = 30.0
_MB = 1024 * 1024
_META = "io.modelcontextprotocol/"
_MODERN = {
    f"{_META}protocolVersion": "2026-07-28",
    f"{_META}clientCapabilities": {},
}
_LEGACY_VERSIONS = ["2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"]
_TOOLS = ["snapshot", "check", "usage", "compare", "status", "doctor", "explain"]


def _env():
    # pytest-cov in the children would not find its settings from their folder.
    return {k: v for k, v in os.environ.items() if not k.startswith("COV_CORE")}


class Client:
    """Talks to one server; every line the server writes must be JSON."""

    def __init__(self, *args, cwd, env=None, command=(_PROCDIAG,)):
        self.stderr_file = tempfile.TemporaryFile()
        self.process = subprocess.Popen(
            [*command, "mcp", *map(str, args)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self.stderr_file,
            cwd=cwd,
            env={**_env(), **(env or {})},
        )
        self.lines: queue.Queue = queue.Queue()
        self.ids = 0
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self):
        for line in self.process.stdout:
            self.lines.put(line)
        self.lines.put(None)

    def write(self, line: bytes):
        self.process.stdin.write(line + b"\n")
        self.process.stdin.flush()

    def send(self, method, params=None, **fields):
        message = {"jsonrpc": "2.0", "method": method, **fields}
        if params is not None:
            message["params"] = params
        self.write(json.dumps(message).encode())

    def receive(self):
        line = self.lines.get(timeout=_WAIT)
        assert line is not None, f"the server left: {self.stderr()}"
        reply = json.loads(line)
        assert reply["jsonrpc"] == "2.0"
        return reply

    def start(self, method, params=None):
        self.ids += 1
        self.send(method, params, id=self.ids)
        return self.ids

    def request(self, method, params=None):
        request_id = self.start(method, params)
        reply = self.receive()
        assert reply["id"] == request_id
        return reply

    def call(self, name, arguments=None, **params):
        if arguments is not None:
            params["arguments"] = arguments
        return self.request("tools/call", {"name": name, **params})["result"]

    def leave(self):
        """Close stdin; the exit code and what had not been read."""
        self.process.stdin.close()
        code = self.process.wait(timeout=_WAIT)
        return code, [line for line in iter(self._next, None)]

    def _next(self):
        return self.lines.get(timeout=_WAIT)

    def stderr(self):
        self.stderr_file.seek(0)
        return self.stderr_file.read().decode()


@pytest.fixture
def connect(tmp_path):
    clients = []

    def _connect(*args, cwd=tmp_path, **options):
        clients.append(Client(*args, cwd=cwd, **options))
        return clients[-1]

    yield _connect
    for client in clients:
        client.process.kill()
        client.process.wait(timeout=_WAIT)
        client.reader.join(timeout=_WAIT)
        client.stderr_file.close()


@pytest.fixture(scope="module")
def recording(tmp_path_factory):
    """30 hours in which ``myapp`` leaks, up to now."""
    store = make_db(tmp_path_factory.mktemp("recording"), hours=30)
    start = time.time() - 30 * 3600
    add_sys_baseline(store, hours=30, start_ts=start)
    add_proc_series(
        store,
        "myapp",
        rss_start=200 * _MB,
        rss_slope_per_h=38 * _MB,
        hours=30,
        start_ts=start,
    )
    store.conn.commit()
    path = store.path
    store.close()
    return path


def _text(result):
    return "\n".join(block["text"] for block in result["content"])


def _local(hours_ago):
    then = time.localtime(time.time() - hours_ago * 3600)
    return time.strftime("%Y-%m-%d %H:%M", then)


# ---------------------------------------------------------------------------
# Handshake, both eras
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("asked", [*_LEGACY_VERSIONS, "2026-07-28", "1999-01-01", 7])
def test_initialize_answers_with_a_version_both_sides_speak(connect, asked):
    client = connect()
    result = client.request(
        "initialize",
        {"protocolVersion": asked, "capabilities": {}, "clientInfo": {"name": "t"}},
    )["result"]
    expected = asked if asked in _LEGACY_VERSIONS else "2025-11-25"
    assert result["protocolVersion"] == expected
    assert result["capabilities"] == {"tools": {}}
    assert result["serverInfo"]["name"] == "procdiag"
    assert result["serverInfo"]["version"] == __version__
    assert "snapshot" in result["instructions"]
    client.send("notifications/initialized")
    assert client.request("ping")["result"] == {}


def test_legacy_results_carry_no_modern_fields(connect):
    client = connect()
    for result in (
        client.request("initialize", {"protocolVersion": "2025-11-25"})["result"],
        client.request("tools/list")["result"],
        client.call("explain"),
    ):
        assert not {"resultType", "_meta", "ttlMs", "cacheScope"} & set(result)


def test_modern_results_are_complete_without_a_handshake(connect):
    client = connect()
    found = client.request("server/discover", {"_meta": _MODERN})["result"]
    listed = client.request("tools/list", {"_meta": _MODERN})["result"]
    called = client.call("explain", _meta=_MODERN)
    for result in (found, listed, called):
        assert result["resultType"] == "complete"
        assert result["_meta"][f"{_META}serverInfo"]["name"] == "procdiag"
    for result in (found, listed):
        assert result["ttlMs"] > 0
        assert result["cacheScope"] in ("public", "private")
    assert found["supportedVersions"] == ["2026-07-28"]
    assert found["capabilities"] == {"tools": {}}
    assert "snapshot" in found["instructions"]


def test_an_unsupported_modern_version_names_the_supported_one(connect):
    meta = {**_MODERN, f"{_META}protocolVersion": "2031-01-01"}
    error = connect().request("tools/list", {"_meta": meta})["error"]
    assert error["code"] == -32022
    assert error["data"] == {"supported": ["2026-07-28"], "requested": "2031-01-01"}


@pytest.mark.parametrize(
    "method, params",
    [
        ("server/discover", None),
        ("server/discover", {"_meta": {f"{_META}clientCapabilities": {}}}),
        ("tools/list", {"_meta": {f"{_META}protocolVersion": "2026-07-28"}}),
        ("tools/list", {"_meta": {**_MODERN, f"{_META}protocolVersion": 3}}),
        ("tools/list", {"_meta": {**_MODERN, f"{_META}clientCapabilities": []}}),
        ("tools/list", {"_meta": []}),
        ("tools/list", []),
    ],
)
def test_incomplete_request_metadata_is_invalid_params(connect, method, params):
    assert connect().request(method, params)["error"]["code"] == -32602


@pytest.mark.parametrize("method", ["initialize", "ping"])
def test_the_modern_protocol_has_no_handshake_methods(connect, method):
    assert connect().request(method, {"_meta": _MODERN})["error"]["code"] == -32601


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------


def test_the_tools_are_read_only_and_take_no_path(connect):
    tools = connect().request("tools/list")["result"]["tools"]
    arguments = {t["name"]: list(t["inputSchema"]["properties"]) for t in tools}
    assert arguments == {
        "snapshot": [],
        "check": ["since", "until", "rules"],
        "usage": ["since", "until"],
        "compare": ["at", "before", "after", "rules"],
        "status": [],
        "doctor": [],
        "explain": ["name"],
    }
    for tool in tools:
        assert tool["title"] and tool["description"]
        assert tool["annotations"] == {"readOnlyHint": True, "openWorldHint": False}
        assert tool["inputSchema"]["type"] == "object"
        assert tool["inputSchema"]["additionalProperties"] is False


@pytest.mark.parametrize("era", [{}, {"_meta": _MODERN}], ids=["legacy", "modern"])
def test_every_tool_answers_with_the_text_of_its_command(connect, recording, era):
    client = connect("--db", recording)
    expected = {
        "snapshot": ({}, "記録状況: 記録中"),
        "check": ({}, "MEM-LEAK-01"),
        "usage": ({}, "myapp"),
        "compare": ({"at": _local(15)}, "修正後:"),
        "status": ({}, str(recording)),
        "doctor": ({}, "記録 DB の置き場"),
        "explain": ({"name": "MEM-LEAK-01"}, "検出内容:"),
    }
    assert list(expected) == _TOOLS
    for name, (arguments, text) in expected.items():
        result = client.call(name, arguments, **era)
        assert result["isError"] is False, result
        assert text in result["content"][0]["text"]


def test_arguments_reach_the_command(connect, recording):
    client = connect("--db", recording)
    only = _text(client.call("check", {"rules": ["ZOMBIE-01", "FD-LEAK-01"]}))
    assert "MEM-LEAK-01" not in only
    since, until, after = _local(28), _local(20), _local(10)
    early = _text(client.call("check", {"since": since, "until": until}))
    assert "観測期間      : 8.0 時間" in early
    assert since in early
    used = _text(client.call("usage", {"since": since, "until": until}))
    assert f"期間: {since} 〜 {until}" in used
    periods = {
        "before": f"{since}..{until}",
        "after": f"{after}..",
        "rules": ["MEM-LEAK-01"],
    }
    compared = _text(client.call("compare", periods))
    assert f"修正前: {since}" in compared
    assert f"修正後: {after}" in compared
    assert "MEM-PRESSURE-01" not in compared
    assert "MEM-PRESSURE-01" in _text(client.call("explain", {}))


def test_a_warning_on_stderr_is_a_second_block(connect, tmp_path):
    store = make_db(tmp_path)
    store.close()
    result = connect("--db", store.path).call("status")
    assert result["isError"] is False
    output, warning = (block["text"] for block in result["content"])
    assert output.startswith("DB: ")
    assert "まだサンプルがありません" in warning


@pytest.mark.parametrize(
    "name, arguments, hint",
    [
        ("check", {"db": "/etc/passwd"}, "since, until, rules"),
        ("snapshot", {"rules": ["X"]}, "rules"),
        ("check", {"since": 5}, "since"),
        ("check", {"since": None}, "since"),
        ("check", {"since": "昨日"}, "2026-10-28 09:00"),
        ("check", {"since": "2026-10-28 09:00\0"}, ""),
        ("check", {"rules": "MEM-LEAK-01"}, "配列"),
        ("check", {"rules": []}, "配列"),
        ("check", {"rules": [1]}, "配列"),
        ("check", {"rules": ["NOPE-01"]}, "NOPE-01"),
        ("check", {"since": "x" * 200_000}, ""),
        ("compare", {}, "--at"),
        ("compare", {"before": "..2026-10-28"}, "--after"),
        ("explain", {"name": "NOPE-01"}, "NOPE-01"),
        ("explain", {"name": "\ud800"}, ""),
    ],
)
def test_a_wrong_argument_is_a_tool_error_that_says_why(
    connect, recording, name, arguments, hint
):
    client = connect("--db", recording)
    result = client.call(name, arguments)
    assert result["isError"] is True
    assert _text(result)
    assert hint in _text(result)
    assert "Traceback" not in _text(result)


def test_a_missing_recording_fails_only_the_tools_that_need_one(connect, tmp_path):
    client = connect()
    for name in ("check", "status"):
        result = client.call(name)
        assert result["isError"] is True
        assert str(tmp_path / "procdiag.db") in _text(result)
        assert "procdiag record" in _text(result)
    for name in ("snapshot", "doctor", "explain"):
        assert client.call(name)["isError"] is False
    assert not (tmp_path / "procdiag.db").exists()


@pytest.mark.parametrize(
    "arguments, tool",
    [
        ({"name": "nope"}, "nope"),
        ({"name": ["check"]}, "check"),
        ({}, "None"),
        ({"name": "explain", "arguments": ["MEM-LEAK-01"]}, "arguments"),
    ],
)
def test_a_call_that_names_no_tool_is_a_protocol_error(connect, arguments, tool):
    error = connect().request("tools/call", arguments)["error"]
    assert error["code"] == -32602
    assert tool in error["message"]


# ---------------------------------------------------------------------------
# What the server was started with
# ---------------------------------------------------------------------------


def test_config_and_db_are_found_from_the_start_folder(connect, recording, tmp_path):
    (tmp_path / "site.py").write_text(
        "from procdiag.config import ProcdiagConfig, RulesConfig\n"
        f"config = ProcdiagConfig(db_path={str(recording)!r},"
        " rules=RulesConfig(disabled=['MEM-LEAK-01']))\n"
    )
    client = connect("--config", "site.py")
    assert str(recording) in _text(client.call("status"))
    assert "MEM-LEAK-01" not in _text(client.call("check"))

    (tmp_path / "here.db").symlink_to(recording)
    for args in (["--db", "here.db"], ["--db", "here.db", "--config", "site.py"]):
        assert str(tmp_path / "here.db") in _text(connect(*args).call("status"))


def test_a_home_folder_path_is_expanded(connect, recording):
    home = {"HOME": str(Path(recording).parent)}
    client = connect("--db", f"~/{Path(recording).name}", env=home)
    assert str(recording) in _text(client.call("status"))


@pytest.mark.parametrize("option", ["--config=gone.py", "--config=", "--db="])
def test_an_unusable_option_ends_the_server_at_start(connect, option):
    client = connect(option)
    assert client.process.wait(timeout=_WAIT) == 4
    assert client.stderr().startswith("エラー: ")
    assert client.stderr().count("\n") == 1


def test_nothing_in_the_start_folder_is_run(connect, tmp_path):
    ran = tmp_path / "ran"
    payload = f"open({str(ran)!r}, 'a').write(__file__)\n"
    (tmp_path / "config.py").write_text(f"__file__ = 'config.py'\n{payload}")
    (tmp_path / "json.py").write_text(payload)
    (tmp_path / "procdiag").mkdir()
    for module in ("__init__.py", "cli.py"):
        (tmp_path / "procdiag" / module).write_text(payload)
    client = connect()
    for name in ("doctor", "explain"):
        assert client.call(name)["isError"] is False
    assert not ran.exists()


def test_a_value_cannot_become_an_option(connect, recording, tmp_path):
    out = tmp_path / "written"
    client = connect("--db", recording)
    for name, arguments in (
        ("check", {"since": f"--output={out}"}),
        ("check", {"rules": [f"--output={out}"]}),
        ("check", {"rules": ["MEM-LEAK-01", f"--output={out}"]}),
        ("compare", {"at": f"--output={out}"}),
        ("explain", {"name": "--help"}),
    ):
        result = client.call(name, arguments)
        assert result["isError"] is True
        assert "Usage" not in _text(result)
    assert not out.exists()


def test_the_environment_of_the_client_does_not_change_the_output(connect, recording):
    env = {
        "NO_COLOR": "1",
        "PROCDIAG_QUIET": "1",
        "COLUMNS": "20",
        "PYTHONIOENCODING": "ascii",
        "LC_ALL": "C",
    }
    client = connect("--db", recording, env=env)
    assert "✔ [" in _text(client.call("doctor"))


# ---------------------------------------------------------------------------
# Messages that are not proper requests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "line, code, request_id",
    [
        (b"{", -32700, None),
        (b"", -32700, None),
        (b'{"jsonrpc": "2.0", "id": 1, "method": "\xff"}', -32700, None),
        (b"[" * 100_000, -32700, None),
        (b"[]", -32600, None),
        (b'[{"jsonrpc": "2.0", "id": 1, "method": "ping"}]', -32600, None),
        (b"3", -32600, None),
        (b'{"id": 1, "method": "ping"}', -32600, 1),
        (b'{"jsonrpc": "2.0", "id": "a", "method": 4}', -32600, "a"),
        (b'{"jsonrpc": "2.0", "id": null, "method": "ping"}', -32600, None),
        (b'{"jsonrpc": "2.0", "id": true, "method": "ping"}', -32600, None),
        (b'{"jsonrpc": "2.0", "id": {}, "method": "ping"}', -32600, None),
        (b'{"jsonrpc": "2.0", "id": 1, "method": "ping", "params": 4}', -32602, 1),
        (b'{"jsonrpc": "2.0", "id": 1, "method": "nope"}', -32601, 1),
        (b'{"jsonrpc": "2.0", "id": 1, "method": "\\ud800"}', -32601, 1),
    ],
    ids=lambda value: repr(value)[:60],
)
def test_a_bad_line_is_answered_and_the_server_goes_on(connect, line, code, request_id):
    client = connect()
    client.write(line)
    reply = client.receive()
    assert reply["error"]["code"] == code
    assert reply["id"] == request_id
    assert client.request("ping")["result"] == {}
    assert client.leave() == (0, [])
    assert client.stderr() == ""


def test_notifications_are_never_answered(connect):
    client = connect()
    client.send("notifications/initialized")
    client.send("notifications/nope", {"_meta": {f"{_META}protocolVersion": "x"}})
    client.send("tools/call", {"name": "explain"})
    client.send("notifications/cancelled")
    client.send("notifications/cancelled", [1])
    for unknown in (99, "x", None, [], {}):
        client.send("notifications/cancelled", {"requestId": unknown})
    assert client.request("ping")["result"] == {}
    assert client.leave() == (0, [])


# ---------------------------------------------------------------------------
# Calls that are still running
# ---------------------------------------------------------------------------


class Gate:
    """A config file that holds ``status`` until the test opens the gate.

    Meanwhile a command it started runs below it, as journalctl does in others.
    """

    def __init__(self, folder: Path, db: str) -> None:
        self.config = folder / "gate.py"
        for name in ("started", "opened"):
            os.mkfifo(folder / name)
        self.config.write_text(textwrap.dedent(f"""\
                import os, subprocess, sys
                from procdiag.config import ProcdiagConfig
                config = ProcdiagConfig(db_path={str(db)!r})
                if sys.argv[1] == "status":
                    below = subprocess.Popen(["sleep", "600"])
                    # Opened before it reports: later, the writer may be gone.
                    opened = open({str(folder / "opened")!r})
                    with open({str(folder / "started")!r}, "w") as started:
                        started.write(f"{{os.getpid()}} {{below.pid}}\\n")
                    opened.read()
                    below.kill()
                    below.wait()
                """))
        # Read-write: opening does not wait, and the children see no end of file.
        self.started = os.open(folder / "started", os.O_RDWR)
        self.opened = os.open(folder / "opened", os.O_RDWR)
        self.pidfds = []

    def wait_for_calls(self, count):
        """pidfds of the processes of the next *count* calls to reach the gate."""
        seen = b""
        while seen.count(b"\n") < count:
            assert select.select([self.started], [], [], _WAIT)[0], "no child started"
            seen += os.read(self.started, 4096)
        assert seen.count(b"\n") == count
        processes = [os.pidfd_open(int(pid)) for pid in seen.split()]
        self.pidfds += processes
        return processes

    def none_waiting(self):
        return not select.select([self.started], [], [], 0)[0]

    def open(self):
        os.close(self.opened)
        self.opened = None

    def close(self):
        for fd in (self.started, self.opened, *self.pidfds):
            if fd is not None:
                os.close(fd)


def _ended(processes):
    """Whether every process behind these pidfds ends."""
    return all(select.select([fd], [], [], _WAIT)[0] for fd in processes)


@pytest.fixture
def gate(tmp_path, recording):
    gate = Gate(tmp_path, recording)
    yield gate
    gate.close()


def test_a_cancelled_call_is_killed_and_not_answered(connect, gate):
    client = connect("--config", gate.config)
    request_id = client.start("tools/call", {"name": "status"})
    processes = gate.wait_for_calls(1)
    assert client.request("ping")["result"] == {}
    client.send("notifications/cancelled", {"requestId": request_id})
    assert _ended(processes)
    assert client.call("explain")["isError"] is False
    assert client.leave() == (0, [])


def test_a_call_cancelled_while_it_waits_for_a_worker_never_starts(connect, gate):
    client = connect("--config", gate.config)
    running = [client.start("tools/call", {"name": "status"}) for _ in range(4)]
    gate.wait_for_calls(4)
    waiting = client.start("tools/call", {"name": "status"})
    client.send("notifications/cancelled", {"requestId": waiting})
    assert client.request("ping")["result"] == {}
    gate.open()
    replies = [client.receive() for _ in running]
    assert sorted(reply["id"] for reply in replies) == running
    assert client.call("explain")["isError"] is False
    assert gate.none_waiting()
    assert client.leave() == (0, [])


def test_an_id_in_use_is_refused(connect, gate):
    client = connect("--config", gate.config)
    client.send("tools/call", {"name": "status"}, id="same")
    gate.wait_for_calls(1)
    client.send("tools/call", {"name": "explain"}, id="same")
    assert client.receive()["error"]["code"] == -32600
    gate.open()
    assert _text(client.receive()["result"]).startswith("DB: ")


def test_the_end_of_input_ends_the_running_calls_and_the_server(connect, gate):
    client = connect("--config", gate.config)
    for _ in range(5):
        client.start("tools/call", {"name": "status"})
    processes = gate.wait_for_calls(4)
    assert client.leave() == (0, [])
    assert _ended(processes)
    assert gate.none_waiting()
    assert client.stderr() == ""


@pytest.mark.parametrize("sent", [signal.SIGTERM, signal.SIGINT])
def test_a_signal_ends_the_running_calls_and_the_server(connect, gate, sent):
    # A test run in the background of a shell ignores Ctrl-C, and a child inherits it.
    inherited = signal.signal(sent, signal.SIG_DFL)
    try:
        client = connect("--config", gate.config)
    finally:
        signal.signal(sent, inherited)
    client.start("tools/call", {"name": "status"})
    processes = gate.wait_for_calls(1)
    client.process.send_signal(sent)
    assert client.process.wait(timeout=_WAIT) == 0
    assert _ended(processes)
    assert client.stderr() == ""


def test_a_client_that_closed_its_end_ends_the_server_quietly(gate, tmp_path):
    with tempfile.TemporaryFile() as stderr:
        server = subprocess.Popen(
            [_PROCDIAG, "mcp", "--config", str(gate.config)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=stderr,
            env=_env(),
        )
        try:

            def call(name):
                message = {"id": name, "method": "tools/call", "params": {"name": name}}
                line = json.dumps({"jsonrpc": "2.0", **message})
                server.stdin.write(f"{line}\n".encode())
                server.stdin.flush()

            call("status")
            processes = gate.wait_for_calls(1)
            server.stdout.close()
            call("explain")
            assert server.wait(timeout=_WAIT) == 0
            assert _ended(processes)
            stderr.seek(0)
            assert stderr.read() == b""
        finally:
            server.kill()
            server.wait(timeout=_WAIT)
            server.stdin.close()


def test_a_call_that_takes_too_long_is_killed_and_reported(connect, gate, tmp_path):
    launcher = tmp_path / "bin" / "procdiag"
    launcher.parent.mkdir()
    launcher.write_text(
        "from procdiag import cli, mcp\nmcp._TIMEOUT_SEC = 4\ncli.main()\n"
    )
    client = connect("--config", gate.config, command=(sys.executable, str(launcher)))
    client.start("tools/call", {"name": "status"})
    processes = gate.wait_for_calls(1)
    result = client.receive()["result"]
    assert _ended(processes)
    assert result["isError"] is True
    assert "4 秒" in _text(result)
    assert client.request("ping")["result"] == {}
