"""The week in review: what was finished, what moved and what is stuck, written once a week as a page to paste from."""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timedelta

from . import artifacts, prompts
from .claude import Claude
from .config import Config
from .db import DB
from .pipeline import AMBIENT, day_iso, day_label, same_task

log = logging.getLogger("daybreak.review")

DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
CATCH_UP = timedelta(days=3, hours=12)  # a review missed on Friday is still written on Monday, not later


class Review:
    def __init__(self, cfg: Config, db: DB, claude: Claude, me_fn, brief):
        self.cfg, self.db, self.claude, self.me_fn, self.brief = cfg, db, claude, me_fn, brief

    def due(self, now: datetime) -> datetime | None:
        """The review moment that has passed and hasn't been written for yet, if any."""
        if not self.cfg.review:
            return None
        day, (hour, minute) = self.cfg.review
        moment = now.replace(hour=hour, minute=minute, second=0, microsecond=0) - timedelta(
            days=(now.weekday() - DAYS.index(day)) % 7)
        if moment > now:
            moment -= timedelta(days=7)
        if now - moment > CATCH_UP or (self.db.get("review_last") or {}).get("due") == moment.isoformat():
            return None
        return moment

    def last(self) -> dict:
        return self.db.get("review_last") or {}

    def _by_me(self, author: str) -> bool:
        email = str((self.db.get("me") or {}).get("email") or "").lower()
        return self.brief._mine(author) or bool(email) and author.strip().lower() in (email, email.split("@")[0])

    def _material(self, since: float) -> dict[str, str]:
        tz, since_day = self.cfg.tz, day_iso(since, self.cfg.tz)
        closed, open_mine, waiting = [], [], []
        for ws in self.db.all("SELECT slug, title, state, open_loops, closed FROM workstreams"):
            for c in json.loads(ws["closed"] or "[]"):
                why = str(c.get("why") or "")
                if c.get("on", "") >= since_day and not why.startswith(("not mine", "dropped")):
                    closed.append(f"- {c['text']} — {why or 'closed'}, {c['on']} · {ws['title']}")
            if ws["state"] not in ("active", "waiting"):
                continue
            for l in json.loads(ws["open_loops"] or "[]"):
                line = f"- {l.get('text', '')} · open since {l.get('since') or 'an unknown date'} · {ws['title']}"
                if self.brief._mine(l.get("who", "")):
                    open_mine.append(line + (f" · owed to {l['to']}" if l.get("to") else ""))
                elif self.brief._mine(l.get("to", "")):
                    waiting.append(line + f" · owed by {l.get('who', '?')}")
        ticked = [f"- {t['text']} ({day_label(t['done_at'], tz)})" for t in self.db.all(
            "SELECT text, done_at FROM todos WHERE done = 1 AND done_at >= ? ORDER BY done_at", (since,))
            if not any(same_task(t["text"], c.split(" — ")[0][2:]) for c in closed)]
        log_rows = self.db.all("SELECT l.ts, l.text, w.title FROM workstream_log l JOIN workstreams w ON w.slug = l.slug "
                               "WHERE l.ts >= ? ORDER BY w.title, l.ts LIMIT 80", (since,))
        events = self.db.all(f"SELECT e.* FROM events e WHERE e.ts >= ? AND e.source != 'chat' AND NOT {AMBIENT} "
                             "ORDER BY e.ts LIMIT 400", (since,))
        mine = [f"- [{e['kind']}] →{e['target'] or '-'}: {e['text'][:220]} ({day_label(e['ts'], tz)}, {e['ref']})"
                for e in events if self._by_me(e["author"])][-50:]
        block = lambda lines: "\n".join(lines) or "(none)"  # noqa: E731
        return {"closed": block(closed), "ticked": block(ticked), "mine": block(mine), "open": block(open_mine),
                "waiting": block(waiting),
                "log": block([f"- {day_label(r['ts'], tz)} · {r['title']}: {r['text']}" for r in log_rows])}

    async def generate(self, now: datetime | None = None, due: datetime | None = None) -> str:
        """Write the review for the seven days up to now and save it as a page. Returns the page's id."""
        now = now or self.cfg.now()
        start = now - timedelta(days=7)
        data = await self.claude.complete_json(
            "You write an accurate weekly work review. Output one JSON object only.",
            prompts.fill(prompts.REVIEW, me=self.me_fn(), start=start.strftime("%A %-d %B"), end=now.strftime("%A %-d %B %Y"),
                         **self._material(start.timestamp())),
            label="review", timeout=420)
        if not isinstance(data, dict):
            raise RuntimeError("review: model returned no object")
        span = f"{start.strftime('%-d %b')} to {now.strftime('%-d %b')}"
        title = f"Week in Review, {span}"
        aid = artifacts.save(self.db, "recap", title, artifacts.render_review(
            data, "Your Week in Review", f"{span} · written {now.strftime('%A %-I:%M %p')}"), {"from": start.isoformat(), "to": now.isoformat()})
        url = artifacts.url_for(self.cfg, aid)
        self.db.add_nudge("artifact", "Your week in review is ready", str(data.get("headline") or "")[:240], {"url": url},
                          ttl=8 * 3600, dedupe=f"review:{aid}")
        # A review written by hand midweek doesn't use up Friday's.
        self.db.put("review_last", {"artifact": aid, "url": url, "title": title, "at": time.time(),
                                    "due": due.isoformat() if due else self.last().get("due", "")})
        return aid
