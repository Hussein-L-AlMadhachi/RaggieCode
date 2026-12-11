"""Optional native Codex provider, backed by the local Codex app-server."""

import asyncio
import concurrent.futures
import hashlib
import importlib
import json
import os
import queue
import subprocess
import sys
import threading
import time
import uuid
from importlib.metadata import PackageNotFoundError, version

from .antigravity import RaggieMcpHttpServer
from .chat_history_db import content_to_text, save_message
from .claude_code import history_transcript
from .providers import resolve_model

SDK_REQUIREMENT = "openai-codex>=0.177.1,<0.178"
SDK_MISSING = 'Install Codex support in Setup → Providers, or run pip install "raggiecode[codex]".'
DEFAULT_MODEL = "default"
MCP_SERVER = "raggie_tools"
_install_lock = threading.Lock()
_restart_needed = False
_login_lock = threading.Lock()
_login_state = {"state": "idle", "url": "", "code": "", "message": ""}
_login_cancel = None


def installed_sdk_version():
    try:
        return version("openai-codex")
    except PackageNotFoundError:
        return ""


def install_sdk(timeout=900):
    """Install into the interpreter running Raggie, on explicit request."""
    global _restart_needed
    if not _install_lock.acquire(blocking=False):
        return {"ok": False, "message": "A Codex SDK installation is already running.", "output": ""}
    try:
        previous = installed_sdk_version()
        try:
            result = subprocess.run(
                [sys.executable, "-m", "pip", "install", "--upgrade", SDK_REQUIREMENT],
                capture_output=True, text=True, timeout=timeout,
            )
            output = result.stdout + result.stderr
            ok = result.returncode == 0
        except subprocess.TimeoutExpired:
            output, ok = "pip took too long and was stopped.", False
        except OSError as err:
            output, ok = str(err), False
        importlib.invalidate_caches()
        installed = installed_sdk_version()
        if "openai_codex" in sys.modules and installed != previous:
            _restart_needed = True
        if not ok or not installed:
            message = "Installing Codex support failed."
            if "externally-managed-environment" in output:
                message += ' Install "raggiecode[codex]" in a virtual environment.'
            return {"ok": False, "message": message, "output": output[-4000:]}
        return {"ok": True, "message": f"Codex support is installed ({installed}).", "output": ""}
    finally:
        _install_lock.release()


def _is_chatgpt(client_account):
    return client_account.account is not None and client_account.account.root.type == "chatgpt"


async def _account_and_models():
    from openai_codex import AsyncCodex

    async with AsyncCodex() as client:
        if not _is_chatgpt(await client.account()):
            return False, [], "Sign in to Codex with your ChatGPT account."
        try:
            models = await asyncio.wait_for(client.models(), 5)
        except Exception as err:
            return True, [], f"Could not list Codex models: {err}"
        return True, [{"id": model.id, "label": model.display_name} for model in models.data], ""


def codex_status():
    installed = installed_sdk_version()
    signed_in, models, message = False, [], ""
    if not installed:
        message = SDK_MISSING
    elif _restart_needed:
        message = "Restart Raggie to use the updated Codex SDK."
    else:
        try:
            signed_in, models, message = asyncio.run(asyncio.wait_for(_account_and_models(), 15))
        except Exception as err:
            message = f"Could not check Codex: {err}"
    return {
        "version": installed, "signedIn": signed_in, "models": models,
        "message": message, "restartNeeded": _restart_needed,
    }


def login_status():
    with _login_lock:
        return dict(_login_state)


def _set_login_state(state, message="", url="", code=""):
    with _login_lock:
        _login_state.update(state=state, message=message, url=url, code=code)


def start_login():
    global _login_cancel
    if not installed_sdk_version() or _restart_needed:
        return {"state": "failed", "message": "Install Codex support and restart Raggie if prompted.",
                "url": "", "code": ""}
    with _login_lock:
        if _login_state["state"] in ("starting", "pending"):
            return dict(_login_state)
        _login_cancel = threading.Event()
        _login_state.update(state="starting", message="", url="", code="")
        threading.Thread(target=_login_worker, args=(_login_cancel,), daemon=True).start()
        return dict(_login_state)


def cancel_login():
    with _login_lock:
        if _login_state["state"] in ("starting", "pending"):
            _login_cancel.set()
        return dict(_login_state)


def _login_worker(cancel):
    try:
        state, message = asyncio.run(_device_login(cancel))
    except Exception as err:
        state, message = "failed", f"Codex sign-in failed: {err}"
    _set_login_state(state, message)


async def _device_login(cancel):
    from openai_codex import AsyncCodex

    async with AsyncCodex() as client:
        login = await asyncio.wait_for(client.login_chatgpt_device_code(), 30)
        _set_login_state("pending", url=login.verification_url, code=login.user_code)
        pending = asyncio.create_task(login.wait())
        deadline = time.monotonic() + 900
        try:
            while not cancel.is_set() and time.monotonic() < deadline:
                done, _ = await asyncio.wait({pending}, timeout=0.5)
                if done:
                    result = pending.result()
                    if result.success:
                        return "signedIn", "Signed in to Codex."
                    return "failed", result.error or "Codex sign-in failed."
            await asyncio.wait_for(login.cancel(), 5)
            if cancel.is_set():
                return "idle", ""
            return "failed", "Codex sign-in expired. Start again to get a new code."
        finally:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)


def _session_file(session_id):
    from raggie_dirs import get_raggie_dir

    key = hashlib.sha256(str(session_id).encode()).hexdigest()
    return get_raggie_dir() / "codex_sessions" / f"{key}.json"


def _history_key(history):
    digest = hashlib.sha256()
    for message in history:
        role = message.get("role")
        content = content_to_text(message.get("content", ""))
        calls = message.get("tool_calls") or []
        call_id = message.get("tool_call_id")
        if role != "system" and (content or calls or call_id):
            digest.update(json.dumps([role, content, calls, call_id], sort_keys=True).encode())
    return digest.hexdigest()


class CodexTurn:
    def __init__(self, agent, prompt):
        self.agent = agent
        self.prompt = prompt
        self.events = queue.Queue()
        self.stop = threading.Event()
        self.pending = set()
        self.lock = threading.Lock()
        self.streamed = set()

    def run(self):
        if not installed_sdk_version():
            yield ("error", SDK_MISSING)
            return
        if _restart_needed:
            yield ("error", "Restart Raggie to use the updated Codex SDK.")
            return

        history = self.agent.chat_history
        prior = history[:-1] if self.prompt is not None else history
        path = _session_file(self.agent.session_id)
        try:
            saved = json.loads(path.read_text())
        except (OSError, ValueError):
            saved = {}
        resume = saved.get("thread") if saved.get("history") == _history_key(prior) else None
        prompt = self.prompt or "Continue where the conversation left off."
        replay = history_transcript(prior)
        if replay:
            replay = f"Earlier conversation for context:\n\n{replay}\n\nNew message:\n\n{prompt}"
        else:
            replay = prompt

        tools = self.agent._get_tools(self.agent.agent_role)
        names = {entry["function"]["name"] for entry in tools if entry.get("function")}
        mcp = RaggieMcpHttpServer(tools, lambda name, args: self._queue_tool(names, name, args)).start()
        worker = threading.Thread(target=self._worker, args=(mcp, resume, prompt, replay), daemon=True)
        worker.start()
        thread_id = None
        try:
            while not self.agent._cancelled():
                try:
                    kind, value = self.events.get(timeout=0.1)
                except queue.Empty:
                    continue
                if kind == "end":
                    thread_id = value
                    break
                if kind == "tool":
                    yield from self._run_tool(*value)
                elif kind == "event":
                    yield from self._translate(value)
                elif kind == "error":
                    yield ("error", f"Codex failed: {value}")
        finally:
            with self.lock:
                self.stop.set()
                for future in self.pending:
                    future.cancel()
            mcp.close()
            worker.join(timeout=6)
        if thread_id and not self.agent._cancelled():
            temp = path.with_suffix(f".{uuid.uuid4().hex}.tmp")
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                temp.write_text(json.dumps({"thread": thread_id, "history": _history_key(history)}))
                temp.replace(path)
            except OSError:
                yield ("notice", "Could not save the Codex thread ID. Raggie will replay the chat next turn.")
            finally:
                temp.unlink(missing_ok=True)

    def _queue_tool(self, names, name, args):
        if name not in names:
            raise ValueError(f"Unknown tool: {name}")
        future = concurrent.futures.Future()
        with self.lock:
            if self.stop.is_set():
                raise RuntimeError("The turn has ended.")
            self.pending.add(future)
            self.events.put(("tool", (name, args, future)))
        try:
            return future.result()
        finally:
            with self.lock:
                self.pending.discard(future)

    def _persist(self, message):
        save_message(self.agent.session_id, message)
        self.agent.chat_history.append(message)

    def _tool_call(self, call_id, name, arguments):
        args = json.dumps(arguments)
        self._persist({"role": "assistant", "content": "", "tool_calls": [{
            "id": call_id, "type": "function", "function": {"name": name, "arguments": args},
        }]})
        return ("tool_call", name, args)

    def _tool_result(self, call_id, name, text, error=False):
        self._persist({"role": "tool", "tool_call_id": call_id, "content": text})
        return ("tool_result", name, text, error)

    def _run_tool(self, name, args, future):
        if not future.set_running_or_notify_cancel():
            return
        call_id = f"codex-{uuid.uuid4().hex}"
        text = "Cancelled."
        error = True
        content = []
        try:
            yield self._tool_call(call_id, name, args)
            if not self.agent._cancelled():
                result = self.agent.tool_registry.call(name, args, call_id, self.agent.session_id)
                self.agent._normalize_message_content(result)
                text = content_to_text(result.get("content", ""))
                error = bool(result.get("is_error"))
                image = result.get("image_data")
                if image and image.get("base64_data"):
                    content.append({"type": "image", "data": image["base64_data"],
                                    "mimeType": image.get("mime_type", "image/png")})
        except Exception as err:
            text = str(err)
        finally:
            content.insert(0, {"type": "text", "text": text})
            future.set_result({"content": content, "isError": error})
        yield self._tool_result(call_id, name, text, error)

    def _translate(self, event):
        method, payload = event.method, event.payload
        stream = self.agent.stream
        if method == "item/agentMessage/delta" and stream and payload.delta:
            self.streamed.add(payload.item_id)
            yield ("response_chunk", payload.delta)
        elif method == "item/reasoning/summaryTextDelta" and stream and payload.delta:
            self.streamed.add(payload.item_id)
            yield ("reasoning_chunk", payload.delta)
        elif method == "item/completed":
            item = payload.item.root
            if item.type == "agentMessage" and item.text:
                self._persist({"role": "assistant", "content": item.text})
                if item.id not in self.streamed:
                    yield ("response_chunk" if stream else "response", item.text)
            elif item.type == "reasoning" and item.summary:
                summary = "\n".join(item.summary)
                self._persist({"role": "assistant", "content": "", "reasoning_content": summary})
                if item.id not in self.streamed:
                    yield ("reasoning_chunk" if stream else "reasoning", summary)
            elif item.type == "commandExecution":
                call_event = self._tool_call(item.id, "Shell", {"command": item.command})
                result_event = self._tool_result(
                    item.id, "Shell", item.aggregated_output or "",
                    item.status.value != "completed" or item.exit_code not in (0, None),
                )
                yield call_event
                yield result_event

    def _worker(self, mcp, resume, prompt, replay):
        thread_id = None
        try:
            thread_id = asyncio.run(self._drive(mcp, resume, prompt, replay))
        except Exception as err:
            self.events.put(("error", str(err)))
        finally:
            self.events.put(("end", thread_id))

    async def _drive(self, mcp, resume, prompt, replay):
        from openai_codex import ApprovalMode, AsyncCodex, CodexConfig, Sandbox
        from openai_codex.errors import InvalidRequestError

        # Codex reads in its sandbox. Mutating tools run through Raggie's
        # existing permission checks and change tracking via MCP.
        config = CodexConfig(
            cwd=os.getcwd(),
            config_overrides=(
                f'mcp_servers.{MCP_SERVER}.url="{mcp.url}"',
                f'mcp_servers.{MCP_SERVER}.bearer_token_env_var="RAGGIE_CODEX_MCP_TOKEN"',
                f'mcp_servers.{MCP_SERVER}.tool_timeout_sec=86400',
                f'mcp_servers.{MCP_SERVER}.required=true',
                # Raggie handles approvals when it executes these tools.
                # A second prompt here would be rejected by deny_all.
                f'mcp_servers.{MCP_SERVER}.default_tools_approval_mode="approve"',
            ),
            env={"RAGGIE_CODEX_MCP_TOKEN": mcp.token},
        )
        role = self.agent.roles[self.agent.agent_role]
        model = resolve_model(role)
        options = {
            "model": model if model != DEFAULT_MODEL else None,
            "model_provider": "openai",
            "sandbox": Sandbox.read_only,
            "approval_mode": ApprovalMode.deny_all,
            "developer_instructions": (
                f"{self.agent.system_prompt}\n\n"
                f"Codex's built-in sandbox is read-only. For file edits, use the "
                f"`{MCP_SERVER}` MCP server's ReplaceText, EditSymbol, or WriteFile tools "
                "when available to this role. If a built-in editing tool reports a sandbox "
                "or approval error, call the appropriate Raggie tool to make the edit. "
                "Use Raggie's MCP tools for commands requiring writes, user questions, "
                "and Raggie task tracking."
            ),
        }
        effort = role.get("reasoning_effort")
        async with AsyncCodex(config) as client:
            if not _is_chatgpt(await asyncio.wait_for(client.account(), 15)):
                raise RuntimeError("Sign in to Codex with ChatGPT in Setup → Providers.")
            thread = None
            if resume and not self.stop.is_set():
                try:
                    thread = await asyncio.wait_for(client.thread_resume(resume, **options), 15)
                except InvalidRequestError as err:
                    if "no rollout found" not in str(err).lower():
                        raise
            if thread is None and not self.stop.is_set():
                thread = await asyncio.wait_for(client.thread_start(**options), 15)
                prompt = replay
            if self.stop.is_set():
                return None
            turn = await asyncio.wait_for(
                thread.turn(prompt, effort=None if effort in ("auto", "", None) else effort),
                timeout=30,
            )
            notifications = turn.stream()
            pending = asyncio.create_task(anext(notifications))
            try:
                while not self.stop.is_set():
                    done, _ = await asyncio.wait({pending}, timeout=0.1)
                    if not done:
                        continue
                    event = pending.result()
                    if event.method == "turn/completed":
                        result = event.payload.turn
                        if result.status.value == "completed":
                            return thread.id
                        if result.status.value == "failed":
                            raise RuntimeError(result.error.message if result.error else "Turn failed.")
                        return None
                    self.events.put(("event", event))
                    pending = asyncio.create_task(anext(notifications))
                await asyncio.wait_for(turn.interrupt(), 3)
                return None
            finally:
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
                await notifications.aclose()
