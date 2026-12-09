"""Runs Claude through the Agent SDK on the user's Claude subscription.

Two modes:
- plain:      no tools, no settings — fast text/JSON transforms (routing, synthesis, briefs).
- connectors: loads Claude Code's user config (Daybreak's own after `daybreak login`) so the claude.ai
              connectors (Gmail, Drive, Atlassian, Calendar, Slack...) are available, with hooks and plugins
              switched off and a permission gate that only lets read-only connector tools run.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, AsyncIterator, Callable

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    PermissionResultAllow,
    PermissionResultDeny,
    ResultMessage,
    StreamEvent,
    SystemMessage,
    TextBlock,
    ToolUseBlock,
)

from . import config
from .config import Config

log = logging.getLogger("daybreak.claude")

_HOST_PREFIXES = ("ANTHROPIC_", "CLAUDE_CODE_", "CLAUDE_AGENT_SDK")
_HOST_NAMES = {"CLAUDECODE", "CLAUDE_PID", "CLAUDE_EFFORT", "CLAUDE_PREVIEW_CLASSIFIER_FLOOR",
               "__CFBundleIdentifier", "AI_AGENT", "BAGGAGE"}


def scrub_host_env() -> list[str]:
    """Drop host-injected Claude/Anthropic variables so the CLI uses the subscription login.

    The Python SDK merges os.environ into the CLI's environment, so this must edit os.environ."""
    removed = [k for k in list(os.environ)
               if k != "CLAUDE_CODE_OAUTH_TOKEN" and (k.startswith(_HOST_PREFIXES) or k in _HOST_NAMES)]
    for k in removed:
        os.environ.pop(k)
    return removed


# --- sign-in -------------------------------------------------------------------
# By default the CLI uses the same Claude Code login as your terminal. That login's refresh token rotates, and a
# background process that refreshes with a stale copy (say, one that slept through the night on a closed laptop)
# makes the server revoke the login everywhere. `daybreak login` gives Daybreak a sign-in of its own, in its own
# config folder and keychain entry, so the two can never knock each other out.

def cli_path() -> str:
    """The Claude Code CLI the SDK runs: its bundled copy, else the one on PATH."""
    import claude_agent_sdk
    bundled = Path(claude_agent_sdk.__file__).parent / "_bundled" / ("claude.exe" if sys.platform == "win32" else "claude")
    return str(bundled) if bundled.exists() else (shutil.which("claude") or "claude")


def own_login() -> bool:
    """True once `daybreak login` has signed Daybreak in on its own."""
    return (config.CLAUDE_DIR / ".signed-in").exists()


def login_env() -> dict[str, str]:
    """Extra environment for the CLI: Daybreak's own config folder, when it has its own sign-in."""
    return {"CLAUDE_CONFIG_DIR": str(config.CLAUDE_DIR)} if own_login() else {}


def finish_login(cli: str, env: dict) -> bool:
    """After `claude auth login` has run: is Daybreak signed in? If so, note it so its own sign-in is used from now on."""
    out = subprocess.run([cli, "auth", "status", "--json"], env=env, capture_output=True, text=True, timeout=60).stdout
    try:
        status = json.loads(out or "{}")
    except json.JSONDecodeError:
        status = {}
    if not status.get("loggedIn"):
        return False
    (config.CLAUDE_DIR / ".signed-in").write_text(json.dumps({"at": time.time(), "method": status.get("authMethod", "")}))
    return True


def daybreak_command() -> str:
    """How to run `daybreak` from a terminal: plain if `install` linked it onto PATH, else the full path."""
    if (Path.home() / ".local/bin/daybreak").exists():
        return "daybreak"
    return f'"{Path(sys.executable).parent / "daybreak"}"'


def auth_fix() -> str:
    return (f"Press Sign in again on the Daybreak new tab, or open Terminal and run `{daybreak_command()} login`. "
            "Daybreak picks the new sign-in up on its own.")


# --- sleep ---------------------------------------------------------------------
# A Mac with its lid closed still wakes for about 45 seconds every quarter hour ("dark wakes"). Work started then is
# cut off when it sleeps again, so background work waits until the Mac has been awake for a while, and a call that
# sleep cut short isn't blamed on the source it was reading.

_clock = {"seen": time.time(), "woke": time.time()}


def note_time() -> None:
    """Call every few seconds while running; a long gap since the last call means the computer slept."""
    now = time.time()
    if now - _clock["seen"] > 30:
        _clock["woke"] = now
    _clock["seen"] = now


def awake_for() -> float:
    """Seconds since the computer last woke up (or the helper started)."""
    note_time()
    return time.time() - _clock["woke"]


def slept_since(t: float) -> bool:
    note_time()
    return _clock["woke"] > t


class SleptThrough(RuntimeError):
    """A Claude call cut short because the computer went to sleep, not because anything is broken."""


# --- permission gate ---------------------------------------------------------

_READ_VERBS = {"search", "get", "list", "read", "fetch", "find", "lookup", "query", "download",
               "retrieve", "view", "show", "describe", "suggest", "check"}
_DRAFT_TOOLS = {"create_draft", "update_draft"}  # chat may draft email replies, never send


def _first_word(action: str) -> str:
    action = re.sub(r"([a-z])([A-Z])", r"\1_\2", action)
    return action.split("_")[0].lower()


def make_gate(*, allow_drafts: bool = False, extra_allowed: tuple[str, ...] = ()) -> Callable:
    async def gate(name: str, _input: dict, _ctx) -> PermissionResultAllow | PermissionResultDeny:
        if name in ("ToolSearch",) or name.startswith(extra_allowed or ("\0",)):
            return PermissionResultAllow()
        if name.startswith("mcp__claude_ai_"):
            action = name.split("__", 2)[-1]
            if _first_word(action) in _READ_VERBS or action.endswith(("UserInfo", "Resources")):
                return PermissionResultAllow()
            if allow_drafts and action in _DRAFT_TOOLS:
                return PermissionResultAllow()
        return PermissionResultDeny(message="Daybreak only allows read-only connector tools here.")
    return gate


def _enabled_plugins() -> list[str]:
    names: set[str] = set()
    for p in (Path.home() / ".claude/settings.json", Path.home() / ".claude/settings.local.json"):
        try:
            names |= set((json.loads(p.read_text()).get("enabledPlugins") or {}).keys())
        except Exception:
            pass
    return sorted(names)


# --- JSON helpers --------------------------------------------------------------

def parse_json(text: str) -> Any:
    """Parse a JSON object/array from model output, tolerating code fences and stray prose."""
    t = text.strip()
    t = re.sub(r"^```(?:json|jsonl)?\s*|\s*```$", "", t, flags=re.S).strip()
    try:
        return json.loads(t)
    except json.JSONDecodeError:
        pass
    starts = [i for i in (t.find("{"), t.find("[")) if i != -1]
    if starts:
        start = min(starts)
        end = max(t.rfind("}"), t.rfind("]"))
        if end > start:
            try:
                return json.loads(t[start:end + 1])
            except json.JSONDecodeError:
                pass
    raise ValueError(f"model did not return JSON: {text[:300]!r}")


def parse_jsonl(text: str) -> list[dict]:
    out = []
    for line in text.splitlines():
        line = line.strip().strip(",")
        if line.startswith("{") and line.endswith("}"):
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return out


# --- runner --------------------------------------------------------------------

# How the CLI reports that the Claude Code login can't be used (expired, revoked, logged out).
AUTH_ERROR = re.compile(r"failed to authenticate|oauth session expired|could not be refreshed|authentication_failed|"
                        r"invalid (?:authentication|bearer|api key)|please run /login|\b401\b", re.I)


# Shown when the CLI can't be asked (offline, signed out); the aliases always resolve to the latest of each family.
FALLBACK_MODELS = [
    {"value": "", "name": "Default", "description": "Your Claude Code default"},
    {"value": "opus", "name": "Opus", "description": "Latest Opus"},
    {"value": "sonnet", "name": "Sonnet", "description": "Latest Sonnet"},
    {"value": "haiku", "name": "Haiku", "description": "Latest Haiku"},
]


class Claude:
    def __init__(self, cfg: Config, *, concurrency: int = 3, on_auth: Callable[[bool, str], None] | None = None):
        self.cfg = cfg
        self.sem = asyncio.Semaphore(concurrency)
        self.plugins = _enabled_plugins()
        self.stats = {"calls": 0, "errors": 0, "seconds": 0.0}
        self.on_auth = on_auth  # told whether the login works, so the user hears about an expired sign-in

    def report_auth(self, ok: bool, message: str = "") -> None:
        if self.on_auth:
            try:
                self.on_auth(ok, message)
            except Exception:
                log.exception("auth callback failed")

    def options(self, *, system: str, connectors: bool, max_turns: int = 1, model: str | None = None,
                allow_drafts: bool = False, sdk_servers: dict | None = None, partial: bool = False,
                resume: str | None = None) -> ClaudeAgentOptions:
        model = model or self.cfg.model_default or None
        kw: dict[str, Any] = dict(system_prompt=system, max_turns=max_turns, cwd=str(Path.home()),
                                  include_partial_messages=partial, stderr=lambda line: log.debug("cli: %s", line))
        if model:
            kw["model"] = model
        if resume:
            kw["resume"] = resume
        if env := login_env():
            kw["env"] = env
        if connectors:
            extra = ("mcp__daybreak__",) if sdk_servers else ()
            kw.update(
                setting_sources=["user"],
                settings=json.dumps({"disableAllHooks": True, "enabledPlugins": {p: False for p in self.plugins}}),
                tools=["ToolSearch"],
                can_use_tool=make_gate(allow_drafts=allow_drafts, extra_allowed=extra),
                permission_mode="default",
            )
            if sdk_servers:
                kw["mcp_servers"] = sdk_servers
        else:
            kw.update(setting_sources=[], tools=[], allowed_tools=[], permission_mode="bypassPermissions")
        return ClaudeAgentOptions(**kw)

    async def list_models(self) -> list[dict]:
        """The models this Claude account can use, as the CLI reports them (cached for a few hours)."""
        cached, at = getattr(self, "_models", (None, 0.0))
        if cached and time.time() - at < 6 * 3600:
            return cached
        try:
            async def ask() -> dict:
                async with ClaudeSDKClient(options=self.options(system="", connectors=False)) as client:
                    return await client.get_server_info() or {}
            info = await within(60, ask())
            models = [{"value": "" if m.get("value") == "default" else m["value"], "name": m.get("displayName") or m["value"],
                       # API prices mean nothing on a subscription; the CLI adds them when it isn't signed in
                       "description": re.sub(r"\s*·\s*\$[\d.]+/\$[\d.]+ per Mtok", "", m.get("description", ""))}
                      for m in info.get("models") or [] if m.get("value")]
        except Exception as e:
            log.warning("couldn't list models: %s", e)
            return FALLBACK_MODELS
        self._models = (models, time.time())
        return models

    @staticmethod
    async def wait_for_connectors(client: ClaudeSDKClient, timeout: float = 15) -> dict[str, str]:
        """claude.ai connectors connect a few seconds after start; tools appear only once connected."""
        deadline = time.monotonic() + timeout
        status: dict[str, str] = {}
        while time.monotonic() < deadline:
            try:
                st = await client.get_mcp_status()
            except Exception:
                break
            servers = st.get("mcpServers", []) if isinstance(st, dict) else []
            status = {s.get("name", ""): s.get("status", "") for s in servers if s.get("name", "").startswith("claude.ai")}
            if status and "pending" not in status.values():
                break
            await asyncio.sleep(0.7)
        return status

    async def complete(self, system: str, prompt: str, *, connectors: bool = False, max_turns: int | None = None,
                       fast: bool = False, label: str = "", timeout: float = 600) -> str:
        """Run one task to completion and return the final text."""
        model = (self.cfg.model_fast if fast else "") or None
        opts = self.options(system=system, connectors=connectors,
                            max_turns=max_turns or (12 if connectors else 1), model=model)
        async with self.sem:
            t0 = time.monotonic()
            self.stats["calls"] += 1
            signals: list[str] = []
            chunks: list[str] = []
            final, is_error = None, False

            async def run() -> None:
                nonlocal final, is_error
                async with ClaudeSDKClient(options=opts) as client:
                    if connectors:
                        await self.wait_for_connectors(client)
                    await client.query(prompt)
                    async for msg in client.receive_response():
                        if isinstance(msg, SystemMessage) and msg.subtype in ("api_retry", "error", "init_error"):
                            signals.append(f"{msg.subtype}: {msg.data}")
                        elif isinstance(msg, AssistantMessage):
                            for b in msg.content:
                                if isinstance(b, TextBlock):
                                    chunks.append(b.text)
                                elif isinstance(b, ToolUseBlock):
                                    log.info("[%s] tool %s", label, b.name)
                        elif isinstance(msg, ResultMessage):
                            final = msg.result or final
                            is_error = bool(msg.is_error)

            started = time.time()
            try:
                await within(timeout, run())
            except Exception as e:
                if slept_since(started):
                    raise SleptThrough(f"Claude call '{label}' was cut short because the computer went to sleep") from e
                self.stats["errors"] += 1
                detail = f"{e} {signals[-3:]}"
                if AUTH_ERROR.search(detail):
                    self.report_auth(False, str(e))
                raise RuntimeError(f"Claude call '{label}' failed: {e}; signals={signals[-3:]}") from e
            finally:
                self.stats["seconds"] += time.monotonic() - t0
            if is_error:
                self.stats["errors"] += 1
                if AUTH_ERROR.search(final or ""):
                    self.report_auth(False, final or "")
                raise RuntimeError(f"Claude call '{label}' returned an error: {final}")
            self.report_auth(True)
            log.info("[%s] done in %.1fs", label, time.monotonic() - t0)
            return (final or "".join(chunks)).strip()

    async def complete_json(self, system: str, prompt: str, *, jsonl: bool = False, **kw) -> Any:
        text = await self.complete(system, prompt, **kw)
        try:
            return parse_jsonl(text) if jsonl else parse_json(text)
        except ValueError:
            if kw.get("connectors"):
                raise  # don't repeat tool-using work; caller treats as empty
            retry = await self.complete(system, prompt + "\n\nReturn ONLY valid JSON this time — no prose.", **kw)
            return parse_jsonl(retry) if jsonl else parse_json(retry)


async def within(seconds: float, coro) -> Any:
    """Await coro, giving up after `seconds` on the wall clock.

    asyncio's own timeouts run on a clock that stops while a Mac sleeps, so a call could sit through hours of sleep
    and then carry on with a stale sign-in. This one counts the sleep too."""
    task = asyncio.ensure_future(coro)
    deadline = time.time() + seconds
    try:
        while True:
            done, _ = await asyncio.wait({task}, timeout=min(5.0, max(0.05, deadline - time.time())))
            note_time()
            if done:
                return task.result()
            if time.time() >= deadline:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                raise TimeoutError(f"no answer within {int(seconds)}s")
    except asyncio.CancelledError:
        task.cancel()
        raise


async def stream_text(client: ClaudeSDKClient) -> AsyncIterator[dict]:
    """Yield {"type": "text"|"tool"|"done"|"error", ...} events from one response with partial messages on."""
    async for msg in client.receive_response():
        if isinstance(msg, StreamEvent):
            ev = msg.event or {}
            if ev.get("type") == "content_block_delta" and (ev.get("delta") or {}).get("type") == "text_delta":
                yield {"type": "text", "text": ev["delta"].get("text", "")}
        elif isinstance(msg, AssistantMessage):
            for b in msg.content:
                if isinstance(b, ToolUseBlock):
                    yield {"type": "tool", "name": b.name}
        elif isinstance(msg, ResultMessage):
            if msg.is_error:
                yield {"type": "error", "text": msg.result or "Claude returned an error"}
            yield {"type": "done", "session_id": msg.session_id, "result": msg.result or ""}
