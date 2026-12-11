"""Google Antigravity as a raggie provider (role ``"provider": "antigravity"``).

The turn is handed to the locally installed, logged-in ``agy`` CLI through its
Agent Client Protocol (ACP) stdio server (``agy acp --stdio``), using raggie's
existing ``agent-client-protocol`` dependency (no extra SDK wheel required).

Antigravity keeps its own file, shell, and web built-ins (``read_file``,
``edit_file``, ``write_file``, ``run_command``, ``search_web``, ...) and runs
its own agent loop. Raggie appends its dedicated overlay prompt via ACP
``field_meta.antigravity.systemPrompt.append`` and exposes raggie's tools
(code indexer, ``EditSymbol``, todo list orchestration, ``DispatchSubagent``,
``AskUser``, ``ViewChanges``, skills, user MCP servers) over a lightweight
in-process Streamable HTTP MCP server bound to ``127.0.0.1:0`` with a per-turn
bearer token.

Threading: the ACP client is async and runs on its own event loop in a worker
thread. Everything that touches raggie state (tool handlers, permission
prompts, the DB, the terminal) runs on the agent's own thread: the worker
posts a callable on a queue and waits for the agent thread to run it.
"""

import asyncio
import concurrent.futures
import http.server
import json
import os
import queue
import re
import secrets
import shutil
import subprocess
import threading
import time
import uuid
from typing import Any, Dict, List, Optional

from .chat_history_db import save_message, content_to_text
from .providers import resolve_model, provider_models


PROVIDER = "antigravity"
MCP_SERVER_NAME = "raggie"
MCP_PREFIXES = (
    f"mcp__{MCP_SERVER_NAME}__",
    f"{MCP_SERVER_NAME}/",
    f"{MCP_SERVER_NAME}:",
)

# raggie tools that duplicate an Antigravity built-in, and the built-in that
# does the job instead.
BUILTIN_EQUIVALENTS = {
    "WholeFileContentDump": "read_file",
    "ReadImage": "read_file (it reads images too)",
    "ListDir": "run_command with ls",
    "FileNameSearch": "run_command with find or rg --files",
    "SearchAllFilesContent": "run_command with rg or grep",
    "Shell": "run_command",
    "TempBackgroundService": "run_command with IsDaemon=true",
    "ShellKill": "manage_task with Action='kill'",
    "WriteFile": "write_file",
    "ReplaceText": "edit_file",
    "RemoveFile": "run_command with rm",
    "WebSearch": "search_web",
}
CLASHING_RAGGIE_TOOLS = frozenset(BUILTIN_EQUIVALENTS)

# Antigravity built-ins that write files; checked against raggie's path policy
# and tracked for ViewChanges + incremental reindexing.
_WRITE_TOOLS = frozenset({"edit_file", "write_file", "multi_replace_file_content", "replace_file_content", "write_to_file"})
_READ_TOOLS = frozenset({"read_file", "view_file", "view_file_outline", "view_code_item", "list_dir"})
_SHELL_TOOLS = frozenset({"run_command", "Bash", "Shell"})

_EFFORT_VALUES = ("low", "medium", "high", "xhigh", "max")
_REPLAY_CHAR_LIMIT = 120_000
_INTERRUPT_GRACE = 15.0

SETUP_URL = "https://antigravity.google/docs/getting-started"
NOT_INSTALLED_MESSAGE = (
    "Antigravity CLI (`agy`) isn't installed. Install it from "
    f"{SETUP_URL} and sign in with `agy login`."
)
NOT_SIGNED_IN_MESSAGE = (
    "Antigravity is not signed in. Run `{command} login` in a terminal "
    "and sign in with your Google account."
)

# Where `agy` is commonly installed when not on a launcher's PATH.
_CLI_FALLBACKS = ("~/.local/bin/agy", "~/.antigravity/bin/agy")

_session_map_lock = threading.Lock()
_verified_cli: Optional[str] = None
_models_lock = threading.Lock()
_models_cache: Dict[str, Any] = {"at": 0.0, "models": None}
_MODELS_TTL = 600  # seconds


# ----- CLI discovery & status -----------------------------------------------

def find_cli() -> Optional[str]:
    """Return path to the `agy` executable, or None when not installed."""
    path = shutil.which("agy")
    if path:
        return path
    for candidate in _CLI_FALLBACKS:
        expanded = os.path.expanduser(candidate)
        if os.path.isfile(expanded) and os.access(expanded, os.X_OK):
            return expanded
    return None


def _login_command(cli: str) -> str:
    return "agy" if shutil.which("agy") == cli else f'"{cli}"'


def cli_version(cli: Optional[str] = None, timeout: int = 10) -> str:
    """Installed `agy --version` string, or "" when unavailable."""
    cli = cli or find_cli()
    if not cli:
        return ""
    try:
        done = subprocess.run(
            [cli, "--version"], capture_output=True, text=True, timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if done.returncode != 0:
        return ""
    return (done.stdout or "").strip().splitlines()[0].strip() if (done.stdout or "").strip() else ""


def cli_status(timeout: int = 15) -> Dict[str, Any]:
    """Whether `agy` is installed and signed in."""
    cli = find_cli()
    if not cli:
        return {
            "installed": False,
            "version": "",
            "loggedIn": False,
            "cliPath": "",
            "message": NOT_INSTALLED_MESSAGE,
        }
    version = cli_version(cli, timeout=min(timeout, 10))
    status: Dict[str, Any] = {
        "installed": True,
        "version": version,
        "loggedIn": None,
        "cliPath": cli,
        "message": "",
    }
    try:
        done = subprocess.run(
            [cli, "login", "--status"], capture_output=True, text=True, timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return status
    if done.returncode == 0:
        status["loggedIn"] = True
    else:
        status["loggedIn"] = False
        status["message"] = NOT_SIGNED_IN_MESSAGE.format(command=_login_command(cli))
    return status


def antigravity_status() -> Dict[str, Any]:
    """Everything the setup page shows about the antigravity provider."""
    cli = cli_status()
    return {
        "cli": cli,
        "message": cli["message"],
    }


# ----- Sign-in (runs `agy login --no-browser`) ------------------------------

LOGIN_TIMEOUT = 600
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_URL = re.compile(r"https://\S+")


class _Login:
    def __init__(self):
        self.lock = threading.Lock()
        self.proc = None
        self.state = "idle"  # idle | waiting | succeeded | failed | cancelled
        self.url = ""
        self.lines: List[str] = []
        self.message = ""


_login = _Login()


def login_status() -> Dict[str, str]:
    """Current sign-in state: ``{state, url, message, output}``."""
    with _login.lock:
        return {
            "state": _login.state,
            "url": _login.url,
            "message": _login.message,
            "output": "\n".join(_login.lines[-20:]),
        }


def _login_finished(proc):
    global _verified_cli
    code = proc.wait()
    with _login.lock:
        if _login.proc is not proc or _login.state != "waiting":
            return
        if code == 0:
            _login.state = "succeeded"
            _login.message = "Signed in to Antigravity."
            _verified_cli = None
            _models_cache.update(at=0.0, models=None)
        else:
            _login.state = "failed"
            last = next((line for line in reversed(_login.lines) if line.strip()), "")
            _login.message = f"Sign-in didn't finish: {last}" if last else "Sign-in didn't finish."
        _login.proc = None


def _watch_login(proc):
    for raw in proc.stdout:
        line = _ANSI.sub("", raw).rstrip()
        with _login.lock:
            if _login.proc is not proc:
                return
            _login.lines.append(line)
            match = _URL.search(line)
            if match and not _login.url:
                _login.url = match.group(0)
    _login_finished(proc)


def _expire_login(proc):
    with _login.lock:
        if _login.proc is not proc or proc.poll() is not None:
            return
        _login.state = "failed"
        _login.message = "Sign-in timed out. Start it again when you're ready."
        _login.proc = None
    proc.kill()


def start_login(wait_for_url: float = 5.0) -> Dict[str, str]:
    """Start ``<cli> login --no-browser`` and return the sign-in status."""
    with _login.lock:
        if _login.proc is not None and _login.proc.poll() is None:
            running = True
        else:
            running = False
            cli = find_cli()
            if not cli:
                _login.state, _login.url, _login.lines = "failed", "", []
                _login.message = NOT_INSTALLED_MESSAGE
                _login.proc = None
            else:
                try:
                    proc = subprocess.Popen(
                        [cli, "login", "--no-browser"],
                        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT, text=True, bufsize=1,
                    )
                except OSError as err:
                    _login.state, _login.url, _login.lines = "failed", "", []
                    _login.message = f"Couldn't start Antigravity sign-in: {err}"
                    _login.proc = None
                else:
                    _login.proc = proc
                    _login.state, _login.url, _login.lines = "waiting", "", []
                    _login.message = ""
                    threading.Thread(target=_watch_login, args=(proc,), daemon=True).start()
                    timer = threading.Timer(LOGIN_TIMEOUT, _expire_login, args=(proc,))
                    timer.daemon = True
                    timer.start()
    if not running:
        deadline = time.time() + wait_for_url
        while time.time() < deadline:
            status = login_status()
            if status["url"] or status["state"] != "waiting":
                break
            time.sleep(0.1)
    return login_status()


def submit_login_code(code: str) -> Dict[str, str]:
    """Pass the authorization code from the sign-in page to the waiting CLI."""
    code = (code or "").strip()
    with _login.lock:
        proc = _login.proc
        if proc is not None and proc.poll() is None and code:
            try:
                proc.stdin.write(code + "\n")
                proc.stdin.flush()
            except OSError:
                pass
    return login_status()


def cancel_login() -> Dict[str, str]:
    """Stop a sign-in that is still waiting."""
    with _login.lock:
        proc = _login.proc
        _login.proc = None
        if proc is not None and proc.poll() is None:
            _login.state = "cancelled"
            _login.message = ""
        else:
            proc = None
    if proc is not None:
        proc.kill()
    return login_status()


# ----- Model discovery ------------------------------------------------------

def builtin_models() -> List[Dict[str, Any]]:
    """Fallback model list from providers.py."""
    return [dict(m, description="", more=False) for m in provider_models(PROVIDER)]


def extract_models_from_config_options(config_options) -> List[Dict[str, Any]]:
    """Extract normalized ``{"id", "label", "description", "more"}`` models
    from ACP ``NewSessionResponse.config_options`` (iterative, no recursion)."""
    out: List[Dict[str, Any]] = []
    seen = set()
    for opt in config_options or []:
        category = getattr(opt, "category", None) or (opt.get("category") if isinstance(opt, dict) else None)
        opt_id = getattr(opt, "id", None) or (opt.get("id") if isinstance(opt, dict) else None)
        if category != "model" and opt_id != "model":
            continue
        raw_options = getattr(opt, "options", None)
        if raw_options is None and isinstance(opt, dict):
            raw_options = opt.get("options") or []
        # Flatten either SessionConfigSelectOption or SessionConfigSelectGroup
        stack = list(raw_options or [])
        idx = 0
        while idx < len(stack):
            item = stack[idx]
            idx += 1
            sub = getattr(item, "options", None)
            if sub is None and isinstance(item, dict) and "options" in item:
                sub = item["options"]
            if sub is not None:
                stack.extend(sub)
                continue
            val = getattr(item, "value", None) if not isinstance(item, dict) else item.get("value")
            name = getattr(item, "name", None) if not isinstance(item, dict) else item.get("name")
            desc = getattr(item, "description", None) if not isinstance(item, dict) else item.get("description")
            model_id = str(val or "").strip()
            if not model_id or model_id in seen:
                continue
            seen.add(model_id)
            out.append({
                "id": model_id,
                "label": str(name or model_id),
                "description": str(desc or ""),
                "more": False,
            })
    return out


def _fetch_models(timeout: int) -> List[Dict[str, Any]]:
    """Ask `agy acp` for the models available to this account."""
    import acp

    cli = find_cli()
    if not cli:
        return []

    class _ProbeClient(acp.Client):
        async def request_permission(self, options, session_id, tool_call, **kwargs):
            return acp.RequestPermissionResponse(outcome={"outcome": "cancelled"})

        async def session_update(self, session_id, update, **kwargs):
            return None

    async def fetch():
        async with acp.spawn_agent_process(_ProbeClient(), cli, "acp", "--stdio") as (conn, _proc):
            await conn.initialize(protocol_version=acp.PROTOCOL_VERSION)
            session = await conn.new_session(cwd=os.getcwd(), mcp_servers=[])
            return extract_models_from_config_options(getattr(session, "config_options", None))

    async def bounded():
        return await asyncio.wait_for(fetch(), timeout)

    return asyncio.run(bounded())


def available_models(timeout: int = 30, refresh: bool = False) -> Dict[str, Any]:
    """Models for selectors: ``{"models": [...], "source", "message"}``."""
    with _models_lock:
        cached = _models_cache["models"]
        if cached and not refresh and time.time() - _models_cache["at"] < _MODELS_TTL:
            return {"models": cached, "source": PROVIDER, "message": ""}
        if not find_cli():
            return {
                "models": builtin_models(),
                "source": "builtin",
                "message": "Install the Antigravity CLI (`agy`) to see your account's models.",
            }
        try:
            models = _fetch_models(timeout)
        except Exception as err:
            message = f"Couldn't get the model list from Antigravity ({type(err).__name__})."
            return {
                "models": cached or builtin_models(),
                "source": PROVIDER if cached else "builtin",
                "message": message,
            }
        if not models:
            return {
                "models": builtin_models(),
                "source": "builtin",
                "message": "",
            }
        _models_cache.update(at=time.time(), models=models)
        return {"models": models, "source": PROVIDER, "message": ""}


# ----- Tool helpers ---------------------------------------------------------

def display_name(tool_name: str) -> str:
    """Tool name shown to the user and stored in history (MCP prefix stripped)."""
    for prefix in MCP_PREFIXES:
        if tool_name.startswith(prefix):
            return tool_name[len(prefix):]
    return tool_name


def is_raggie_mcp_tool(tool_name: str) -> bool:
    return any(tool_name.startswith(prefix) for prefix in MCP_PREFIXES)


def exposed_raggie_tools(role_tools, tool_defs, indexing_enabled: bool):
    """tools.json entries raggie adds on top of Antigravity's built-ins."""
    exposed = []
    for name in role_tools:
        if name in CLASHING_RAGGIE_TOOLS or name not in tool_defs:
            continue
        entry = tool_defs[name]
        if not indexing_enabled and entry.get("indexing", False):
            continue
        exposed.append(entry)
    return exposed


# ----- In-process Streamable HTTP MCP server --------------------------------

class RaggieMcpHttpServer:
    """Lightweight localhost Streamable HTTP MCP server for raggie's tools.

    Exposes ``tools/list`` and ``tools/call`` over JSON-RPC 2.0 at
    ``http://127.0.0.1:<port>/mcp`` guarded by a per-turn random bearer token.
    Each ``tools/call`` invokes ``call_tool(name, args)``, which dispatches to
    raggie's agent thread.
    """

    def __init__(self, entries: List[Dict[str, Any]], call_tool):
        self.token = secrets.token_urlsafe(24)
        self.session_id = uuid.uuid4().hex
        self._call_tool = call_tool
        self._tools = []
        for entry in entries:
            fn = entry.get("function", {})
            name = fn.get("name")
            if not name:
                continue
            self._tools.append({
                "name": name,
                "description": fn.get("description", ""),
                "inputSchema": fn.get("parameters") or {"type": "object", "properties": {}},
            })
        self._server = self._build_server()
        self.port = self._server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}/mcp"
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.1},
            daemon=True,
            name="raggie-mcp-http",
        )

    def start(self):
        self._thread.start()
        return self

    def close(self):
        try:
            self._server.shutdown()
        except Exception:
            pass
        try:
            self._server.server_close()
        except Exception:
            pass

    def _handle_rpc(self, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        req_id = payload.get("id")
        method = payload.get("method", "")
        params = payload.get("params") or {}

        # Notifications have no id and expect no JSON-RPC response body.
        if method.startswith("notifications/"):
            return None

        if method == "initialize":
            proto = params.get("protocolVersion") or "2025-03-26"
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": proto,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": MCP_SERVER_NAME, "version": "1.0.0"},
                },
            }
        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": self._tools}}
        if method == "tools/call":
            tool_name = params.get("name", "")
            arguments = params.get("arguments") or {}
            try:
                result = self._call_tool(tool_name, arguments)
            except Exception as err:
                result = {
                    "content": [{"type": "text", "text": f"Error: {err}"}],
                    "isError": True,
                }
            return {"jsonrpc": "2.0", "id": req_id, "result": result}

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }

    def _build_server(self):
        outer = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):  # noqa: A002
                return  # silence stderr request logs

            def _authorized(self) -> bool:
                auth = self.headers.get("Authorization", "")
                return secrets.compare_digest(auth, f"Bearer {outer.token}")

            def _send_json(self, code: int, body: Optional[Dict[str, Any]]):
                raw = b"" if body is None else json.dumps(body).encode("utf-8")
                self.send_response(code)
                self.send_header("Mcp-Session-Id", outer.session_id)
                if body is not None:
                    self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                if raw:
                    self.wfile.write(raw)

            def do_POST(self):  # noqa: N802
                if not self._authorized():
                    self._send_json(401, {"error": "unauthorized"})
                    return
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw = self.rfile.read(length) if length > 0 else b""
                try:
                    payload = json.loads(raw.decode("utf-8")) if raw else {}
                except ValueError:
                    self._send_json(400, {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32700, "message": "Parse error"},
                    })
                    return
                response = outer._handle_rpc(payload)
                if response is None:
                    self._send_json(202, None)
                else:
                    self._send_json(200, response)

            def do_GET(self):  # noqa: N802
                if not self._authorized():
                    self._send_json(401, {"error": "unauthorized"})
                    return
                self._send_json(405, {"error": "SSE stream not supported; use POST"})

            def do_DELETE(self):  # noqa: N802
                if not self._authorized():
                    self._send_json(401, {"error": "unauthorized"})
                    return
                self._send_json(200, {"ok": True})

        return http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)


# ----- ACP update translator ------------------------------------------------

def _content_block_text(content) -> str:
    """Flatten an ACP content block or list of blocks to plain text."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [_content_block_text(item) for item in content]
        return "\n".join(p for p in parts if p)
    # Pydantic model or dict
    if isinstance(content, dict):
        if "text" in content and content["text"]:
            return str(content["text"])
        if "content" in content:
            return _content_block_text(content["content"])
        if content.get("type") == "diff":
            path = content.get("path", "")
            return f"Edited {path}" if path else "Edited file"
        return json.dumps(content)[:2000]
    text = getattr(content, "text", None)
    if text is not None:
        return str(text)
    inner = getattr(content, "content", None)
    if inner is not None:
        return _content_block_text(inner)
    path = getattr(content, "path", None)
    if path is not None:
        return f"Edited {path}"
    return str(content)


class Translator:
    """Turns ACP session updates into raggie events and persisted history.

    Pure bookkeeping (no I/O except the ``persist`` callback), so it can be
    unit-tested without the ``agy`` CLI. Emits tool calls strictly as
    ``tool_call`` -> ``tool_result`` pairs in call order.
    """

    def __init__(self, persist, stream: bool):
        self.persist = persist
        self.stream = stream
        self._pending: Optional[Dict[str, Any]] = None
        self._order: List[str] = []
        self._calls: Dict[str, Any] = {}      # tool_call_id -> (name, args_json)
        self._results: Dict[str, Any] = {}    # tool_call_id -> (text, is_error)
        self._announced: Optional[str] = None

    def _ensure_pending(self) -> Dict[str, Any]:
        if self._pending is None:
            self._pending = {"role": "assistant", "content": ""}
        return self._pending

    def handle_update(self, update) -> List[tuple]:
        """Process one ACP session update object; return raggie event tuples."""
        events: List[tuple] = []
        kind = getattr(update, "session_update", None) or type(update).__name__

        if kind in ("agent_message_chunk", "AgentMessageChunk"):
            text = _content_block_text(getattr(update, "content", None))
            if text:
                pending = self._ensure_pending()
                pending["content"] += text
                if self.stream:
                    events.append(("response_chunk", text))
        elif kind in ("agent_thought_chunk", "AgentThoughtChunk"):
            text = _content_block_text(getattr(update, "content", None))
            if text:
                pending = self._ensure_pending()
                pending["reasoning_content"] = pending.get("reasoning_content", "") + text
                if self.stream:
                    events.append(("reasoning_chunk", text))
        elif kind in ("tool_call", "ToolCallStart"):
            self._tool_start(update, events)
        elif kind in ("tool_call_update", "ToolCallProgress"):
            self._tool_progress(update, events)

        self._pump(events)
        return events

    def _tool_start(self, update, events):
        tid = str(getattr(update, "tool_call_id", "") or uuid.uuid4().hex)
        raw_title = getattr(update, "title", None) or getattr(update, "kind", None) or "tool"
        name = display_name(str(raw_title))
        raw_input = getattr(update, "raw_input", None)
        args = json.dumps(raw_input if raw_input is not None else {}, default=str)

        pending = self._ensure_pending()
        pending.setdefault("tool_calls", []).append({
            "id": tid,
            "type": "function",
            "function": {"name": name, "arguments": args},
        })
        if tid not in self._calls:
            self._order.append(tid)
        self._calls[tid] = (name, args)

        status = getattr(update, "status", None)
        if status in ("completed", "failed", "cancelled"):
            self._record_tool_result(tid, update, status)

    def _tool_progress(self, update, events):
        tid = str(getattr(update, "tool_call_id", "") or "")
        if not tid:
            return
        if tid not in self._calls:
            self._tool_start(update, events)
            return
        name, args = self._calls[tid]
        raw_title = getattr(update, "title", None)
        if raw_title:
            name = display_name(str(raw_title))
        raw_input = getattr(update, "raw_input", None)
        if raw_input is not None:
            args = json.dumps(raw_input, default=str)
        self._calls[tid] = (name, args)

        status = getattr(update, "status", None)
        if status in ("completed", "failed", "cancelled"):
            self._record_tool_result(tid, update, status)

    def _record_tool_result(self, tid: str, update, status: str):
        # Persist the assistant message carrying this tool call before its tool result.
        self.flush()
        raw_output = getattr(update, "raw_output", None)
        if raw_output is not None:
            text = raw_output if isinstance(raw_output, str) else json.dumps(raw_output, default=str)
        else:
            text = _content_block_text(getattr(update, "content", None))
        is_error = status in ("failed", "cancelled")
        if status == "cancelled" and not text:
            text = "Cancelled."
        self.persist({"role": "tool", "tool_call_id": tid, "content": text})
        self._results[tid] = (text, is_error)

    def flush(self, events: Optional[List[tuple]] = None):
        """Persist the assistant message being assembled, if any."""
        pending = self._pending
        self._pending = None
        if pending is None:
            return
        if not self.stream and events is not None:
            if pending.get("reasoning_content"):
                events.append(("reasoning", pending["reasoning_content"]))
            if pending.get("content", "").strip():
                events.append(("response", pending["content"]))
        if pending["content"] or pending.get("tool_calls") or pending.get("reasoning_content"):
            self.persist(pending)

    def _pump(self, events: List[tuple]):
        while self._order:
            head = self._order[0]
            name, args = self._calls[head]
            if self._announced != head:
                events.append(("tool_call", name, args))
                self._announced = head
            if head not in self._results:
                return
            text, is_error = self._results.pop(head)
            events.append(("tool_result", name, text, is_error))
            self._order.pop(0)
            del self._calls[head]
            self._announced = None

    def finish(self) -> List[tuple]:
        """Flush final assistant text and close any unanswered tool calls."""
        events: List[tuple] = []
        self.flush(events)
        if self._announced is not None and self._announced in self._calls:
            name, _ = self._calls[self._announced]
            events.append(("tool_result", name, "Cancelled.", True))
        for tid in self._order:
            if tid not in self._results:
                self.persist({"role": "tool", "tool_call_id": tid, "content": "Cancelled."})
        self._results = {}
        self._order = []
        self._calls = {}
        self._announced = None
        return events


# ----- History replay & session map -----------------------------------------

def history_transcript(history) -> str:
    """Render raggie history as plain text for replay into a new session."""
    lines = []
    for msg in history:
        role = msg.get("role")
        if role == "system":
            continue
        text = content_to_text(msg.get("content", "")) if msg.get("content") else ""
        if role == "tool":
            lines.append(f"[tool result]\n{text[:4000]}")
            continue
        if text:
            lines.append(f"[{role}]\n{text}")
        for call in msg.get("tool_calls") or []:
            fn = call.get("function", {})
            lines.append(f"[tool call] {fn.get('name')} {fn.get('arguments', '')[:2000]}")
    transcript = "\n\n".join(lines)
    if len(transcript) > _REPLAY_CHAR_LIMIT:
        transcript = "...(earlier conversation truncated)...\n" + transcript[-_REPLAY_CHAR_LIMIT:]
    return transcript


def _session_map_path():
    from raggie_dirs import get_raggie_dir
    return get_raggie_dir() / "antigravity_sessions.json"


def _load_session_map() -> Dict[str, Any]:
    path = _session_map_path()
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def load_session_state(raggie_session_id) -> Optional[Dict[str, Any]]:
    with _session_map_lock:
        return _load_session_map().get(str(raggie_session_id))


def save_session_state(raggie_session_id, agy_session_id: str, synced_len: int):
    with _session_map_lock:
        data = _load_session_map()
        data[str(raggie_session_id)] = {
            "antigravity_session_id": agy_session_id,
            "synced_len": synced_len,
        }
        path = _session_map_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=2))


# ----- Permissions ----------------------------------------------------------

def check_permission(tool_name: str, tool_input: Dict[str, Any], session_id, kind: str = ""):
    """Raggie's approval policy for Antigravity tool calls.

    Runs on the agent thread so terminal prompts and ACP permission handlers
    work as they do for raggie's own tools. Returns (allowed, message).
    """
    import io_backend
    from Tools import shell
    from Tools.utils import is_within_cwd, is_ignored_by_gitignore, prompt_path_permission

    if is_raggie_mcp_tool(tool_name):
        return True, ""

    clean_name = display_name(tool_name)
    if clean_name in _SHELL_TOOLS or kind == "execute":
        command = (
            tool_input.get("CommandLine")
            or tool_input.get("command")
            or tool_input.get("cmd")
            or ""
        )
        outside = [p for p in shell._extract_paths(command) if not is_within_cwd(p)]
        if not outside:
            if shell._is_read_only_command(command):
                return True, ""
            if session_id is not None and shell._command_statements_approved(command, session_id):
                return True, ""
        choice = io_backend.confirm_with_always(
            "Do you want to allow Antigravity to run:", command
        )
        if choice == io_backend.REJECT:
            reason = io_backend.ask("Reason for refusal (optional, press Enter to skip): ").strip()
            return False, f"The user refused running this command. {reason}".strip()
        if choice == io_backend.ALLOW_ALWAYS and session_id is not None:
            shell._whitelist_command_statements(command, session_id)
        return True, ""

    path = (
        tool_input.get("Path")
        or tool_input.get("TargetFile")
        or tool_input.get("AbsolutePath")
        or tool_input.get("file_path")
        or tool_input.get("path")
    )
    is_write = clean_name in _WRITE_TOOLS or kind == "edit"
    is_read = clean_name in _READ_TOOLS or kind == "read"
    if is_write or is_read:
        operation = "write" if is_write else "read"
        if not path:
            return True, ""
        if not is_within_cwd(path):
            reason = "outside the current working directory"
        elif is_write and is_ignored_by_gitignore(path):
            reason = "gitignored"
        else:
            return True, ""
        if prompt_path_permission(path, operation, reason):
            return True, ""
        return False, f"The user denied {operation} access to {path} ({reason})."

    return True, ""


# ----- Turn runner ----------------------------------------------------------

class _Control:
    def __init__(self):
        self.loop = None
        self.conn = None
        self.session_id = None


class AntigravityTurn:
    """Runs one raggie turn through ``agy acp --stdio``. Use ``run()`` as a generator."""

    def __init__(self, agent, prompt):
        self.agent = agent
        self.prompt = prompt
        self.queue: queue.Queue = queue.Queue()
        self.control = _Control()
        self._write_path = None
        self._active_session_id: Optional[str] = None

    def run(self):
        agent = self.agent
        cli_path = self._ready_cli()
        if isinstance(cli_path, tuple):
            yield cli_path
            return

        prior_len = len(agent.chat_history) - (1 if self.prompt is not None else 0)
        state = load_session_state(agent.session_id)
        resume_id = self._resumable(state, prior_len)
        prompt_text = (self.prompt or "Continue.") if resume_id else self._replay_prompt(prior_len)

        mcp_server = RaggieMcpHttpServer(self._mcp_entries(), self._dispatch_mcp_tool).start()
        translator = Translator(self._persist, bool(getattr(agent, "stream", False)))
        worker = threading.Thread(
            target=self._worker,
            args=(cli_path, resume_id, prompt_text, mcp_server),
            daemon=True,
            name=f"antigravity-{agent.session_id}",
        )
        worker.start()

        cancel_at = None
        interrupt_sent = False
        try:
            while True:
                if cancel_at is None and agent._cancelled():
                    cancel_at = time.monotonic()
                if cancel_at is not None:
                    if not interrupt_sent:
                        interrupt_sent = self._interrupt()
                    if time.monotonic() - cancel_at > _INTERRUPT_GRACE:
                        break
                try:
                    item = self.queue.get(timeout=0.1)
                except queue.Empty:
                    continue
                kind = item[0]
                if cancel_at is None and agent._cancelled():
                    cancel_at = time.monotonic()
                if kind == "call":
                    self._run_call(item[1], item[2], cancel_at is not None)
                elif kind == "update":
                    for event in translator.handle_update(item[1]):
                        self._track_file_writes(event)
                        yield event
                elif kind == "fail":
                    if cancel_at is None:
                        yield ("error", f"Antigravity failed: {item[1]}")
                elif kind == "end":
                    break
        finally:
            if worker.is_alive() and not interrupt_sent:
                self._interrupt()
            self._drain()
            mcp_server.close()

        yield from translator.finish()
        if self._active_session_id:
            save_session_state(agent.session_id, self._active_session_id, len(agent.chat_history))
        worker.join(timeout=2)

    @staticmethod
    def _ready_cli():
        global _verified_cli
        cli = find_cli()
        if not cli:
            return ("error", NOT_INSTALLED_MESSAGE)
        if cli == _verified_cli:
            return cli
        status = cli_status()
        if status["loggedIn"] is False:
            return ("error", status["message"])
        if status["loggedIn"]:
            _verified_cli = cli
        return cli

    @staticmethod
    def _resumable(state, prior_len) -> Optional[str]:
        if not state or state.get("synced_len") != prior_len:
            return None
        return state.get("antigravity_session_id") or None

    def _replay_prompt(self, prior_len: int) -> str:
        prompt = self.prompt or "Continue where the conversation left off."
        transcript = history_transcript(self.agent.chat_history[:prior_len])
        if not transcript:
            return prompt
        return (
            "This conversation started earlier with another session. Its "
            "transcript so far, for context:\n\n<previous_conversation>\n"
            f"{transcript}\n</previous_conversation>\n\nThe user's new message:\n\n{prompt}"
        )

    def _persist(self, msg: Dict[str, Any]):
        self.agent.chat_history.append(msg)
        save_message(self.agent.session_id, msg)

    def _interrupt(self) -> bool:
        loop, conn, sid = self.control.loop, self.control.conn, self.control.session_id
        if loop is None or conn is None or not sid:
            return False
        asyncio.run_coroutine_threadsafe(conn.cancel(session_id=sid), loop)
        return True

    @staticmethod
    def _run_call(fn, future, cancelled: bool):
        if cancelled:
            future.set_exception(RuntimeError("The turn was cancelled."))
            return
        try:
            future.set_result(fn())
        except BaseException as err:
            future.set_exception(err)

    def _drain(self):
        while True:
            try:
                item = self.queue.get_nowait()
            except queue.Empty:
                return
            if item[0] == "call":
                self._run_call(item[1], item[2], True)

    def _call_on_agent_thread_sync(self, fn):
        future = concurrent.futures.Future()
        self.queue.put(("call", fn, future))
        return future.result()

    def _call_on_agent_thread_async(self, fn):
        future = concurrent.futures.Future()
        self.queue.put(("call", fn, future))
        return asyncio.wrap_future(future)

    def _track_file_writes(self, event):
        if event[0] == "tool_call":
            self._write_path = None
            if display_name(event[1]) in _WRITE_TOOLS:
                try:
                    args = json.loads(event[2])
                except ValueError:
                    args = {}
                self._write_path = (
                    args.get("Path") or args.get("TargetFile") or args.get("file_path")
                )
            return
        if event[0] != "tool_result" or display_name(event[1]) not in _WRITE_TOOLS:
            return
        path, self._write_path = self._write_path, None
        if not path or event[3]:
            return
        from Tools.utils import auto_record_change, reindex_after_change

        auto_record_change(
            self.agent.session_id, path, "file_edit", f"Antigravity {event[1]}: {path}"
        )
        reindex_after_change(getattr(self.agent, "code_indexer", None))

    # ----- System prompt & MCP tools ----------------------------------------

    def _raggie_entries(self):
        agent = self.agent
        role = agent.roles[agent.agent_role]
        return exposed_raggie_tools(
            role.get("tools", []), agent.tools, bool(getattr(agent, "indexing_enabled", True))
        )

    def _mcp_entries(self):
        import mcp_client

        entries = list(self._raggie_entries())
        entries.extend(mcp_client.get_api_schemas())
        return entries

    def _system_prompt(self) -> str:
        base = (getattr(self.agent, "system_prompt", "") or "").strip()
        note = self._tools_note()
        return f"{base}\n\n{note}" if base else note

    def _tools_note(self) -> str:
        agent = self.agent
        entries = self._raggie_entries()
        names = [e.get("function", {}).get("name") for e in entries]
        names = [n for n in names if n]
        name_set = set(names)
        lines = [
            "# Raggie Session Overrides",
            "",
            "You run inside raggie through Antigravity's tool runner. Keep your "
            "normal Antigravity engineering behavior, but use raggie's code "
            "indexer, todo list orchestration, subagents, and user-question "
            "tools as specified below. Where these tool and workflow rules "
            "conflict with general guidance elsewhere in your instructions, "
            "these rules win.",
            "",
            "## Tools in this session",
            "",
            "You have Antigravity's built-in tools (read_file, edit_file, "
            "write_file, run_command, search_web and others)"
            + (f" and raggie's tools: {', '.join(names)}." if names else "."),
        ]
        role_tools = (agent.roles.get(agent.agent_role) or {}).get("tools") or []
        swapped = [t for t in role_tools if t in BUILTIN_EQUIVALENTS and BUILTIN_EQUIVALENTS[t] != t]
        if swapped:
            lines.append(
                "These tools named in your instructions are not available here; "
                "use the built-in instead: "
                + "; ".join(f"{t} -> {BUILTIN_EQUIVALENTS[t]}" for t in swapped)
                + "."
            )
        indexer_tools = [
            n for n in ("GetFileCodeSemantics", "GetSymbolSourceCode", "WalkCallTree", "EditSymbol")
            if n in name_set
        ]
        if indexer_tools:
            lines.extend([
                "",
                "## Code Indexer Preference",
                "For supported source code files, prefer raggie's code indexer "
                f"tools ({', '.join(indexer_tools)}) over read_file and grep: "
                "start with GetFileCodeSemantics (with include_bodies=true when "
                "you need structure and code), use GetSymbolSourceCode for "
                "specific symbols, and use WalkCallTree to trace call chains.",
            ])
        if "CreateTodoList" in name_set:
            lines.extend([
                "",
                "## Todo List Orchestration (Overrides Antigravity Checklists)",
                "For complex multi-step work, use raggie's todo list "
                "orchestration tools instead of update_steps: check "
                "GetActiveTodoList first, then CreateTodoList, AddTask, "
                "GetTodoList, and ApproveTodoList before running tasks "
                "sequentially with ExecuteNextTask.",
            ])
        if "DispatchSubagent" in name_set:
            lines.extend([
                "",
                "## Subagent Orchestration",
                "Delegate work to subagents with raggie's DispatchSubagent tool "
                "(instead of invoke_subagent) so subagent runs are tracked in "
                "raggie's UI and session history.",
            ])
        if "AskUser" in name_set:
            lines.extend([
                "",
                "## Asking the User",
                "Ask the user questions with raggie's AskUser tool (instead of ask_question).",
            ])
        return "\n".join(lines)

    def _dispatch_mcp_tool(self, name: str, args: Dict[str, Any]) -> Dict[str, Any]:
        """Run a raggie tool on the agent thread and return an MCP result dict."""
        agent = self.agent
        toolcall_id = f"antigravity-{name}-{uuid.uuid4().hex[:12]}"

        def run():
            output = agent.tool_registry.call(name, args, toolcall_id, agent.session_id)
            agent._normalize_message_content(output)
            content = [{"type": "text", "text": str(output.get("content", ""))}]
            image = output.get("image_data")
            if image and image.get("base64_data"):
                content.append({
                    "type": "image",
                    "data": image["base64_data"],
                    "mimeType": image.get("mime_type", "image/png"),
                })
            return {"content": content, "isError": False}

        return self._call_on_agent_thread_sync(run)

    # ----- Worker thread (ACP client) ---------------------------------------

    def _worker(self, cli_path: str, resume_id: Optional[str], prompt_text: str, mcp_server: RaggieMcpHttpServer):
        try:
            asyncio.run(self._drive(cli_path, resume_id, prompt_text, mcp_server))
        except BaseException as err:
            self.queue.put(("fail", err))
        finally:
            self.queue.put(("end",))

    async def _drive(self, cli_path: str, resume_id: Optional[str], prompt_text: str, mcp_server: RaggieMcpHttpServer):
        import acp
        import acp.schema as schema

        turn = self
        agent = self.agent
        role = agent.roles[agent.agent_role]
        model = resolve_model(role) or ""
        effort = (role.get("reasoning_effort") or "").strip()

        class _RaggieACPClient(acp.Client):
            async def request_permission(self, options, session_id, tool_call, **kwargs):
                title = str(getattr(tool_call, "title", None) or getattr(tool_call, "kind", None) or "")
                kind = str(getattr(tool_call, "kind", None) or "")
                raw_input = getattr(tool_call, "raw_input", None) or {}
                if not isinstance(raw_input, dict):
                    raw_input = {}
                try:
                    allowed, _msg = await turn._call_on_agent_thread_async(
                        lambda: check_permission(title, raw_input, agent.session_id, kind=kind)
                    )
                except Exception:
                    allowed = False

                if allowed:
                    for opt in options or []:
                        opt_kind = str(getattr(opt, "kind", "") or "")
                        if opt_kind in ("allow_once", "allow_always"):
                            return acp.RequestPermissionResponse(
                                outcome=schema.AllowedOutcome(option_id=opt.option_id, outcome="selected")
                            )
                    if options:
                        return acp.RequestPermissionResponse(
                            outcome=schema.AllowedOutcome(option_id=options[0].option_id, outcome="selected")
                        )
                for opt in options or []:
                    opt_kind = str(getattr(opt, "kind", "") or "")
                    if opt_kind in ("reject_once", "reject_always"):
                        return acp.RequestPermissionResponse(
                            outcome=schema.AllowedOutcome(option_id=opt.option_id, outcome="selected")
                        )
                return acp.RequestPermissionResponse(
                    outcome=schema.DeniedOutcome(outcome="cancelled")
                )

            async def session_update(self, session_id, update, **kwargs):
                turn.queue.put(("update", update))

        mcp_cfg = [
            schema.HttpMcpServer(
                name=MCP_SERVER_NAME,
                url=mcp_server.url,
                headers=[schema.HttpHeader(name="Authorization", value=f"Bearer {mcp_server.token}")],
                type="http",
            )
        ]
        meta = {"antigravity": {"systemPrompt": {"append": self._system_prompt()}}}

        async with acp.spawn_agent_process(_RaggieACPClient(), cli_path, "acp", "--stdio") as (conn, _proc):
            self.control.loop = asyncio.get_running_loop()
            self.control.conn = conn
            await conn.initialize(protocol_version=acp.PROTOCOL_VERSION)

            session_resp = None
            if resume_id:
                try:
                    session_resp = await conn.load_session(
                        cwd=os.getcwd(),
                        session_id=resume_id,
                        mcp_servers=mcp_cfg,
                        field_meta=meta,
                    )
                    sid = resume_id
                except Exception:
                    session_resp = None
            if session_resp is None:
                session_resp = await conn.new_session(
                    cwd=os.getcwd(),
                    mcp_servers=mcp_cfg,
                    field_meta=meta,
                )
                sid = session_resp.session_id

            self.control.session_id = sid
            self._active_session_id = sid

            # Apply model and reasoning effort when the session exposes those config options.
            config_options = getattr(session_resp, "config_options", None) or []
            await self._apply_config_options(conn, sid, config_options, model, effort)

            await conn.prompt(
                session_id=sid,
                prompt=[acp.text_block(prompt_text)],
            )

    @staticmethod
    async def _apply_config_options(conn, sid: str, config_options, model: str, effort: str):
        for opt in config_options:
            opt_id = getattr(opt, "id", None) or ""
            category = getattr(opt, "category", None) or ""
            if model and (category == "model" or opt_id == "model"):
                try:
                    await conn.set_config_option(config_id=opt_id, session_id=sid, value=model)
                except Exception:
                    pass
            elif effort in _EFFORT_VALUES and (category == "thought_level" or "effort" in opt_id.lower()):
                try:
                    await conn.set_config_option(config_id=opt_id, session_id=sid, value=effort)
                except Exception:
                    pass
