"""Claude Code as a raggie provider (role ``"provider": "claude-code"``).

The turn is handed to the locally installed, logged-in ``claude`` CLI through
the Claude Agent SDK, so it runs on the user's own Claude subscription. Claude
Code keeps its file, shell and web built-ins (Bash, Read, Edit, Write, Glob,
Grep, WebFetch, WebSearch, ...) and runs its own agent loop. raggie adds the
tools Claude Code lacks (code index, EditSymbol, skills, ViewChanges, AskUser,
user MCP servers) through an in-process MCP server, and replaces Claude Code's
todo list and subagents with its own (``DISABLED_BUILTINS``) so they appear in
raggie's UI. raggie tools that duplicate a built-in are left out
(``CLASHING_RAGGIE_TOOLS``).

Threading: the SDK is async and runs on its own event loop in a worker
thread. Everything that touches raggie state (tool handlers, permission
prompts, the DB, the terminal) runs on the agent's own thread: the worker
posts a callable on a queue and waits for the agent thread to run it. That
keeps raggie's thread-local permission/ask handlers (ACP) and its cancel
check working unchanged.

The Claude Code conversation is resumed by session id between turns. When
raggie's history no longer matches what Claude Code saw (a message was
deleted, /undo, a provider switch), a fresh Claude Code session starts with
the earlier conversation replayed as text.
"""

import asyncio
import concurrent.futures
import json
import os
import queue
import re
import shutil
import subprocess
import threading
import time
import uuid
from typing import Any, Dict

from .chat_history_db import save_message, content_to_text
from .providers import resolve_model, resolve_subagent_model


PROVIDER = "claude-code"
MCP_SERVER_NAME = "raggie"
MCP_PREFIX = f"mcp__{MCP_SERVER_NAME}__"

# raggie tools that duplicate a Claude Code built-in, and the built-in that
# does the job instead. The built-in wins; the system prompt maps the names,
# since raggie's role prompts mention raggie's tool names.
BUILTIN_EQUIVALENTS = {
    "WholeFileContentDump": "Read",
    "ReadImage": "Read (it reads images too)",
    "ListDir": "Glob, or Bash with ls",
    "FileNameSearch": "Glob",
    "SearchAllFilesContent": "Grep",
    "Shell": "Bash",
    "TempBackgroundService": "Bash with run_in_background",
    "ShellKill": "KillShell",
    "WriteFile": "Write",
    "ReplaceText": "Edit",
    "RemoveFile": "Bash with rm",
    "WebFetch": "WebFetch",
    "WebSearch": "WebSearch",
}
CLASHING_RAGGIE_TOOLS = frozenset(BUILTIN_EQUIVALENTS)

# Built-ins turned off for raggie runs:
# - AskUserQuestion, EnterPlanMode, ExitPlanMode need Claude Code's own
#   interactive UI, which a headless run does not have. Questions go through
#   raggie's AskUser instead.
# - TodoWrite, Task and Agent are replaced by raggie's todo list tools and
#   DispatchSubagent, so plans and subagents show up in raggie's UI and history.
DISABLED_BUILTINS = [
    "AskUserQuestion", "EnterPlanMode", "ExitPlanMode",
    "TodoWrite", "Task", "Agent",
]

# Built-ins that write files; checked against raggie's path policy.
_WRITE_TOOLS = frozenset({"Edit", "MultiEdit", "Write", "NotebookEdit"})
# Built-ins that only read; Claude Code asks only when they leave the cwd.
_READ_TOOLS = frozenset({"Read", "Glob", "Grep", "LS", "NotebookRead"})

_EFFORT_VALUES = ("low", "medium", "high", "xhigh", "max")

# A role's ``permission_mode`` -> Claude Code's. "manual" keeps raggie's
# approval prompts; "auto" lets Claude Code's classifier approve or deny
# each built-in tool call (raggie's own MCP tools keep their own checks).
PERMISSION_MODES = {"manual": "default", "auto": "auto"}
DEFAULT_PERMISSION_MODE = "manual"


def permission_mode(role):
    """The role's permission mode name, "manual" unless set to a known one."""
    value = str((role or {}).get("permission_mode") or "").strip().lower()
    return value if value in PERMISSION_MODES else DEFAULT_PERMISSION_MODE

# Upper bound on replayed history (characters) when a session restarts.
_REPLAY_CHAR_LIMIT = 120_000

# How long to wait for the CLI to stop after an interrupt (seconds).
_INTERRUPT_GRACE = 15.0

_session_map_lock = threading.Lock()

SETUP_URL = "https://code.claude.com/docs/en/setup"

# The Claude Agent SDK is optional (its wheel bundles the Claude Code CLI,
# ~185 MB). Keep SDK_REQUIREMENT in sync with the "claude-code" extra in
# pyproject.toml. Updates stay inside this range so an SDK release raggie
# was not built against is never installed.
SDK_PACKAGE = "claude-agent-sdk"
SDK_REQUIREMENT = "claude-agent-sdk>=0.2.190,<0.3"
_SDK_MIN = (0, 2, 190)
_SDK_BELOW = (0, 3)          # exclusive bound on (major, minor)
_PYPI_URL = "https://pypi.org/pypi/claude-agent-sdk/json"
SDK_DOWNLOAD_HINT = "about 185 MB"

SDK_MISSING_MESSAGE = (
    "Claude Code support isn't installed. Install it from the Claude Code "
    "section of the setup page, or run: pip install \"raggiecode[claude-code]\"."
)
NOT_INSTALLED_MESSAGE = (
    "Claude Code isn't available. Install Claude Code support from the setup "
    f"page, or install the Claude Code CLI ({SETUP_URL})."
)
NOT_SIGNED_IN_MESSAGE = (
    "Claude Code is not signed in. Run `{command} auth login` in a terminal "
    "and sign in with your Claude account."
)

# Where the official installers put `claude` when it is not on PATH (e.g.
# VS Code started from a desktop launcher with a shorter PATH).
_CLI_FALLBACKS = ("~/.local/bin/claude", "~/.claude/local/claude")

# The CLI path last confirmed as signed in; later turns skip the check.
_verified_cli = None

# Install/update state, shared by every session of this process.
_install_lock = threading.Lock()
_restart_needed = False


def _parse_version(text):
    """"0.2.190" -> (0, 2, 190); None for pre-releases or anything odd."""
    parts = str(text).split(".")
    if not parts or not all(part.isdigit() for part in parts):
        return None
    return tuple(int(part) for part in parts)


def _compatible(version):
    return version is not None and version >= _SDK_MIN and version[:2] < _SDK_BELOW


def installed_sdk_version():
    """Installed claude-agent-sdk version, or "" when it isn't installed."""
    import importlib.metadata

    try:
        return importlib.metadata.version(SDK_PACKAGE)
    except importlib.metadata.PackageNotFoundError:
        return ""


def newest_compatible_version(releases):
    """Newest release in SDK_REQUIREMENT's range from PyPI's releases map."""
    best = None
    for text, files in releases.items():
        version = _parse_version(text)
        if not _compatible(version):
            continue
        # A release whose files are all yanked is not installable.
        if not files or all(f.get("yanked") for f in files):
            continue
        if best is None or version > best[0]:
            best = (version, text)
    return best[1] if best else ""


def latest_sdk_version(timeout=8):
    """Newest compatible claude-agent-sdk on PyPI, or "" when unreachable."""
    import urllib.request

    try:
        with urllib.request.urlopen(_PYPI_URL, timeout=timeout) as response:
            data = json.load(response)
    except (OSError, ValueError):
        return ""
    return newest_compatible_version(data.get("releases") or {})


def bundled_cli():
    """The Claude Code CLI shipped inside the SDK wheel, or None."""
    import importlib.util

    try:
        spec = importlib.util.find_spec("claude_agent_sdk")
    except (ImportError, ValueError):
        return None
    if spec is None or not spec.origin:
        return None
    name = "claude.exe" if os.name == "nt" else "claude"
    path = os.path.join(os.path.dirname(spec.origin), "_bundled", name)
    return path if os.path.isfile(path) else None


def system_cli():
    """The user's own Claude Code CLI, or None when it isn't installed."""
    path = shutil.which("claude")
    if path:
        return path
    for candidate in _CLI_FALLBACKS:
        candidate = os.path.expanduser(candidate)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def find_cli():
    """CLI to run: the user's own `claude` (they keep it updated), else the
    copy bundled with the SDK. None when neither exists."""
    return system_cli() or bundled_cli()


_models_lock = threading.Lock()
_models_cache: Dict[str, Any] = {"at": 0.0, "models": None}
_MODELS_TTL = 600  # seconds; the list only changes with Claude Code releases


def _normalize_models(raw):
    """Claude Code's model entries as ``{"id", "label", "description", "more"}``.

    Uses the full model id (``resolvedModel``), so "sonnet" becomes
    "claude-sonnet-5-5". Skips the "default" entry (it repeats another one)
    and duplicates. ``more`` marks the older models Claude Code tucks away:
    flagged ``overflow`` by newer CLIs; older ones list the current models
    under aliases ("opus") and the rest under full ids, so that is the
    fallback signal.
    """
    entries = [e for e in raw or [] if isinstance(e, dict)]

    def value_of(entry):
        return str(entry.get("value") or "").strip()

    has_aliases = any(
        value_of(e) and value_of(e) != "default" and not value_of(e).startswith("claude-")
        for e in entries
    )
    out, seen = [], set()
    for entry in entries:
        value = value_of(entry)
        model_id = str(entry.get("resolvedModel") or value).strip()
        if not model_id or value == "default" or model_id in seen:
            continue
        seen.add(model_id)
        out.append({
            "id": model_id,
            "label": str(entry.get("displayName") or model_id),
            "description": str(entry.get("description") or ""),
            "more": bool(entry.get("overflow")) or (has_aliases and value.startswith("claude-")),
        })
    return out


def _fetch_models(timeout):
    """Ask Claude Code which models this account can use.

    Starts the CLI and reads its initialize response; no prompt is sent, so
    this uses none of the plan's limits.
    """
    from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient

    options = ClaudeAgentOptions(
        cli_path=find_cli(),
        setting_sources=[],
        mcp_servers={},
        strict_mcp_config=True,
        env={"ANTHROPIC_API_KEY": ""},
    )

    async def fetch():
        async with ClaudeSDKClient(options=options) as client:
            info = await client.get_server_info() or {}
        return info.get("models") or []

    async def bounded():
        return await asyncio.wait_for(fetch(), timeout)

    return _normalize_models(asyncio.run(bounded()))


def builtin_models():
    """The fallback list from the provider table, in the same shape."""
    from .providers import provider_models

    return [dict(m, description="", more=False) for m in provider_models("claude-code")]


def available_models(timeout=45, refresh=False):
    """Models for the selectors: ``{"models": [...], "source", "message"}``.

    ``source`` is "claude-code" for the live list (cached for a few
    minutes), or "builtin" when the SDK is missing or Claude Code could not
    be asked, with ``message`` saying why.
    """
    with _models_lock:
        cached = _models_cache["models"]
        if cached and not refresh and time.time() - _models_cache["at"] < _MODELS_TTL:
            return {"models": cached, "source": "claude-code", "message": ""}
        try:
            import claude_agent_sdk  # noqa: F401
        except ImportError:
            return {"models": builtin_models(), "source": "builtin",
                    "message": "Install Claude Code support to see every model your plan offers."}
        try:
            models = _fetch_models(timeout)
        except Exception as err:
            message = f"Couldn't get the model list from Claude Code ({type(err).__name__})."
            return {"models": cached or builtin_models(),
                    "source": "claude-code" if cached else "builtin", "message": message}
        if not models:
            return {"models": builtin_models(), "source": "builtin",
                    "message": "Claude Code reported no models."}
        _models_cache.update(at=time.time(), models=models)
        return {"models": models, "source": "claude-code", "message": ""}


def _login_command(cli):
    """How the user can run this CLI from a terminal."""
    return "claude" if shutil.which("claude") == cli else f'"{cli}"'


def cli_status(timeout=15):
    """Whether a Claude Code CLI is available and signed in.

    Returns a dict: ``installed`` (bool), ``source`` ("system", "bundled" or
    ""), ``loggedIn`` (True, False, or None when it could not be
    determined), ``authMethod``, ``cliPath`` and ``message`` (empty when
    ready). Only called for the claude-code provider, so other providers
    never see a warning.
    """
    cli = find_cli()
    if not cli:
        return {"installed": False, "source": "", "loggedIn": False, "authMethod": "",
                "cliPath": "", "message": NOT_INSTALLED_MESSAGE}
    source = "system" if cli == system_cli() else "bundled"
    status = {"installed": True, "source": source, "loggedIn": None, "authMethod": "",
              "cliPath": cli, "message": ""}
    try:
        done = subprocess.run(
            [cli, "auth", "status"], capture_output=True, text=True, timeout=timeout,
        )
        data = json.loads(done.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        # Older CLIs without `auth status`, or a hiccup: let the turn try.
        return status
    status["loggedIn"] = bool(data.get("loggedIn"))
    status["authMethod"] = str(data.get("authMethod") or "")
    if not status["loggedIn"]:
        status["message"] = NOT_SIGNED_IN_MESSAGE.format(command=_login_command(cli))
    elif status["authMethod"] and status["authMethod"] != "claude.ai":
        status["message"] = (
            f"Claude Code is signed in with '{status['authMethod']}', not a Claude "
            "subscription, so usage is billed to that account. To use your Pro or "
            f"Max plan, run `{_login_command(cli)} auth login` and choose your "
            "Claude account."
        )
    return status


# ----- Sign-in (runs Claude Code's own `auth login`) ------------------------
#
# Raggie only starts the CLI's login and relays what it prints: the CLI opens
# claude.ai in the browser, keeps the login in ~/.claude as usual, and Raggie
# never sees the token. The web server listens on 127.0.0.1 only, so this
# always signs in the machine the person is sitting at.

LOGIN_TIMEOUT = 600  # seconds before an abandoned sign-in is stopped
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_URL = re.compile(r"https://\S+")


class _Login:
    def __init__(self):
        self.lock = threading.Lock()
        self.proc = None
        self.state = "idle"  # idle | waiting | succeeded | failed | cancelled
        self.url = ""
        self.lines = []
        self.message = ""


_login = _Login()


def login_status():
    """Where the current sign-in stands: ``{state, url, message, output}``."""
    with _login.lock:
        return {
            "state": _login.state,
            "url": _login.url,
            "message": _login.message,
            "output": "\n".join(_login.lines[-20:]),
        }


def _login_finished(proc):
    """Record how the CLI's login ended (runs on the watcher thread)."""
    global _verified_cli
    code = proc.wait()
    with _login.lock:
        if _login.proc is not proc or _login.state != "waiting":
            return  # cancelled or replaced meanwhile
        if code == 0:
            _login.state = "succeeded"
            _login.message = "Signed in to Claude Code."
            # Re-check the CLI and the plan's models with the new account.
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


def start_login(wait_for_url=5.0):
    """Start ``<cli> auth login --claudeai`` and return the sign-in status.

    Waits a few seconds for the CLI to print its sign-in link, so the first
    answer can already offer it. A second call while one is running just
    reports on it.
    """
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
                        [cli, "auth", "login", "--claudeai"],
                        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT, text=True, bufsize=1,
                    )
                except OSError as err:
                    _login.state, _login.url, _login.lines = "failed", "", []
                    _login.message = f"Couldn't start Claude Code's sign-in: {err}"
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


def submit_login_code(code):
    """Pass the code shown by the sign-in page to the waiting CLI."""
    code = (code or "").strip()
    with _login.lock:
        proc = _login.proc
        if proc is None or proc.poll() is not None or not code:
            pass
        else:
            try:
                proc.stdin.write(code + "\n")
                proc.stdin.flush()
            except OSError:
                pass
    return login_status()


def cancel_login():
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


def claude_code_status(check_updates=True):
    """Everything the setup page shows about the claude-code provider."""
    version = installed_sdk_version()
    latest = latest_sdk_version() if check_updates else ""
    update_available = bool(
        version and latest and _parse_version(latest) and _parse_version(version)
        and _parse_version(latest) > _parse_version(version)
    )
    cli = cli_status()
    # The SDK is needed even with the user's own CLI: raggie drives the CLI
    # through it.
    message = SDK_MISSING_MESSAGE if not version else ""
    return {
        "sdk": {
            "installed": bool(version),
            "version": version,
            "latest": latest,
            "updateAvailable": update_available,
            "checkedForUpdates": bool(check_updates),
            "downloadSize": SDK_DOWNLOAD_HINT,
        },
        "cli": cli,
        "restartNeeded": _restart_needed,
        "message": message or cli["message"],
    }


def install_sdk(timeout=900):
    """Install or update the SDK with pip, in the Python raggie runs on.

    Returns {"ok", "version", "previousVersion", "restartNeeded", "message",
    "output"}. Only one install runs at a time.
    """
    import importlib
    import sys

    global _restart_needed, _verified_cli
    if not _install_lock.acquire(blocking=False):
        return {"ok": False, "version": installed_sdk_version(), "previousVersion": "",
                "restartNeeded": _restart_needed, "output": "",
                "message": "An install is already running."}
    try:
        previous = installed_sdk_version()
        loaded = "claude_agent_sdk" in sys.modules
        # --no-cache-dir: pip's cached index can lag a fresh release by
        # minutes, which would make "update" a silent no-op.
        command = [sys.executable, "-m", "pip", "install", "--upgrade",
                   "--no-cache-dir", SDK_REQUIREMENT]
        try:
            done = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
            output = (done.stdout or "") + (done.stderr or "")
            code = done.returncode
        except subprocess.TimeoutExpired:
            output, code = "pip took too long and was stopped.", -1
        except OSError as err:
            output, code = str(err), -1
        importlib.invalidate_caches()
        version = installed_sdk_version()
        _verified_cli = None
        if code != 0 or not version:
            message = "Installing Claude Code support failed."
            if "externally-managed-environment" in output:
                message += (" This Python is managed by your system; install raggie in "
                            "a virtual environment, or run: pip install --user "
                            "\"raggiecode[claude-code]\".")
            elif "No module named pip" in output:
                message += " This Python has no pip; install pip and try again."
            return {"ok": False, "version": version, "previousVersion": previous,
                    "restartNeeded": _restart_needed, "message": message,
                    "output": output[-4000:]}
        if loaded and version != previous:
            # The old SDK is still imported in this process.
            _restart_needed = True
        if version == previous:
            message = f"Claude Code support is up to date ({version})."
        elif previous:
            message = f"Updated Claude Code support from {previous} to {version}."
        else:
            message = f"Installed Claude Code support ({version})."
        if _restart_needed:
            message += " Restart raggie to start using it."
        return {"ok": True, "version": version, "previousVersion": previous,
                "restartNeeded": _restart_needed, "message": message,
                "output": output[-4000:]}
    finally:
        _install_lock.release()


def display_name(tool_name):
    """Tool name shown to the user and stored in history (MCP prefix removed)."""
    if tool_name.startswith(MCP_PREFIX):
        return tool_name[len(MCP_PREFIX):]
    return tool_name


def exposed_raggie_tools(role_tools, tool_defs, indexing_enabled):
    """tools.json entries raggie adds on top of Claude Code's built-ins."""
    exposed = []
    for name in role_tools:
        if name in CLASHING_RAGGIE_TOOLS or name not in tool_defs:
            continue
        entry = tool_defs[name]
        if not indexing_enabled and entry.get("indexing", False):
            continue
        exposed.append(entry)
    return exposed


def block_text(content):
    """Flatten a tool result's content (str or content blocks) to text."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    parts = []
    for block in content:
        if not isinstance(block, dict):
            parts.append(str(block))
            continue
        kind = block.get("type")
        if kind == "text":
            parts.append(block.get("text", ""))
        elif kind == "image":
            parts.append("[image]")
        elif kind == "tool_reference":
            parts.append(f"Loaded tool: {display_name(block.get('tool_name', ''))}")
        else:
            parts.append(json.dumps(block)[:2000])
    return "\n".join(parts)


class Translator:
    """Turns SDK messages into raggie events and raggie history messages.

    Pure bookkeeping (no I/O except the ``persist`` callback), so it is unit
    tested without the CLI. Events follow raggie's tuple protocol. Tool events
    are emitted strictly as call -> result pairs, in call order, because the
    UIs track one in-flight tool call at a time while Claude Code may run
    several in parallel.
    """

    def __init__(self, persist, stream):
        self.persist = persist
        self.stream = stream
        self.session_id = None
        self.result = None
        self._pending = None          # assistant message being assembled
        self._pending_id = None       # its API message id
        self._order = []              # tool_use ids awaiting their result event
        self._calls = {}              # tool_use id -> (name, json args)
        self._results = {}            # tool_use id -> (text, is_error)
        self._announced = None        # id whose tool_call event is out
        self._limit_noted = False

    def handle(self, msg):
        """Process one SDK message; return the raggie events it produces."""
        events = []
        kind = type(msg).__name__
        sid = getattr(msg, "session_id", None)
        if sid:
            self.session_id = sid
        # Messages from inside a Task subagent: the Task call and its result
        # already show in the parent conversation.
        if getattr(msg, "parent_tool_use_id", None):
            return events

        if kind == "StreamEvent":
            self._stream_event(msg.event, events)
        elif kind == "AssistantMessage":
            self._assistant(msg, events)
        elif kind == "UserMessage":
            self.flush()
            self._user(msg)
        elif kind == "ResultMessage":
            self.flush()
            self.result = msg
            if getattr(msg, "is_error", False):
                detail = getattr(msg, "result", None) or getattr(msg, "errors", None) or ""
                events.append(("error", f"Claude Code: {msg.subtype} {detail}".strip()))
        elif kind == "RateLimitEvent":
            info = msg.rate_limit_info
            status = getattr(info, "status", "allowed")
            if status != "allowed" and not self._limit_noted:
                self._limit_noted = True
                events.append((
                    "notice",
                    f"Claude subscription rate limit: {status} "
                    f"({getattr(info, 'rate_limit_type', '')}).\n",
                ))
        self._pump(events)
        return events

    def _stream_event(self, event, events):
        if not self.stream or event.get("type") != "content_block_delta":
            return
        delta = event.get("delta", {})
        if delta.get("type") == "text_delta" and delta.get("text"):
            events.append(("response_chunk", delta["text"]))
        elif delta.get("type") == "thinking_delta" and delta.get("thinking"):
            events.append(("reasoning_chunk", delta["thinking"]))

    def _assistant(self, msg, events):
        # The SDK sends one AssistantMessage per content block; blocks that
        # share an API message id become one raggie assistant message.
        message_id = getattr(msg, "message_id", None) or getattr(msg, "uuid", None)
        if self._pending is not None and message_id != self._pending_id:
            self.flush()
        if self._pending is None:
            self._pending: Dict[str, Any] = {"role": "assistant", "content": ""}
            self._pending_id = message_id

        for block in msg.content:
            block_kind = type(block).__name__
            if block_kind == "TextBlock":
                self._pending["content"] += block.text
                if not self.stream and block.text.strip():
                    events.append(("response", block.text))
            elif block_kind == "ThinkingBlock":
                if block.thinking:
                    previous = self._pending.get("reasoning_content", "")
                    self._pending["reasoning_content"] = previous + block.thinking
                    if not self.stream:
                        events.append(("reasoning", block.thinking))
            elif block_kind in ("ToolUseBlock", "ServerToolUseBlock"):
                name = display_name(block.name)
                args = json.dumps(block.input or {})
                self._pending.setdefault("tool_calls", []).append({
                    "id": block.id,
                    "type": "function",
                    "function": {"name": name, "arguments": args},
                })
                self._order.append(block.id)
                self._calls[block.id] = (name, args)
            elif block_kind == "ServerToolResultBlock":
                tool_use_id = getattr(block, "tool_use_id", None)
                if tool_use_id in self._calls:
                    self._results[tool_use_id] = (block_text(getattr(block, "content", "")), False)

    def _user(self, msg):
        content = msg.content
        if isinstance(content, str):
            return
        for block in content:
            if type(block).__name__ != "ToolResultBlock":
                continue
            text = block_text(block.content)
            is_error = bool(block.is_error)
            self.persist({"role": "tool", "tool_call_id": block.tool_use_id, "content": text})
            if block.tool_use_id in self._calls:
                self._results[block.tool_use_id] = (text, is_error)

    def flush(self):
        """Persist the assistant message being assembled, if any."""
        pending = self._pending
        self._pending = None
        self._pending_id = None
        if pending is None:
            return
        if pending["content"] or pending.get("tool_calls") or pending.get("reasoning_content"):
            self.persist(pending)

    def _pump(self, events):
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

    def finish(self):
        """Close tool calls left open (cancelled turn); return their events.

        Each unanswered call gets a "Cancelled." result in history so the
        conversation never holds a dangling tool call.
        """
        self.flush()
        events = []
        if self._announced is not None:
            name, _ = self._calls[self._announced]
            events.append(("tool_result", name, "Cancelled.", True))
        for tool_use_id in self._order:
            if tool_use_id not in self._results:
                self.persist({"role": "tool", "tool_call_id": tool_use_id, "content": "Cancelled."})
        self._results = {}
        self._order = []
        self._calls = {}
        self._announced = None
        return events


def history_transcript(history):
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
    return get_raggie_dir() / "claude_code_sessions.json"


def _load_session_map():
    path = _session_map_path()
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def load_session_state(raggie_session_id):
    with _session_map_lock:
        return _load_session_map().get(str(raggie_session_id))


def save_session_state(raggie_session_id, claude_session_id, synced_len):
    with _session_map_lock:
        data = _load_session_map()
        data[str(raggie_session_id)] = {
            "claude_session_id": claude_session_id,
            "synced_len": synced_len,
        }
        path = _session_map_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=2))


class _Control:
    """Handles the agent thread uses to reach the SDK worker thread."""

    def __init__(self):
        self.loop = None
        self.client = None


class ClaudeCodeTurn:
    """Runs one raggie turn through Claude Code. Use ``run()`` as a generator."""

    def __init__(self, agent, prompt):
        self.agent = agent
        self.prompt = prompt
        self.queue = queue.Queue()
        self.control = _Control()
        self._write_path = None
        # Real tool_use ids of raggie tool calls, recorded by the PreToolUse
        # hook: tool name -> [(args key, tool_use id)], oldest first.
        self._tool_use_ids = {}

    # ----- agent-thread side -----------------------------------------------

    def run(self):
        agent = self.agent
        try:
            import claude_agent_sdk  # noqa: F401
        except ImportError:
            yield ("error", SDK_MISSING_MESSAGE)
            return
        cli_path = self._ready_cli()
        if isinstance(cli_path, tuple):
            yield cli_path
            return

        # History before this turn's prompt (the prompt is already appended).
        prior_len = len(agent.chat_history) - (1 if self.prompt is not None else 0)
        state = load_session_state(agent.session_id)
        resume_id = self._resumable(state, prior_len)
        if resume_id:
            claude_session_id = resume_id
            prompt_text = self.prompt or "Continue."
        else:
            claude_session_id = str(uuid.uuid4())
            prompt_text = self._replay_prompt(prior_len)

        options = self._options(cli_path, resume_id, claude_session_id)
        translator = Translator(self._persist, bool(getattr(agent, "stream", False)))
        worker = threading.Thread(
            target=self._worker, args=(options, prompt_text), daemon=True,
            name=f"claude-code-{agent.session_id}",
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
                # A cancel may land while waiting on the queue: never start a
                # tool after it.
                if cancel_at is None and agent._cancelled():
                    cancel_at = time.monotonic()
                if kind == "call":
                    self._run_call(item[1], item[2], cancel_at is not None)
                elif kind == "msg":
                    for event in translator.handle(item[1]):
                        # The CLI reports an interrupt as a failed turn.
                        if cancel_at is not None and event[0] == "error":
                            continue
                        self._track_file_writes(event)
                        yield event
                elif kind == "fail":
                    if cancel_at is None:
                        yield ("error", f"Claude Code failed: {item[1]}")
                elif kind == "end":
                    break
        finally:
            if worker.is_alive() and not interrupt_sent:
                self._interrupt()
            self._drain()

        yield from translator.finish()
        if translator.session_id:
            claude_session_id = translator.session_id
        save_session_state(agent.session_id, claude_session_id, len(agent.chat_history))
        worker.join(timeout=2)

    def _track_file_writes(self, event):
        """Do for Claude Code's Edit/Write what raggie's own write tools do:
        record the change and refresh the code index, so the index tools
        see the new code within the same turn."""
        if event[0] == "tool_call":
            self._write_path = None
            if event[1] in _WRITE_TOOLS:
                try:
                    args = json.loads(event[2])
                except ValueError:
                    args = {}
                self._write_path = args.get("file_path") or args.get("notebook_path")
            return
        if event[0] != "tool_result" or event[1] not in _WRITE_TOOLS:
            return
        path, self._write_path = getattr(self, "_write_path", None), None
        if not path or event[3]:
            return
        from Tools.utils import auto_record_change, reindex_after_change

        auto_record_change(self.agent.session_id, path, "file_edit",
                           f"Claude Code {event[1]}: {path}")
        reindex_after_change(getattr(self.agent, "code_indexer", None))

    @staticmethod
    def _run_call(fn, future, cancelled):
        """Run a callable the SDK thread posted, handing back its result."""
        if cancelled:
            future.set_exception(RuntimeError("The turn was cancelled."))
            return
        try:
            future.set_result(fn())
        except BaseException as err:  # re-raised on the SDK thread
            future.set_exception(err)

    def _drain(self):
        """Fail calls still queued so the SDK thread never waits forever."""
        while True:
            try:
                item = self.queue.get_nowait()
            except queue.Empty:
                return
            if item[0] == "call":
                self._run_call(item[1], item[2], True)

    @staticmethod
    def _ready_cli():
        """CLI path once Claude Code is installed and signed in, else an
        ("error", message) event. A signed-in CLI is checked only once per
        process, so turns don't pay for `claude auth status` every time."""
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

    def _resumable(self, state, prior_len):
        if not state or state.get("synced_len") != prior_len:
            return None
        claude_session_id = state.get("claude_session_id")
        if not claude_session_id:
            return None
        from claude_agent_sdk import get_session_info
        try:
            info = get_session_info(claude_session_id, directory=os.getcwd())
        except Exception:
            info = None
        return claude_session_id if info is not None else None

    def _replay_prompt(self, prior_len):
        prompt = self.prompt or "Continue where the conversation left off."
        transcript = history_transcript(self.agent.chat_history[:prior_len])
        if not transcript:
            return prompt
        return (
            "This conversation started earlier with another session. Its "
            "transcript so far, for context:\n\n<previous_conversation>\n"
            f"{transcript}\n</previous_conversation>\n\nThe user's new message:\n\n{prompt}"
        )

    def _persist(self, msg):
        self.agent.chat_history.append(msg)
        save_message(self.agent.session_id, msg)

    def _interrupt(self):
        """Ask the CLI to stop; False while the client is not up yet."""
        loop, client = self.control.loop, self.control.client
        if loop is None or client is None:
            return False
        asyncio.run_coroutine_threadsafe(client.interrupt(), loop)
        return True

    def _call_on_agent_thread(self, fn):
        future = concurrent.futures.Future()
        self.queue.put(("call", fn, future))
        return asyncio.wrap_future(future)

    # ----- SDK options --------------------------------------------------------

    def _options(self, cli_path, resume_id, claude_session_id):
        from claude_agent_sdk import ClaudeAgentOptions, HookMatcher

        agent = self.agent
        role = agent.roles[agent.agent_role]
        model = resolve_model(role) or None
        effort = (role.get("reasoning_effort") or "").strip()
        # Keep the subscription login: an API key in the environment would
        # make the CLI bill the API instead.
        env = {
            "ANTHROPIC_API_KEY": "",
            # Load raggie's tool schemas upfront. Deferred (ToolSearch) loading
            # made the model guess arguments for tools it had not looked up.
            "ENABLE_TOOL_SEARCH": "false",
        }
        # Every Task subagent runs on this model, whatever the main model is.
        # FORCE also covers built-in agents that pick their own model
        # (Explore would otherwise stay on Haiku).
        subagent_model = resolve_subagent_model(role)
        if subagent_model:
            env["CLAUDE_CODE_SUBAGENT_MODEL"] = subagent_model
            env["CLAUDE_CODE_SUBAGENT_MODEL_FORCE"] = "1"
        kwargs: Dict[str, Any] = dict(
            cli_path=cli_path,
            cwd=os.getcwd(),
            model=model,
            # Keep Claude Code's preset system prompt and append raggie's role
            # prompt (plus tools note) so the agent gets both.
            system_prompt={
                "type": "preset",
                "preset": "claude_code",
                "append": self._system_prompt(),
            },
            mcp_servers={MCP_SERVER_NAME: self._mcp_server()},
            strict_mcp_config=True,
            # raggie supplies project context (AGENTS.md, skills) itself; this
            # also keeps the user's Claude Code hooks and permission rules out.
            setting_sources=[],
            disallowed_tools=list(DISABLED_BUILTINS),
            permission_mode=PERMISSION_MODES[permission_mode(role)],
            can_use_tool=self._can_use_tool,
            hooks={"PreToolUse": [HookMatcher(
                matcher=f"{MCP_PREFIX}.*", hooks=[self._record_tool_use_id],
            )]},
            include_partial_messages=bool(getattr(agent, "stream", False)),
            env=env,
        )
        if effort in _EFFORT_VALUES:
            kwargs["effort"] = effort
        if resume_id:
            kwargs["resume"] = resume_id
        else:
            kwargs["session_id"] = claude_session_id
        return ClaudeAgentOptions(**kwargs)

    def _system_prompt(self):
        """Raggie's role prompt, plus a note on this session's tools.

        ``agent.system_prompt`` already holds the role's prompt file, the
        date, working directory and host, skills and AGENTS.md.
        """
        base = (getattr(self.agent, "system_prompt", "") or "").strip()
        note = self._tools_note()
        return f"{base}\n\n{note}" if base else note

    def _tools_note(self):
        agent = self.agent
        entries = self._raggie_entries()
        names = [e.get("function", {}).get("name") for e in entries]
        names = [n for n in names if n]
        name_set = set(names)
        lines = [
            "# Raggie Session Overrides",
            "",
            "You run inside raggie through Claude Code's tool runner. Keep your "
            "normal Claude Code engineering behavior, but use raggie's code "
            "indexer, todo list orchestration, subagents, and user-question "
            "tools as specified below. Where these tool and workflow rules "
            "conflict with general guidance elsewhere in your instructions, "
            "these rules win.",
            "",
            "## Tools in this session",
            "",
            "You have Claude Code's built-in tools (Read, Edit, Write, Bash, "
            "Glob, Grep, WebFetch, WebSearch and others)"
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
                f"tools ({', '.join(indexer_tools)}) over Read and Grep: start "
                "with GetFileCodeSemantics (with include_bodies=true when you "
                "need structure and code), use GetSymbolSourceCode for specific "
                "symbols, and use WalkCallTree to trace call chains. Use Read, "
                "Glob, and Grep for non-code files (configs, docs, markdown, "
                "JSON, YAML), unsupported languages, or exact text searches.",
            ])

        if "CreateTodoList" in name_set:
            lines.extend([
                "",
                "## Todo List Orchestration (Overrides Claude Code Planning/Todos)",
                "Claude Code's built-in TodoWrite and plan mode are disabled in "
                "this session. For complex multi-step work, use raggie's todo "
                "list orchestration tools instead: check GetActiveTodoList first, "
                "then CreateTodoList, AddTask, GetTodoList, and ApproveTodoList "
                "before running tasks sequentially with ExecuteNextTask (and "
                "MarkTaskComplete / MarkTaskFailed / MarkTaskCancelled as needed).",
            ])

        if "DispatchSubagent" in name_set:
            lines.extend([
                "",
                "## Subagent Orchestration (Overrides Claude Code Task/Agent)",
                "Claude Code's built-in Task and Agent tools are disabled in this "
                "session. Delegate work to subagents with DispatchSubagent so "
                "subagent runs are tracked in raggie's UI and session history.",
            ])

        if "AskUser" in name_set:
            lines.extend([
                "",
                "## Asking the User",
                "Claude Code's built-in AskUserQuestion is disabled in this "
                "session. Ask the user questions with AskUser.",
            ])

        return "\n".join(lines)

    def _raggie_entries(self):
        """tools.json entries of this role that are exposed over MCP."""
        agent = self.agent
        role = agent.roles[agent.agent_role]
        return exposed_raggie_tools(
            role.get("tools", []), agent.tools, bool(getattr(agent, "indexing_enabled", True))
        )

    def _mcp_server(self):
        from claude_agent_sdk import SdkMcpTool, create_sdk_mcp_server
        import mcp_client

        entries = self._raggie_entries()
        entries.extend(mcp_client.get_api_schemas())
        tools = []
        for entry in entries:
            fn = entry.get("function", {})
            name = fn.get("name")
            if not name:
                continue
            schema = fn.get("parameters") or {"type": "object", "properties": {}}
            tools.append(SdkMcpTool(name, fn.get("description", ""), schema, self._tool_handler(name)))
        return create_sdk_mcp_server(MCP_SERVER_NAME, tools=tools)

    @staticmethod
    def _args_key(args):
        try:
            return json.dumps(args or {}, sort_keys=True, default=str)
        except Exception:
            return ""

    async def _record_tool_use_id(self, hook_input, tool_use_id, context):
        """PreToolUse hook: remember the tool_use id of a raggie tool call.

        The SDK hands MCP handlers only the arguments, but raggie keys child
        (subagent) sessions and todo tasks by the toolcall id, and history
        stores the tool_use id. Using the same id for both is what lets the
        UI rebuild DispatchSubagent / ExecuteNextTask runs from history.
        """
        name = display_name(str(hook_input.get("tool_name") or ""))
        tool_use_id = tool_use_id or hook_input.get("tool_use_id")
        if name and tool_use_id:
            key = self._args_key(hook_input.get("tool_input"))
            self._tool_use_ids.setdefault(name, []).append((key, tool_use_id))
        return {}

    def _take_tool_use_id(self, name, args):
        """The recorded tool_use id for this call (same args first, else the
        oldest for the tool); a unique fallback id when none was recorded."""
        pending = self._tool_use_ids.get(name) or []
        if pending:
            key = self._args_key(args)
            index = 0
            for i, (candidate, _) in enumerate(pending):
                if candidate == key:
                    index = i
                    break
            return pending.pop(index)[1]
        return f"claude-code-{name}-{uuid.uuid4().hex[:12]}"

    def _tool_handler(self, name):
        agent = self.agent

        def run(args, toolcall_id):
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
            return {"content": content}

        async def handler(args):
            # Taken here, on the SDK loop the hook also runs on, so no lock.
            toolcall_id = self._take_tool_use_id(name, args)
            try:
                return await self._call_on_agent_thread(lambda: run(args, toolcall_id))
            except Exception as err:
                return {"content": [{"type": "text", "text": f"Error: {err}"}], "is_error": True}

        return handler

    # ----- permissions ------------------------------------------------------

    async def _can_use_tool(self, tool_name, tool_input, context):
        from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny

        try:
            allowed, message = await self._call_on_agent_thread(
                lambda: check_permission(tool_name, tool_input, self.agent.session_id)
            )
        except Exception as err:
            allowed, message = False, f"Permission check failed: {err}"
        if allowed:
            return PermissionResultAllow()
        return PermissionResultDeny(message=message or "The user denied this action.")

    # ----- worker thread ----------------------------------------------------

    def _worker(self, options, prompt_text):
        try:
            asyncio.run(self._drive(options, prompt_text))
        except BaseException as err:
            self.queue.put(("fail", err))
        finally:
            self.queue.put(("end",))

    async def _drive(self, options, prompt_text):
        from claude_agent_sdk import ClaudeSDKClient

        async with ClaudeSDKClient(options) as client:
            self.control.loop = asyncio.get_running_loop()
            self.control.client = client
            await client.query(prompt_text)
            async for msg in client.receive_response():
                self.queue.put(("msg", msg))


def check_permission(tool_name, tool_input, session_id):
    """raggie's approval policy for Claude Code tool calls.

    Runs on the agent thread so terminal prompts and ACP permission handlers
    work as they do for raggie's own tools. Returns (allowed, message).
    """
    import io_backend
    from Tools import shell
    from Tools.utils import is_within_cwd, is_ignored_by_gitignore, prompt_path_permission

    if tool_name.startswith(MCP_PREFIX):
        # raggie's own tools apply their own checks when they run.
        return True, ""

    if tool_name == "Bash":
        command = tool_input.get("command", "")
        outside = [p for p in shell._extract_paths(command) if not is_within_cwd(p)]
        if not outside:
            if shell._is_read_only_command(command):
                return True, ""
            if session_id is not None and shell._command_statements_approved(command, session_id):
                return True, ""
        choice = io_backend.confirm_with_always(
            "Do you want to allow Claude Code to run:", command
        )
        if choice == io_backend.REJECT:
            reason = io_backend.ask("Reason for refusal (optional, press Enter to skip): ").strip()
            return False, f"The user refused running this command. {reason}".strip()
        if choice == io_backend.ALLOW_ALWAYS and session_id is not None:
            shell._whitelist_command_statements(command, session_id)
        return True, ""

    path = tool_input.get("file_path") or tool_input.get("notebook_path") or tool_input.get("path")
    if tool_name in _WRITE_TOOLS or tool_name in _READ_TOOLS:
        operation = "write" if tool_name in _WRITE_TOOLS else "read"
        if not path:
            return True, ""
        if not is_within_cwd(path):
            reason = "outside the current working directory"
        elif tool_name in _WRITE_TOOLS and is_ignored_by_gitignore(path):
            reason = "gitignored"
        else:
            return True, ""
        if prompt_path_permission(path, operation, reason):
            return True, ""
        return False, f"The user denied {operation} access to {path} ({reason})."

    # Everything else (WebFetch, WebSearch, Task, TodoWrite, KillShell, ...)
    # runs without a prompt, as raggie's own equivalents do.
    return True, ""
