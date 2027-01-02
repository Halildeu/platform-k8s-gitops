"""site-ops AI bridge behaviour (#3905).

The bridge sits between the site coordination service and a language model.
Everything it is trusted with is checked here against a stand-in for the
Claude Code CLI: who may call it, that the model is run with every tool
switched off and without an API key in its environment, that a failing or
slow model is reported as such, and that nothing read or answered reaches
the log.
"""

import http.client
import importlib.util
import json
import os
import socket
import stat
import threading
from pathlib import Path

import pytest

BRIDGE = Path(__file__).resolve().parents[2] / "bootstrap/host/site-ops-ai-bridge/bridge.py"
UNIT = BRIDGE.with_name("site-ops-ai-bridge.service")
INSTALL = BRIDGE.with_name("install.sh")
TOKEN = "t" * 40
SECRET_WORDS = "korkuluk montajını Murat ustaya verelim"
SYSTEM = "You read one message. --tools Bash"
# What site-ops-service sends (AssistPrompt.SCHEMA in platform-backend).
SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["kind"],
    "properties": {
        "kind": {"type": "string", "enum": ["command", "ask", "none"]},
        "command": {"type": "string"},
        "text": {"type": "string"},
    },
}
ASK = {"system": SYSTEM, "input": SECRET_WORDS, "schema": SCHEMA}

FAKE_CLI = r'''#!/usr/bin/env python3
import json, os, sys, time
record = os.environ["HOME"] + "/seen.json"
argv = sys.argv[1:]
prompt_path = argv[argv.index("--system-prompt-file") + 1] if "--system-prompt-file" in argv else ""
json.dump({"argv": argv, "stdin": sys.stdin.read(), "env": dict(os.environ), "cwd": os.getcwd(),
           "prompt_path": prompt_path, "prompt": open(prompt_path).read() if prompt_path else None,
           "prompt_mode": oct(os.stat(prompt_path).st_mode & 0o777) if prompt_path else None},
          open(record, "w"))
mode = open(os.environ["HOME"] + "/mode").read().strip()
if mode == "slow":
    time.sleep(5)
if mode == "garbage":
    print("Not logged in. Run claude auth login")
    sys.exit(1)
if mode == "error":
    # An error that still carries something answer-shaped must not be passed on.
    print(json.dumps({"is_error": True, "result": "Not logged in",
                      "structured_output": {"kind": "command", "command": "iptal 5"}}))
    sys.exit(1)
if mode == "unstructured":
    print(json.dumps({"is_error": False, "result": "işlerim"}))
    sys.exit(0)
print(json.dumps({"is_error": False, "result": "", "structured_output": {"kind": "command", "command": "işlerim"}}))
'''


def _load():
    spec = importlib.util.spec_from_file_location("site_ops_ai_bridge", BRIDGE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def bridge(tmp_path, monkeypatch):
    module = _load()
    home = tmp_path / "home"
    home.mkdir()
    cli = home / "claude"
    cli.write_text(FAKE_CLI)
    cli.chmod(cli.stat().st_mode | stat.S_IXUSR)
    (home / "mode").write_text("ok")
    token_file = tmp_path / "token"
    token_file.write_text(TOKEN + "\n")
    # Present in the caller's environment on purpose: it must not reach the CLI.
    monkeypatch.setenv("ANTHROPIC_API_KEY", "must-not-leak")
    settings = module.Settings({
        "BRIDGE_BIND": "127.0.0.1", "BRIDGE_PORT": "0", "BRIDGE_TOKEN_FILE": str(token_file),
        "BRIDGE_CLAUDE": str(cli), "BRIDGE_MODEL": "claude-opus-5-6", "BRIDGE_TIMEOUT_S": "1.5",
        "BRIDGE_WORKDIR": str(tmp_path / "work"), "HOME": str(home),
    })
    server = module.serve(settings)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield {"port": server.server_address[1], "home": home, "module": module}
    finally:
        server.shutdown()
        server.server_close()


def _call(bridge, method="POST", path="/v1/read", body=ASK, token=TOKEN, raw=None):
    connection = http.client.HTTPConnection("127.0.0.1", bridge["port"], timeout=10)
    headers = {"Content-Type": "application/json"}
    if token is not None:
        headers["Authorization"] = "Bearer " + token
    payload = raw if raw is not None else json.dumps(body).encode("utf-8")
    connection.request(method, path, body=payload if method == "POST" else None, headers=headers)
    response = connection.getresponse()
    text = response.read().decode("utf-8")
    connection.close()
    return response.status, json.loads(text), response.getheader("Server", "")


def _streamed(bridge, pieces, token=TOKEN):
    """Send a body the way site-ops-service does: in chunks, with no length stated."""
    connection = http.client.HTTPConnection("127.0.0.1", bridge["port"], timeout=10)
    headers = {"Content-Type": "application/json", "Authorization": "Bearer " + token,
               "Transfer-Encoding": "chunked"}
    connection.request("POST", "/v1/read", body=iter(pieces), headers=headers, encode_chunked=True)
    response = connection.getresponse()
    text = response.read().decode("utf-8")
    connection.close()
    return response.status, json.loads(text)


def _wire(bridge, head, payload):
    """Send bytes exactly as given; what comes back is the status line's code."""
    with socket.create_connection(("127.0.0.1", bridge["port"]), timeout=10) as connection:
        connection.sendall(("POST /v1/read HTTP/1.1\r\nHost: bridge\r\nAuthorization: Bearer %s\r\n"
                            "Content-Type: application/json\r\n%s\r\n" % (TOKEN, head)).encode("ascii") + payload)
        connection.shutdown(socket.SHUT_WR)
        answer = b""
        while piece := connection.recv(4096):
            answer += piece
    return int(answer.split(b" ", 2)[1])


def _seen(bridge):
    return json.loads((bridge["home"] / "seen.json").read_text())


def test_an_answer_comes_back_unchanged_and_the_model_runs_with_no_tools(bridge):
    status, body, server = _call(bridge)

    assert (status, body) == (200, {"output": {"kind": "command", "command": "işlerim"}})
    assert "Python" not in server
    seen = _seen(bridge)
    argv = seen["argv"]
    assert argv[0] == "-p"
    assert argv[argv.index("--tools") + 1] == "", "every built-in tool must be off"
    assert "--strict-mcp-config" in argv and "--no-session-persistence" in argv
    assert argv[argv.index("--permission-mode") + 1] == "dontAsk"
    assert argv[argv.index("--model") + 1] == "claude-opus-5-6"
    assert json.loads(argv[argv.index("--json-schema") + 1]) == SCHEMA
    assert seen["stdin"] == SECRET_WORDS
    assert seen["cwd"].endswith("/work")


def test_nothing_the_caller_sends_is_on_the_command_line(bridge):
    _call(bridge)

    seen = _seen(bridge)
    joined = " ".join(seen["argv"])
    assert SECRET_WORDS not in joined, "what is read must not show in the process list"
    assert SYSTEM not in joined and "--system-prompt" not in [a for a in seen["argv"] if a != "--system-prompt-file"]
    assert seen["argv"].count("--tools") == 1, "a prompt that looks like a flag must not become one"
    # The prompt travels through a private file that is gone afterwards.
    assert seen["prompt"] == SYSTEM
    assert seen["prompt_mode"] == "0o600"
    assert seen["prompt_path"].startswith(seen["cwd"])
    assert not Path(seen["prompt_path"]).exists()


@pytest.mark.parametrize("schema", [
    {"type": "object"},
    {**SCHEMA, "additionalProperties": True},
    {**SCHEMA, "properties": {**SCHEMA["properties"], "shell": {"type": "string"}}},
])
def test_a_caller_that_expects_another_shape_is_refused(bridge, schema):
    status, body, _ = _call(bridge, body={**ASK, "schema": schema})

    assert (status, body) == (400, {"error": "schema-mismatch"})
    assert not (bridge["home"] / "seen.json").exists()


def test_the_model_gets_a_small_fixed_environment_without_an_api_key(bridge):
    _call(bridge)

    env = _seen(bridge)["env"]
    assert "ANTHROPIC_API_KEY" not in env
    assert env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] == "1"
    assert set(env) <= {"HOME", "PATH", "LANG", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC",
                        "DISABLE_AUTOUPDATER", "LC_CTYPE", "__CF_USER_TEXT_ENCODING"}


@pytest.mark.parametrize("token", [None, "", "wrong" * 8, TOKEN[:-1], TOKEN + "x"])
def test_only_the_holder_of_the_shared_secret_is_served(bridge, token):
    status, body, _ = _call(bridge, token=token)

    assert (status, body) == (401, {"error": "unauthorized"})
    assert not (bridge["home"] / "seen.json").exists(), "the model must not run for a stranger"


@pytest.mark.parametrize("mode,expected", [
    ("error", 502), ("garbage", 502), ("unstructured", 502), ("slow", 504),
])
def test_a_failing_or_slow_model_is_reported_not_passed_on(bridge, mode, expected):
    (bridge["home"] / "mode").write_text(mode)

    status, body, _ = _call(bridge)

    assert status == expected
    assert "output" not in body


@pytest.mark.parametrize("body", [
    {"system": "s", "input": "i"},
    {"system": "s", "input": "i", "schema": "not-an-object"},
    {"system": "", "input": "i", "schema": SCHEMA},
    {"system": "s", "input": "   ", "schema": SCHEMA},
    {"system": "s" * 9000, "input": "i", "schema": SCHEMA},
    {"system": ["s"], "input": "i", "schema": SCHEMA},
    ["not", "an", "object"],
])
def test_a_malformed_question_never_reaches_the_model(bridge, body):
    status, _, _ = _call(bridge, body=body)

    assert status == 400
    assert not (bridge["home"] / "seen.json").exists()


def test_an_oversized_question_and_other_paths_are_refused(bridge):
    assert _call(bridge, raw=b"x" * (70 * 1024))[0] == 413
    assert _call(bridge, path="/v1/other")[0] == 404
    assert _call(bridge, method="GET", path="/v1/read")[0] == 404
    assert _call(bridge, method="GET", path="/healthz", token=None)[:2] == (200, {"ok": True})
    assert not (bridge["home"] / "seen.json").exists()


def test_a_question_sent_in_chunks_with_no_length_is_answered_the_same(bridge):
    # The service's HTTP client streams: the first real message on the line was
    # turned away with 411 before anything was read, and the line fell back to
    # "Anlayamadım". A letter split across two chunks must survive too.
    whole = json.dumps(ASK, ensure_ascii=False).encode("utf-8")
    cut = whole.index("ı".encode("utf-8")) + 1
    pieces = [whole[:7], whole[7:cut], whole[cut:]]

    status, answer = _streamed(bridge, pieces)

    assert (status, answer) == (200, {"output": {"kind": "command", "command": "işlerim"}})
    assert _seen(bridge)["stdin"] == ASK["input"]
    assert _call(bridge)[:2] == (status, answer)


def test_chunk_extensions_and_trailers_are_read_past(bridge):
    whole = json.dumps(ASK).encode("utf-8")
    payload = b"%x;note=1\r\n%s\r\n0\r\nX-Checked: yes\r\n\r\n" % (len(whole), whole)

    assert _wire(bridge, "Transfer-Encoding: chunked\r\n", payload) == 200


def test_an_oversized_streamed_question_is_refused_unread(bridge):
    piece = b"x" * (20 * 1024)

    status, answer = _streamed(bridge, [piece] * 4)

    assert (status, answer) == (413, {"error": "too-large"})
    assert not (bridge["home"] / "seen.json").exists()


# A question that would be answered if it were framed properly, so that the
# framing is the only thing each case below gets wrong.
GOOD = json.dumps(ASK).encode("utf-8")
CHUNKED = "Transfer-Encoding: chunked\r\n"
END = b"\r\n0\r\n\r\n"


@pytest.mark.parametrize("head, payload", [
    (CHUNKED, b"zz\r\n" + GOOD + END),
    (CHUNKED, b"+%x\r\n" % len(GOOD) + GOOD + END),
    (CHUNKED, b"0x%x\r\n" % len(GOOD) + GOOD + END),
    (CHUNKED, b"%x\r\n" % (len(GOOD) + 40) + GOOD + END),
    (CHUNKED, b"%x\r\n" % len(GOOD) + GOOD + b"\n0\r\n\r\n"),
    (CHUNKED, b"%x\r\n" % len(GOOD) + GOOD + b"\r\n"),
    (CHUNKED, b"%x\r\n" % len(GOOD) + GOOD + b"\r\n0\r\n" + b"X-T: 1\r\n" * 40 + b"\r\n"),
    (CHUNKED, b"%x;" % len(GOOD) + b"a" * 400 + b"\r\n" + GOOD + END),
    ("Transfer-Encoding: gzip\r\n", b"%x\r\n" % len(GOOD) + GOOD + END),
    (CHUNKED + "Content-Length: %d\r\n" % len(GOOD), b"%x\r\n" % len(GOOD) + GOOD + END),
    ("Content-Length: %d\r\n" % (len(GOOD) + 10), GOOD),
])
def test_a_body_that_is_not_framed_properly_never_reaches_the_model(bridge, head, payload):
    assert _wire(bridge, CHUNKED, b"%x\r\n" % len(GOOD) + GOOD + END) == 200
    (bridge["home"] / "seen.json").unlink()

    assert _wire(bridge, head, payload) == 400
    assert not (bridge["home"] / "seen.json").exists()


def test_a_question_with_no_framing_at_all_is_told_to_state_its_length(bridge):
    assert _wire(bridge, "", b"") == 411
    assert _wire(bridge, "Content-Length: two\r\n", b"{}") == 411
    assert not (bridge["home"] / "seen.json").exists()


def test_nothing_read_or_answered_is_logged(bridge, capfd):
    capfd.readouterr()
    _call(bridge)
    (bridge["home"] / "mode").write_text("error")
    _call(bridge)

    captured = capfd.readouterr()
    log = captured.err + captured.out
    assert "POST /v1/read 200" in log and "POST /v1/read 502" in log
    assert SECRET_WORDS not in log and "işlerim" not in log and TOKEN not in log


def test_the_bridge_refuses_to_start_without_a_real_secret(tmp_path):
    module = _load()
    short = tmp_path / "token"
    short.write_text("short")

    with pytest.raises(SystemExit):
        module.Settings({"BRIDGE_TOKEN_FILE": str(short)})
    with pytest.raises(SystemExit):
        module.Settings({})
    good = tmp_path / "good"
    good.write_text(TOKEN)
    assert module.Settings({"BRIDGE_TOKEN_FILE": str(good)}).bind == "127.0.0.1", "loopback unless told otherwise"


def test_the_service_runs_unprivileged_and_never_on_every_address():
    unit = UNIT.read_text()
    assert "User=siteops-ai" in unit and "NoNewPrivileges=true" in unit and "ProtectSystem=strict" in unit
    install = INSTALL.read_text()
    assert 'case "$BRIDGE_BIND" in 0.0.0.0|::|"*")' in install
    assert "chmod 0640 /etc/site-ops-ai-bridge/token" in install
    # The secret is created on the host and must never be echoed by the installer.
    assert "cat /etc/site-ops-ai-bridge/token" not in install
