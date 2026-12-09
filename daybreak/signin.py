"""Sign Daybreak in to Claude again from a button, without a terminal.

Runs the same `claude auth login` as `daybreak login`, in the background. The CLI wants to open the sign-in page itself;
a stand-in `open` on its PATH catches that link instead, so the page can open in the browser the user clicked in.
"""
from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import sys
import time
import webbrowser
from pathlib import Path

from . import config
from .claude import cli_path, finish_login

log = logging.getLogger("daybreak.signin")

LOGIN_TIMEOUT = 300  # how long the sign-in page may sit unfinished
LINK_WAIT = 10       # how long to wait for the CLI to hand over the sign-in link


class SignIn:
    def __init__(self, on_done, cli: str | None = None):
        self.on_done, self.cli = on_done, cli
        self._task: asyncio.Task | None = None
        self._state = {"running": False, "error": "", "url": "", "at": 0.0}

    def state(self) -> dict:
        return dict(self._state)

    async def wait(self) -> None:
        if self._task:
            await self._task

    def _catcher(self) -> tuple[Path, Path]:
        """A folder holding stand-ins for the commands the CLI uses to open a browser; they write the link to a file."""
        folder = config.DATA_DIR / "signin"
        folder.mkdir(parents=True, exist_ok=True)
        link = folder / "link.txt"
        link.unlink(missing_ok=True)
        for name in ("open", "xdg-open"):
            script = folder / name
            script.write_text('#!/bin/sh\nprintf \'%s\\n\' "$1" > "$DAYBREAK_SIGNIN_LINK"\n')
            script.chmod(0o755)
        return folder, link

    async def start(self, open_browser: bool = True) -> dict:
        """Begin a sign-in (or report the one already running). Returns its state, with the link to open."""
        if self._task and not self._task.done():
            return self.state()
        config.CLAUDE_DIR.mkdir(parents=True, exist_ok=True)
        folder, link = self._catcher()
        env = {**os.environ, "CLAUDE_CONFIG_DIR": str(config.CLAUDE_DIR), "DAYBREAK_SIGNIN_LINK": str(link),
               "PATH": f"{folder}{os.pathsep}{os.environ.get('PATH', '/usr/bin:/bin')}"}
        cli = self.cli or cli_path()
        self._state = {"running": True, "error": "", "url": "", "at": time.time()}
        try:
            proc = await asyncio.create_subprocess_exec(
                cli, "auth", "login", "--claudeai", env=env, stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        except OSError as e:
            self._state.update(running=False, error=f"Couldn't start the sign-in: {e}")
            return self.state()
        self._task = asyncio.create_task(self._watch(proc, cli, env))
        deadline = time.time() + LINK_WAIT
        while time.time() < deadline and not link.exists() and proc.returncode is None:
            await asyncio.sleep(0.2)
        if link.exists():
            self._state["url"] = link.read_text().strip()
            if open_browser:
                await asyncio.to_thread(_open, self._state["url"])
        return self.state()

    async def _watch(self, proc, cli: str, env: dict) -> None:
        ok, error = False, ""
        try:
            await asyncio.wait_for(proc.wait(), LOGIN_TIMEOUT)
            ok = await asyncio.to_thread(finish_login, cli, env)
            error = "" if ok else "The sign-in wasn't completed. Try again."
        except asyncio.TimeoutError:
            proc.kill()
            error = "Nobody finished the sign-in page within five minutes. Try again."
        except Exception as e:  # never leave the button stuck on "signing in"
            error = str(e)[:200]
        self._state.update(running=False, error=error)
        log.info("sign-in %s", "completed" if ok else f"did not complete: {error}")
        try:
            self.on_done(ok)
        except Exception:
            log.exception("sign-in callback failed")


def _open(url: str) -> None:
    if sys.platform == "darwin":
        subprocess.run(["/usr/bin/open", url], capture_output=True, timeout=15)
    else:
        webbrowser.open(url)
