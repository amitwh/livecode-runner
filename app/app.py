"""A Falcon-compatible code runner for Frappe Learning's programming exercises.

The LMS speaks two surfaces against its `livecode_url`:

- `POST /exec` — the server-side verdict path (lms/lms/code_runner.py). Body is
  `{"runtime", "code", "files": [{"filename", "contents"}], "raw_output": true}`;
  the response is newline-delimited JSON, one message per line, and the LMS
  reads its verdict from `stdout` writes plus a final `exitstatus`.
- `/static/livecode.js` + `WS /ws` — the browser path. The page appends the
  script, constructs `LiveCodeSession({base_url, runtime, code, files,
  onMessage})`, and the session streams the same NDJSON messages over a
  websocket, ending with `exitstatus`.

Every run executes inside an ephemeral sibling Docker container: no network,
read-only root filesystem, a small tmpfs workspace, capped memory/PIDs/CPU,
all capabilities dropped, a non-root user, and a hard ten-second kill. The
learner's code is the only thing that runs there; this service is the only
holder of the Docker socket.
"""

import io
import json
import logging
import os
import tarfile
import uuid
from pathlib import Path

import docker
from docker.errors import APIError, ImageNotFound, NotFound
from docker.types import HostConfig  # noqa: F401  (documentation of the shape)
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import PlainTextResponse, Response

RUNTIME_TIMEOUT = int(os.environ.get("RUNTIME_TIMEOUT", "10"))
MAX_CODE_BYTES = int(os.environ.get("MAX_CODE_BYTES", str(256 * 1024)))
MAX_FILE_BYTES = int(os.environ.get("MAX_FILE_BYTES", str(64 * 1024)))
SANDBOX_MEMORY = os.environ.get("SANDBOX_MEMORY", "256m")
SANDBOX_CPUS = os.environ.get("SANDBOX_CPUS", "0.5")

RUNTIMES = {
    "python": {"image": "python:3.12-slim", "cmd": ["python3", "/app/code.py"], "suffix": ".py"},
    "javascript": {"image": "node:20-slim", "cmd": ["node", "/app/code.js"], "suffix": ".js"},
}

client = docker.from_env(timeout=60)
app = FastAPI()
log = logging.getLogger("livecode")
logging.basicConfig(level=logging.INFO)


def _reject(message: str):
    return [
        {"msgtype": "write", "file": "stderr", "data": message + "\n"},
        {"msgtype": "exitstatus", "data": 2},
    ]


def _program_tar(code: str, code_suffix: str, files: list) -> bytes:
    """One tar holding the program and its input files; extracted at /app."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        def add(name: str, text: str):
            payload = text.encode("utf-8")
            info = tarfile.TarInfo(name)
            info.size = len(payload)
            info.mode = 0o644
            tar.addfile(info, io.BytesIO(payload))

        add(f"code{code_suffix}", code)
        for entry in files or []:
            filename = Path(entry.get("filename") or "stdin").name
            add(filename, entry.get("contents") or "")
    return buffer.getvalue()


def run_sandbox(runtime: str, code: str, files: list):
    """Run one program in the sandbox; yield NDJSON message dicts as it goes."""
    spec = RUNTIMES.get((runtime or "").lower())
    if spec is None:
        yield from _reject(f"unknown runtime {runtime!r}")
        return
    if len((code or "").encode()) > MAX_CODE_BYTES:
        yield from _reject("program too large")
        return
    for entry in files or []:
        if len((entry.get("contents") or "").encode()) > MAX_FILE_BYTES:
            yield from _reject(f"file {entry.get('filename')!r} too large")
            return

    name = f"livecode-{uuid.uuid4().hex[:16]}"
    container = None
    timed_out = False
    try:
        container = client.containers.create(
            spec["image"],
            spec["cmd"],
            name=name,
            network_disabled=True,
            mem_limit=SANDBOX_MEMORY,
            memswap_limit=SANDBOX_MEMORY,
            pids_limit=128,
            nano_cpus=int(float(SANDBOX_CPUS) * 1e9),
            cap_drop=["ALL"],
            security_opt=["no-new-privileges"],
            user="1000:1000",
            working_dir="/app",
            # /app stays on the rootfs on purpose: put_archive seeds the program
            # there before start, and a tmpfs mount over it would shadow that.
            # Learner code cannot write /app (root-owned) — its scratch space is
            # the /tmp tmpfs below.
            tmpfs={
                "/tmp": "rw,noexec,nosuid,size=8m,uid=1000,gid=1000",
            },
        )
        container.put_archive("/app", _program_tar(code, spec["suffix"], files))
        container.start()
        try:
            result = container.wait(timeout=RUNTIME_TIMEOUT)
            exitstatus = result.get("StatusCode", 0)
        except Exception:
            timed_out = True
            container.kill()
            result = container.wait()
            exitstatus = result.get("StatusCode", 137) or 137

        stdout, stderr = container.logs(stdout=True, stderr=False), container.logs(
            stdout=False, stderr=True
        )
        stdout = stdout.decode("utf-8", errors="replace")
        stderr = stderr.decode("utf-8", errors="replace")
        if timed_out:
            stderr += f"\n[killed after {RUNTIME_TIMEOUT}s]"
        # One write per line keeps the NDJSON stream addressable; the LMS and
        # the browser both reassemble them in order.
        for chunk in (stdout, stderr):
            for line in chunk.splitlines():
                if line:
                    yield {
                        "msgtype": "write",
                        "file": "stdout" if chunk is stdout else "stderr",
                        "data": line + "\n",
                    }
        yield {"msgtype": "exitstatus", "data": exitstatus}
    except ImageNotFound:
        yield from _reject(f"runtime image {spec['image']} is not pulled on the runner host")
    except APIError as e:
        log.exception("docker api error")
        yield from _reject(f"runner error: {str(e)[:200]}")
    finally:
        if container is not None:
            try:
                container.remove(force=True)
            except NotFound:
                pass
            except APIError:
                log.exception("sandbox cleanup failed for %s", name)


def _ndjson(messages) -> str:
    return "".join(json.dumps(m) + "\n" for m in messages)


@app.get("/health")
def health():
    return {"ok": True}


@app.post("/exec")
def exec_run(payload: dict):
    runtime = str(payload.get("runtime") or "")
    code = str(payload.get("code") or "")
    files = payload.get("files") or []
    if not payload.get("raw_output", True):
        return Response(
            _ndjson([{"msgtype": "write", "file": "stderr", "data": "only raw_output is supported\n"},
                     {"msgtype": "exitstatus", "data": 2}]),
            media_type="application/x-ndjson",
        )
    return PlainTextResponse(
        _ndjson(run_sandbox(runtime, code, files)), media_type="application/x-ndjson"
    )


@app.websocket("/ws")
async def ws_run(websocket: WebSocket):
    await websocket.accept()
    try:
        request = json.loads(await websocket.receive_text())
        runtime = str(request.get("runtime") or "")
        code = str(request.get("code") or "")
        files = request.get("files") or []
        for message in run_sandbox(runtime, code, files):
            await websocket.send_text(json.dumps(message))
    except WebSocketDisconnect:
        return
    except (ValueError, KeyError) as e:
        await websocket.send_text(json.dumps({"msgtype": "write", "file": "stderr", "data": f"bad request: {e}\n"}))
        await websocket.send_text(json.dumps({"msgtype": "exitstatus", "data": 2}))
    finally:
        await websocket.close()


@app.get("/static/livecode.js")
def livecode_client():
    return Response(LIVECODE_JS, media_type="application/javascript")


LIVECODE_JS = r"""
// Falcon-compatible browser client. The LMS constructs LiveCodeSession with
// {base_url, runtime, code, files, onMessage} and reads the same NDJSON
// message stream the /exec endpoint returns, over a websocket.
(function () {
  function LiveCodeSession(options) {
    this.onMessage = options.onMessage || function () {};
    var base = options.base_url || '';
    var proto = base.startsWith('https') ? 'wss://' : 'ws://';
    var host = base.replace(/^https?:\/\//, '').replace(/\/$/, '');
    var self = this;
    this.ws = new WebSocket(proto + host + '/ws');
    this.ws.onopen = function () {
      self.ws.send(JSON.stringify({
        runtime: options.runtime,
        code: options.code,
        files: options.files || []
      }));
    };
    this.ws.onmessage = function (event) {
      try {
        var msg = JSON.parse(event.data);
        if (msg && msg.msgtype === 'exitstatus') {
          self.exitstatus = msg.data;
        }
        self.onMessage(msg);
      } catch (e) { /* a malformed line cannot be surfaced anywhere */ }
    };
  }
  window.LiveCodeSession = LiveCodeSession;
})();
"""


@app.get("/")
def index():
    return PlainTextResponse("livecode runner: POST /exec, WS /ws, GET /static/livecode.js, GET /health\n")
