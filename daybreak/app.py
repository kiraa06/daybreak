"""The helper process: wires the parts together and runs the background loops."""
from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime

from . import config, osutil, prompts
from .bridge import Bridge
from .brief import Brief
from .chat import ChatManager
from .claude import Claude, SleptThrough, auth_fix, awake_for, daybreak_command, note_time, scrub_host_env, slept_since
from .db import DB
from .meetings import Meetings
from .needs import Needs
from .pipeline import Pipeline, not_mine_lines
from .review import Review
from .scheduled import Schedules
from .sensors import Sensors
from .signin import SignIn

log = logging.getLogger("daybreak")

SETTLE_SECONDS = 120  # background work waits this long after a wake, so a lid-closed "dark wake" never starts any


class App:
    def __init__(self):
        scrub_host_env()
        self.cfg = config.load()
        self.db = DB()
        self.claude = Claude(self.cfg, on_auth=self._claude_auth)
        self.bridge = Bridge(self.db)
        self.sensors = Sensors(self.cfg, self.db, self.claude, self.bridge)
        self.brief = Brief(self.cfg, self.db, self.claude, lambda: self.me, self.bridge)
        self.meetings = Meetings(self.cfg, self.db, self.claude, lambda: self.me)
        self.schedules = Schedules(self.cfg, self.db, self.claude, lambda: self.me)
        self.needs = Needs(self.cfg, self.db, self.claude, lambda: self.me, self.brief)
        self.review = Review(self.cfg, self.db, self.claude, lambda: self.me, self.brief)
        self.signin = SignIn(self._signed_in)
        self.chat = ChatManager(self)
        self.sense_lock = asyncio.Lock()
        self.brief_lock = asyncio.Lock()
        self.review_lock = asyncio.Lock()
        self.meeting_lock = asyncio.Lock()
        self.activity: dict[str, str] = {}
        self.tasks: list[asyncio.Task] = []

    def _claude_auth(self, ok: bool, message: str) -> None:
        """Track whether the Claude Code login works; when it doesn't, say so loudly (desktop + browser)."""
        prev = self.db.get("claude_auth") or {"ok": True}
        now = time.time()
        if ok:
            if not prev.get("ok", True):
                log.info("Claude sign-in works again")
                self.db.put("claude_auth", {"ok": True, "at": now})
            return
        broken_before = not prev.get("ok", True)
        state = {"ok": False, "since": prev.get("since", now) if broken_before else now, "at": now,
                 "message": message[:300], "alerted": prev.get("alerted", 0) if broken_before else 0}
        if now - state["alerted"] > 3 * 3600:  # tell the user now, then at most every 3 hours while it stays broken
            state["alerted"] = now
            log.warning("Claude sign-in failed: %s", message[:200])
            osutil.notify("Daybreak", "Claude sign-in expired", auth_fix().replace("`", ""))
            nid = self.db.add_nudge("auth", "Claude sign-in expired", "Daybreak can't read your sources until you sign in again.",
                                    {"signin": True}, ttl=3 * 3600, dedupe=f"auth:{int(now)}")
            if nid:  # the desktop notification already went out; don't send a second one from the fallback loop
                self.db.x("UPDATE nudges SET os_notified = 1 WHERE id = ?", (nid,))
        self.db.put("claude_auth", state)

    def _needs_count(self) -> int:
        try:
            return self.needs.count()
        except Exception:  # the count is a nicety; the page that asks for it must still load
            log.exception("could not count the Needs-you list")
            return 0

    def _signed_in(self, ok: bool) -> None:
        """The Sign in again button finished. On success, clear the warning so the next loop writes what was missed."""
        if ok:
            log.info("Claude sign-in renewed from the button")
            self.db.put("claude_auth", {"ok": True, "at": time.time()})
            self.db.put("brief_error", None)
            self.db.x("UPDATE nudges SET dismissed_at = ? WHERE kind = 'auth' AND dismissed_at IS NULL", (time.time(),))

    @property
    def me(self) -> str:
        return self.sensors.me

    def in_work_hours(self, now: datetime | None = None) -> bool:
        now = now or self.cfg.now()
        (sh, sm), (eh, em) = self.cfg.work_hours
        minutes = now.hour * 60 + now.minute
        return sh * 60 + sm <= minutes < eh * 60 + em

    # -- cycles ------------------------------------------------------------------
    async def sense_cycle(self, reason: str = "scheduled", hours: int | None = None) -> dict:
        if self.sense_lock.locked():
            async with self.sense_lock:  # someone else is sensing; wait for them and reuse the result
                return self.db.get("last_sense_result", {})
        async with self.sense_lock:
            run = self.db.run_start(f"sense:{reason}")
            self.activity["sense"] = "Reading your sources"
            started = time.time()
            try:
                last = self.db.get("last_sense", 0) or 0
                # The first run looks back four days so workstreams have something to grow from.
                hours = hours or (96 if not last else max(2, min(24, int((started - last) / 3600) + 2)))
                sources = await self.sensors.run_all(hours=hours)
                if time.time() - (self.db.get("last_calendar", 0) or 0) > 20 * 60:
                    await self.refresh_calendar()
                self.activity["sense"] = "Updating workstreams"
                pipe = await Pipeline(self.cfg, self.db, self.claude, self.me).run()
                await self.proactive(started)
                result = {"sources": sources, **pipe, "seconds": round(time.time() - started)}
                if slept_since(started):  # the computer slept through part of it; go again once it's awake
                    log.info("sense cycle (%s) was interrupted by sleep: %s", reason, result)
                    self.db.run_end(run, "interrupted", json.dumps(result))
                    return result
                self.db.put("last_sense", started)
                self.db.put("last_sense_result", result)
                self.db.run_end(run, "ok", json.dumps(result))
                log.info("sense cycle (%s): %s", reason, result)
                return result
            except Exception as e:
                log.exception("sense cycle failed")
                self.db.run_end(run, "failed", str(e))
                return {"error": str(e)}
            finally:
                self.activity.pop("sense", None)

    async def refresh_calendar(self) -> None:
        started = time.time()
        n = await self.sensors.calendar()
        if n < 0 and slept_since(started):
            return  # cut short by sleep, not a calendar problem; try again once awake
        self.db.put("last_calendar", time.time())
        status = self.db.get("source_status", {}) or {}
        status["calendar"] = {"ok": n >= 0, "added": max(n, 0), "at": time.time(),
                              "unavailable": bool(self.db.get("calendar_unavailable"))}
        self.db.put("source_status", status)

    async def make_brief(self, reason: str = "scheduled") -> dict | None:
        if self.brief_lock.locked():
            return None
        async with self.brief_lock:
            run = self.db.run_start(f"brief:{reason}")
            try:
                if time.time() - (self.db.get("last_sense", 0) or 0) > 20 * 60:
                    await self.sense_cycle("brief")
                elif time.time() - (self.db.get("last_calendar", 0) or 0) > 20 * 60:
                    await self.refresh_calendar()
                self.activity["brief"] = "Writing your brief"
                now = self.cfg.now()
                data = await self.brief.generate(now)
                bh, bm = self.cfg.brief_time
                ready_at = max(time.time(), now.replace(hour=bh, minute=bm, second=0).timestamp())
                self.db.add_nudge("brief", data["title"], data.get("caption", "Your brief is ready."),
                                  {"open": "newtab"}, deliver_at=ready_at, ttl=4 * 3600, dedupe=f"brief:{now.date()}")
                self.db.run_end(run, "ok")
                return data
            except SleptThrough as e:
                log.info("brief interrupted: %s", e)  # no back-off: it's written as soon as the computer is awake
                self.db.run_end(run, "interrupted", str(e))
                return None
            except Exception as e:
                log.exception("brief failed")
                self.db.run_end(run, "failed", str(e))
                self.db.put("brief_error", {"at": time.time(), "error": str(e)[:500]})
                return None
            finally:
                self.activity.pop("brief", None)

    async def proactive(self, since: float) -> None:
        """Turn the few events that really need the user into pop-ups (rate-limited, work hours only)."""
        if not self.in_work_hours():
            return
        sent_last_hour = self.db.one("SELECT COUNT(*) AS n FROM nudges WHERE kind = 'followup' AND deliver_at > ?",
                                     (time.time() - 3600,))["n"]
        cap = self.cfg.max_proactive_nudges_per_hour - sent_last_hour
        if cap <= 0:
            return
        rows = self.db.all("SELECT e.*, i.title AS item_title FROM events e LEFT JOIN items i ON i.ref = e.ref "
                           "WHERE e.created >= ? AND e.kind IN ('request','blocker','decision') AND e.source != 'chat' "
                           "ORDER BY e.ts DESC LIMIT 40", (since,))
        if not rows:
            return
        lines = "\n".join(f"- {r['id']} · [{r['kind']}] {r['author']}→{r['target'] or '-'}: {r['text'][:200]} · "
                          f"{(r['item_title'] or r['ref'])[:60]}" for r in rows)
        try:
            out = await self.claude.complete_json(
                "You decide which work events deserve an interrupting notification. Output JSON only.",
                prompts.fill(prompts.PROACTIVE_FILTER, me=self.me, cap=min(cap, 2), events=lines,
                             not_mine=not_mine_lines(self.db)),
                fast=True, label="proactive")
        except Exception as e:
            log.warning("proactive filter failed: %s", e)
            return
        by_id = {r["id"]: r for r in rows}
        for n in (out.get("nudges") or [])[:cap] if isinstance(out, dict) else []:
            ev = by_id.get(n.get("event_id"))
            if not ev:
                continue
            self.db.add_nudge("followup", str(n.get("title", "Needs you"))[:90], str(n.get("body", ev["text"]))[:240],
                              {"url": ev["url"], "prompt": n.get("prompt", ""), "ref": ev["ref"]},
                              ttl=3 * 3600, dedupe=f"followup:{ev['ref']}:{ev['kind']}")

    async def make_review(self, reason: str = "scheduled", due: datetime | None = None) -> str | None:
        if self.review_lock.locked():
            return None
        async with self.review_lock:
            run = self.db.run_start(f"review:{reason}")
            self.activity["review"] = "Writing your week in review"
            try:
                aid = await self.review.generate(due=due)
                self.db.put("review_error", None)
                self.db.run_end(run, "ok")
                return aid
            except SleptThrough as e:
                self.db.run_end(run, "interrupted", str(e))
                return None
            except Exception as e:
                log.exception("week in review failed")
                self.db.run_end(run, "failed", str(e))
                self.db.put("review_error", {"at": time.time(), "error": str(e)[:500]})
                return None
            finally:
                self.activity.pop("review", None)

    # -- loops -------------------------------------------------------------------
    async def _loop(self, name: str, every: float, fn, *, settled: bool = False) -> None:
        """Run fn every `every` seconds; with settled=True, only once the computer has been awake a while."""
        await asyncio.sleep(2)
        while True:
            try:
                if not settled or awake_for() >= SETTLE_SECONDS:
                    await fn()
            except Exception:
                log.exception("loop %s failed", name)
            await asyncio.sleep(every)

    async def _clock_tick(self) -> None:
        note_time()  # notices a wake within seconds, before any other loop starts work

    async def _sense_tick(self) -> None:
        if not self.in_work_hours() or self.brief_lock.locked():
            return
        if time.time() - (self.db.get("last_sense", 0) or 0) >= self.cfg.sense_every_minutes * 60:
            await self.sense_cycle()

    async def _brief_tick(self) -> None:
        now = self.cfg.now()
        if now.strftime("%a").lower()[:3] not in self.cfg.brief_days:
            return
        bh, bm = self.cfg.brief_time
        start_at = now.replace(hour=bh, minute=bm, second=0, microsecond=0).timestamp() - 25 * 60
        if time.time() < start_at or self.brief.get(now.date().isoformat()):
            return
        err = self.db.get("brief_error") or {}
        if time.time() - err.get("at", 0) < 15 * 60:
            return  # back off after a failure
        await self.make_brief()

    async def _review_tick(self) -> None:
        due = self.review.due(self.cfg.now())
        if not due or time.time() - ((self.db.get("review_error") or {}).get("at", 0)) < 30 * 60:
            return  # not time yet, already written, or backing off after a failure
        await self.make_review("scheduled", due)

    async def _meeting_tick(self) -> None:
        if self.meeting_lock.locked():
            return
        async with self.meeting_lock:
            now = self.cfg.now()
            if 6 <= now.hour < 22 and time.time() - (self.db.get("last_calendar", 0) or 0) > 30 * 60:
                await self.refresh_calendar()
            await self.meetings.tick()

    async def _os_notify_tick(self) -> None:
        """If no browser has the extension running, fall back to a desktop notification so pop-ups aren't lost."""
        if self.bridge.extension_online():
            return
        now = time.time()
        for n in self.db.all("SELECT * FROM nudges WHERE deliver_at <= ? AND expires_at > ? AND delivered_at IS NULL "
                             "AND dismissed_at IS NULL AND os_notified = 0", (now, now)):
            body = n["body"] if n["kind"] != "meeting" else f"Meeting {n['body']}"
            await asyncio.to_thread(osutil.notify, "Daybreak", n["title"], body)
            self.db.x("UPDATE nudges SET os_notified = 1 WHERE id = ?", (n["id"],))

    def start(self) -> None:
        self.tasks = [
            asyncio.create_task(self._loop("clock", 5, self._clock_tick)),
            asyncio.create_task(self._loop("sense", 60, self._sense_tick, settled=True)),
            asyncio.create_task(self._loop("brief", 60, self._brief_tick, settled=True)),
            asyncio.create_task(self._loop("meetings", 60, self._meeting_tick, settled=True)),
            asyncio.create_task(self._loop("schedules", 30, self.schedules.tick, settled=True)),
            asyncio.create_task(self._loop("review", 300, self._review_tick, settled=True)),
            asyncio.create_task(self._loop("os-notify", 30, self._os_notify_tick)),
            asyncio.create_task(self._loop("chat-reap", 300, self.chat.reap)),
        ]

    def state(self) -> dict:
        day = self.cfg.now().date().isoformat()
        nxt = self.meetings.upcoming(hours=12)
        return {
            "me": self.me, "day": day, "brief_ready": bool(self.brief.get(day)),
            "activity": list(self.activity.values()), "last_sense": self.db.get("last_sense", 0),
            "sources": self.db.get("source_status", {}), "extension_online": self.bridge.extension_online(),
            "next_meeting": ({k: nxt[0][k] for k in ("id", "title", "time", "start", "join_url", "prep_url")} if nxt else None),
            "workstreams": self.db.one("SELECT COUNT(*) AS n FROM workstreams WHERE state IN ('active','waiting')")["n"],
            "slack_mode": self.cfg.slack, "slack_workspace": self.cfg.slack_workspace,
            "slack_workspaces": self.db.get("slack_workspaces", []),
            "brief_time": datetime.now().replace(hour=self.cfg.brief_time[0], minute=self.cfg.brief_time[1]).strftime("%-I:%M %p"),
            "brief_error": self.db.get("brief_error"), "claude": self.claude.stats,
            "claude_auth": self.db.get("claude_auth") or {"ok": True}, "auth_fix": auth_fix(), "login_command": f"{daybreak_command()} login",
            "signin": self.signin.state(), "needs": self._needs_count(),
            "review": {**self.review.last(), "busy": "review" in self.activity, "error": self.db.get("review_error")},
        }
