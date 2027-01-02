#!/usr/bin/env python3
"""site-ops AI bridge (#3905) — lets the site coordination service ask a
language model what a WhatsApp message means.

The service sends one question at a time: a system prompt, the text to read
and the shape it expects the answer in. This process runs the Claude Code CLI
for it with every tool switched off, so the model can only answer in that
shape; it cannot read files, run commands or reach the network. The answer is
passed back unchanged. What it means, and whether anything is done with it, is
decided by the service under the writer's own rights.

Nothing a caller sends ever becomes part of the command line: the shape of the
answer is fixed here (a caller that expects another shape is refused), the
system prompt goes through a private file and the text through stdin.

Nothing that is read or answered is written to the log: only the time taken
and whether it worked.

Settings come from the environment (see site-ops-ai-bridge.service):
  BRIDGE_BIND / BRIDGE_PORT   where to listen (never a public address)
  BRIDGE_TOKEN_FILE           file holding the shared secret callers must send
  BRIDGE_CLAUDE               path of the claude binary
  BRIDGE_MODEL                model to ask
  BRIDGE_TIMEOUT_S            how long one answer may take
  BRIDGE_WORKDIR              empty directory the CLI runs in
"""

import hmac
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MAX_BODY = 64 * 1024
MAX_SYSTEM = 8_000
MAX_INPUT = 24_000
MIN_TOKEN = 32
PARALLEL = 2
QUEUE_WAIT_S = 5
READ_WAIT_S = 15
MAX_CHUNK_LINE = 256
MAX_TRAILER_LINES = 16
CHUNK_SIZE = re.compile(rb"[0-9A-Fa-f]{1,8}")

# The one shape an answer can have. It is the service's AssistPrompt.SCHEMA
# (platform-backend, site-ops-service); the two have to change together.
ANSWER_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["kind"],
    "properties": {
        "kind": {"type": "string", "enum": ["command", "ask", "none"]},
        "command": {"type": "string"},
        "text": {"type": "string"},
    },
}


class Settings:
    def __init__(self, env):
        self.bind = env.get("BRIDGE_BIND", "127.0.0.1")
        self.port = int(env.get("BRIDGE_PORT", "18102"))
        self.claude = env.get("BRIDGE_CLAUDE", os.path.expanduser("~/.local/bin/claude"))
        self.model = env.get("BRIDGE_MODEL", "claude-opus-5-6")
        self.timeout = float(env.get("BRIDGE_TIMEOUT_S", "40"))
        self.workdir = env.get("BRIDGE_WORKDIR", os.path.expanduser("~/.local/state/site-ops-ai-bridge"))
        self.home = env.get("HOME", os.path.expanduser("~"))
        token_file = env.get("BRIDGE_TOKEN_FILE", "")
        if not token_file:
            raise SystemExit("BRIDGE_TOKEN_FILE is required")
        with open(token_file, encoding="utf-8") as handle:
            self.token = handle.read().strip()
        if len(self.token) < MIN_TOKEN:
            raise SystemExit("the shared secret is missing or too short")


class ModelFailed(Exception):
    """The model gave no usable answer; the reason is safe to log."""


def ask_model(settings, system, text):
    """Runs the CLI once with no tools and returns the structured answer."""
    prompt_file = tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=settings.workdir,
                                              prefix="system-", suffix=".txt", delete=False)
    try:
        with prompt_file:
            prompt_file.write(system)
        return run_cli(settings, prompt_file.name, text)
    finally:
        os.unlink(prompt_file.name)


def run_cli(settings, prompt_path, text):
    argv = [
        settings.claude, "-p",
        "--model", settings.model,
        "--output-format", "json",
        "--json-schema", json.dumps(ANSWER_SCHEMA),
        "--system-prompt-file", prompt_path,
        "--tools", "",
        "--strict-mcp-config",
        "--no-session-persistence",
        "--permission-mode", "dontAsk",
    ]
    # A fixed, small environment: in particular no ANTHROPIC_API_KEY, which
    # would silently replace the signed-in account.
    env = {
        "HOME": settings.home,
        "PATH": os.path.dirname(settings.claude) + ":/usr/local/bin:/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "DISABLE_AUTOUPDATER": "1",
    }
    try:
        done = subprocess.run(argv, input=text, capture_output=True, text=True, encoding="utf-8",
                              timeout=settings.timeout, cwd=settings.workdir, env=env, check=False)
    except subprocess.TimeoutExpired:
        raise
    except OSError as error:
        raise ModelFailed("cli-not-runnable:" + type(error).__name__) from error
    try:
        result = json.loads(done.stdout)
    except ValueError as error:
        raise ModelFailed("cli-output-not-json:exit=%d" % done.returncode) from error
    if not isinstance(result, dict) or result.get("is_error"):
        raise ModelFailed("cli-reported-error:exit=%d" % done.returncode)
    answer = result.get("structured_output")
    if not isinstance(answer, dict):
        raise ModelFailed("no-structured-answer")
    return answer


class BadBody(Exception):
    """The request body could not be read as sent."""


class TooLarge(Exception):
    """The request body is larger than anything this bridge is asked to read."""


def read_chunked(stream):
    """The body of a request sent in chunks (RFC 9112 section 7.1), at most MAX_BODY bytes.

    Spring's RestClient over the JDK HTTP client, which is what site-ops-service
    calls with, streams its body and so never states a length up front.
    """
    body = bytearray()
    while True:
        line = stream.readline(MAX_CHUNK_LINE + 1)
        if not line.endswith(b"\n"):
            raise BadBody("chunk-size-line")
        size_text = line.split(b";", 1)[0].strip()
        if not CHUNK_SIZE.fullmatch(size_text):
            raise BadBody("chunk-size")
        size = int(size_text, 16)
        if size == 0:
            break
        if len(body) + size > MAX_BODY:
            raise TooLarge()
        chunk = stream.read(size)
        if len(chunk) != size or stream.readline(3) != b"\r\n":
            raise BadBody("chunk-data")
        body += chunk
    for _ in range(MAX_TRAILER_LINES):
        line = stream.readline(MAX_CHUNK_LINE + 1)
        if line in (b"\r\n", b"\n"):
            return bytes(body)
        if not line.endswith(b"\n"):
            break
    raise BadBody("chunk-trailer")


def make_handler(settings, slots):

    class Handler(BaseHTTPRequestHandler):
        server_version = "site-ops-ai-bridge"
        sys_version = ""
        protocol_version = "HTTP/1.1"
        # How long one read from the caller may take; not a limit on the model.
        timeout = READ_WAIT_S

        def _body(self):
            """The bytes the caller sent, whichever of the two ways it framed them."""
            encoding = self.headers.get("Transfer-Encoding")
            stated = self.headers.get("Content-Length")
            if encoding is not None:
                # Both framings at once is how one request gets read as two.
                if stated is not None or encoding.strip().lower() != "chunked":
                    raise BadBody("framing")
                return read_chunked(self.rfile)
            if stated is None or not stated.strip().isdigit():
                raise LookupError("length-required")
            length = int(stated)
            if length <= 0 or length > MAX_BODY:
                raise TooLarge()
            body = self.rfile.read(length)
            if len(body) != length:
                raise BadBody("short-body")
            return body

        def log_message(self, *_args):
            # The default line carries the request path only, but nothing of
            # ours should depend on that staying true.
            return

        def _answer(self, status, payload, started, reason=""):
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
            self.close_connection = True
            print("%s %s %d %dms %s" % (self.command, self.path.split("?")[0][:40], status,
                                         int((time.monotonic() - started) * 1000), reason),
                  file=sys.stderr, flush=True)

        def do_GET(self):
            started = time.monotonic()
            if self.path == "/healthz":
                self._answer(200, {"ok": True}, started)
            else:
                self._answer(404, {"error": "not-found"}, started)

        def do_POST(self):
            started = time.monotonic()
            if self.path != "/v1/read":
                self._answer(404, {"error": "not-found"}, started)
                return
            sent = self.headers.get("Authorization", "")
            if not hmac.compare_digest(sent.encode("utf-8"), ("Bearer " + settings.token).encode("utf-8")):
                self._answer(401, {"error": "unauthorized"}, started)
                return
            try:
                body = self._body()
            except LookupError:
                self._answer(411, {"error": "length-required"}, started, "length-required")
                return
            except TooLarge:
                self._answer(413, {"error": "too-large"}, started, "too-large")
                return
            except (BadBody, OSError) as failed:
                self._answer(400, {"error": "bad-request"}, started,
                             "body:" + (str(failed) if isinstance(failed, BadBody) else type(failed).__name__))
                return
            try:
                asked = json.loads(body.decode("utf-8"))
                system, text, schema = asked["system"], asked["input"], asked["schema"]
            except (ValueError, KeyError, TypeError):
                self._answer(400, {"error": "bad-request"}, started)
                return
            if (not isinstance(system, str) or not isinstance(text, str)
                    or not system.strip() or not text.strip()
                    or len(system) > MAX_SYSTEM or len(text) > MAX_INPUT):
                self._answer(400, {"error": "bad-request"}, started)
                return
            if schema != ANSWER_SCHEMA:
                # The caller and this bridge no longer agree on what an answer
                # looks like; answering in another shape would be worse than not
                # answering.
                self._answer(400, {"error": "schema-mismatch"}, started, "schema-mismatch")
                return
            if not slots.acquire(timeout=QUEUE_WAIT_S):
                self._answer(429, {"error": "busy"}, started)
                return
            try:
                answer = ask_model(settings, system, text)
            except subprocess.TimeoutExpired:
                self._answer(504, {"error": "timeout"}, started, "timeout")
                return
            except ModelFailed as failed:
                self._answer(502, {"error": "model-failed"}, started, str(failed))
                return
            finally:
                slots.release()
            self._answer(200, {"output": answer}, started, "ok")

    return Handler


def serve(settings):
    os.makedirs(settings.workdir, mode=0o700, exist_ok=True)
    server = ThreadingHTTPServer((settings.bind, settings.port),
                                 make_handler(settings, threading.BoundedSemaphore(PARALLEL)))
    server.daemon_threads = True
    return server


if __name__ == "__main__":
    bridge = serve(Settings(os.environ))
    print("listening on %s:%d" % bridge.server_address[:2], file=sys.stderr, flush=True)
    bridge.serve_forever()
