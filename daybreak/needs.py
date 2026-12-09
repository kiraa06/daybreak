"""The Needs-you list: what the user still owes and is owed, live through the day, with done / not mine / later.

Nothing here is stored twice. The list is read from the workstreams' open loops, today's to-dos and recent pop-ups;
what the user says about an item (and any reply drafted for it) is kept in `marks`.
"""
from __future__ import annotations

import json
import logging
import time
from datetime import date, datetime, timedelta

from . import prompts
from .claude import Claude
from .config import Config
from .db import DB
from .pipeline import DATE_RE, day_iso, day_label, loop_id, same_task

log = logging.getLogger("daybreak.needs")

NUDGE_DAYS = 3   # a pop-up that was never filed into a workstream stays on the list this long
TODO_DAYS = 3    # to-dos from the latest brief are listed if that brief is at most this old
NOT_MINE_KEEP = 40


class Needs:
    def __init__(self, cfg: Config, db: DB, claude: Claude, me_fn, brief):
        self.cfg, self.db, self.claude, self.me_fn, self.brief = cfg, db, claude, me_fn, brief

    # -- reading ---------------------------------------------------------------
    def _link(self, slug: str, loop: dict) -> tuple[str, str]:
        """Where a loop was raised: the item it names, else the latest thing in its workstream that isn't a document."""
        row = self.db.one("SELECT ref, source, url FROM items WHERE ref = ? AND url != ''", (loop.get("ref") or "",))
        row = row or self.db.one(
            "SELECT i.ref, i.source, i.url FROM items i JOIN memberships m ON m.ref = i.ref WHERE m.slug = ? AND i.url != '' "
            "AND i.source != 'drive' ORDER BY i.updated DESC LIMIT 1", (slug,))
        return (row["url"], _label(row["source"], row["ref"])) if row else ("", "")

    def _loop(self, slug: str, key: str) -> dict | None:
        ws = self.db.one("SELECT open_loops FROM workstreams WHERE slug = ?", (slug,))
        return next((l for l in json.loads((ws or {}).get("open_loops") or "[]")
                     if f"loop:{slug}:{loop_id(l.get('text', ''))}" == key), None)

    def list(self) -> dict:
        now, today = time.time(), self.cfg.now().date()
        day = today.isoformat()
        mine_of = self.brief._mine
        marks = {m["key"]: m for m in self.db.all("SELECT * FROM marks")}
        snoozed = [m for m in marks.values() if m["action"] == "later" and m["until"] > day]

        def put_off(key: str, text: str, slug: str = "") -> bool:
            # Matched by key, or by wording: the next workstream update may phrase the same loop differently, and a
            # second workstream may be tracking the same ask.
            return any(s["key"] == key or same_task(s["text"], text) for s in snoozed)

        def item(key: str, kind: str, text: str, **kw) -> dict:
            since = kw.get("since") or ""
            try:
                days = (today - date.fromisoformat(since)).days
            except ValueError:
                days = None
            try:
                draft = json.loads((marks.get(key) or {}).get("draft") or "null")
            except json.JSONDecodeError:
                draft = None
            return {"key": key, "kind": kind, "text": text, "detail": "", "who": "", "since": since, "days": days,
                    "url": "", "label": "", "slug": "", "title": "", "prompt": "", "todo": "", "done": False,
                    "draft": draft, "twins": [], **kw}

        mine: list[dict] = []
        waiting: list[dict] = []
        for ws in self.db.all("SELECT slug, title, open_loops FROM workstreams WHERE state IN ('active', 'waiting')"):
            for l in json.loads(ws["open_loops"] or "[]"):
                text = str(l.get("text", "")).strip()
                key = f"loop:{ws['slug']}:{loop_id(text)}"
                owes, owed = mine_of(l.get("who", "")), mine_of(l.get("to", ""))
                if not text or not (owes or owed) or put_off(key, text, ws["slug"]):
                    continue
                # Two workstreams often track the same ask. Show it once; acting on it settles every copy.
                twin = next((i for i in (mine if owes else waiting) if same_task(i["text"], text)), None)
                if twin:
                    twin["twins"].append([ws["slug"], key])
                    continue
                url, label = self._link(ws["slug"], l)
                base = {"since": l.get("since") or "", "slug": ws["slug"], "title": ws["title"], "url": url, "label": label}
                if owes:
                    mine.append(item(key, "loop", text, who="" if owed else str(l.get("to", "")), **base))
                else:
                    waiting.append(item(key, "loop", text, who=str(l.get("who", "")), **base))

        # To-dos from the latest brief: attached to the loop they came from, or listed on their own.
        last = self.db.one("SELECT day FROM briefs WHERE day >= ? ORDER BY day DESC LIMIT 1",
                           ((today - timedelta(days=TODO_DAYS)).isoformat(),))
        todos = self.db.all("SELECT * FROM todos WHERE day = ? AND done != 2 ORDER BY position", (last["day"],)) if last else []
        for t in todos:
            src = json.loads(t["source"] or "{}") or {}
            url = src.get("url") or ""
            own_key = f"loop:{t['slug']}:{t['loop']}" if t["slug"] and t["loop"] else f"todo:{t['id']}"
            hit = next((i for i in mine if i["key"] == own_key or [t["slug"], own_key] in i["twins"]), None) or next(
                (i for i in mine if i["kind"] == "loop" and (not t["slug"] or i["slug"] == t["slug"])
                 and same_task(i["text"], t["text"])), None)
            if t["done"]:
                if last["day"] == day:  # ticked today: stays on the list, struck off
                    mine.append(item(own_key, "todo", t["text"], done=True, todo=t["id"], slug=t["slug"], order=1000 + t["position"]))
            elif hit:
                hit.update(detail=t["detail"], prompt=t["prompt"], todo=t["id"], order=t["position"])
                if url:
                    hit.update(url=url, label=src.get("label") or hit["label"] or "Open")
            elif not put_off(f"todo:{t['id']}", t["text"], t["slug"]):
                mine.append(item(f"todo:{t['id']}", "todo", t["text"], detail=t["detail"], since=t["since"] or t["day"],
                                 slug=t["slug"], url=url, label=(src.get("label") or "Open") if url else "",
                                 prompt=t["prompt"], todo=t["id"], order=t["position"]))

        # Pop-ups from the last few days that no workstream update has had the chance to turn into a loop yet.
        for n in self.db.all("SELECT * FROM nudges WHERE kind = 'followup' AND deliver_at > ? AND deliver_at <= ? "
                             "AND dismissed_at IS NULL ORDER BY deliver_at DESC", (now - NUDGE_DAYS * 86400, now)):
            key, p = f"nudge:{n['id']}", json.loads(n["payload"] or "{}")
            if (marks.get(key) or {}).get("action") in ("done", "not_mine", "drop") or put_off(key, n["title"]):
                continue
            ref = p.get("ref") or ""
            filed = self.db.one("SELECT 1 FROM memberships m JOIN workstreams w ON w.slug = m.slug WHERE m.ref = ? "
                                "AND w.updated > ?", (ref, n["deliver_at"]))
            if filed or any(same_task(n["title"], i["text"]) for i in mine):
                continue
            ev = self.db.one("SELECT author, source FROM events WHERE ref = ? AND kind IN ('request', 'blocker', 'decision') "
                             "ORDER BY ts DESC LIMIT 1", (ref,)) or {}
            mine.append(item(key, "nudge", n["title"], detail=n["body"], who=ev.get("author", ""),
                             since=day_iso(n["deliver_at"], self.cfg.tz), url=p.get("url") or "",
                             label=_label(ev.get("source", ""), ref) if p.get("url") else "", prompt=p.get("prompt") or ""))

        # Anything else marked done today stays visible, struck off, until tomorrow.
        start = datetime.combine(today, datetime.min.time(), self.cfg.tz).timestamp()
        shown = {i["key"] for i in mine}
        for m in marks.values():
            if m["action"] == "done" and m["at"] >= start and m["key"] not in shown and json.loads(m["extra"] or "{}").get("side") != "waiting":
                mine.append(item(m["key"], "done", m["text"], done=True, slug=m["slug"], order=2000))

        def rank(i: dict):
            if i["done"]:
                return (2, i.get("order", 0), "")
            return (0, i["order"], "") if "order" in i else (1, 0, _neg(i["since"]))
        mine.sort(key=rank)
        waiting.sort(key=lambda i: i["since"] or "9999")
        for i in mine:
            i.pop("order", None)
        return {"mine": mine, "waiting": waiting, "later": len(snoozed), "at": now}

    def count(self) -> int:
        return sum(1 for i in self.list()["mine"] if not i["done"])

    # -- acting ----------------------------------------------------------------
    def _save(self, key: str, **fields) -> None:
        row = self.db.one("SELECT * FROM marks WHERE key = ?", (key,)) or {
            "key": key, "action": "", "until": "", "text": "", "who": "", "slug": "", "draft": "", "extra": "{}"}
        row.update(fields, at=time.time())
        self.db.x("INSERT INTO marks(key, action, until, text, who, slug, draft, extra, at) VALUES(?,?,?,?,?,?,?,?,?) "
                  "ON CONFLICT(key) DO UPDATE SET action = excluded.action, until = excluded.until, text = excluded.text, "
                  "who = excluded.who, slug = excluded.slug, draft = excluded.draft, extra = excluded.extra, at = excluded.at",
                  [row[k] for k in ("key", "action", "until", "text", "who", "slug", "draft", "extra", "at")])

    def _next_day(self) -> str:
        day = self.cfg.now() + timedelta(days=1)
        while day.strftime("%a").lower()[:3] not in self.cfg.brief_days and (day - self.cfg.now()).days < 7:
            day += timedelta(days=1)
        return day.date().isoformat()

    def act(self, key: str, action: str, until: str = "") -> bool:
        """done / not_mine / drop (stop waiting for it) / later / undo. Returns False for an unknown item or action."""
        mark = self.db.one("SELECT * FROM marks WHERE key = ?", (key,))
        if action == "undo":
            return self._undo(key, mark)
        got = self.list()
        side = "waiting" if any(i["key"] == key for i in got["waiting"]) else "mine"
        item = next((i for i in got["mine"] + got["waiting"] if i["key"] == key and not i["done"]), None)
        if action not in ("done", "not_mine", "drop", "later") or not (item or mark):
            return False
        text, slug, who = ((item["text"], item["slug"], item["who"]) if item else (mark["text"], mark["slug"], mark["who"]))
        today = self.cfg.now().date().isoformat()
        kind, _, rest = key.partition(":")
        extra: dict = {"side": side}
        if action == "later":
            until = until if DATE_RE.match(until or "") and until > today else self._next_day()
        else:
            until = ""
            why = {"done": "marked done", "not_mine": "not mine", "drop": "dropped"}[action]
            todo_done = 1 if action == "done" else 2
            if kind == "loop" and item:
                loop = self._loop(slug, key)
                if loop:
                    self.brief._close_loop(slug, loop, why, today, key)
                for twin_slug, twin_key in item["twins"]:
                    twin = self._loop(twin_slug, twin_key)
                    if twin:
                        self.brief._close_loop(twin_slug, twin, why, today, key)
                extra["twins"] = item["twins"]
                if item["todo"]:
                    self.db.x("UPDATE todos SET done = ?, done_at = ? WHERE id = ?",
                              (todo_done, time.time() if action == "done" else 0, item["todo"]))
                    extra["todos"] = [item["todo"]]
            elif kind == "todo":
                if action == "done":
                    self.brief.mark_todo(rest, True)
                else:
                    self.db.x("UPDATE todos SET done = 2 WHERE id = ?", (rest,))
                extra["todos"] = [rest]
            elif kind == "nudge":
                self.db.x("UPDATE nudges SET dismissed_at = ? WHERE id = ?", (time.time(), rest))
            if action == "not_mine":
                kept = [n for n in self.db.get("not_mine", []) or [] if n.get("key") != key]
                self.db.put("not_mine", (kept + [{"key": key, "text": text, "who": who, "slug": slug, "at": time.time()}])[-NOT_MINE_KEEP:])
        self._save(key, action=action, until=until, text=text, who=who, slug=slug, extra=json.dumps(extra))
        return True

    def _undo(self, key: str, mark: dict | None) -> bool:
        kind, _, rest = key.partition(":")
        if not mark or not mark["action"]:
            # Ticked some other way (an older page, the to-do API): find the to-do behind the row and un-tick it.
            slug, _, loop = rest.rpartition(":")
            t = self.db.one("SELECT id FROM todos WHERE done = 1 AND (id = ? OR (slug = ? AND loop = ? AND loop != '')) "
                            "ORDER BY day DESC LIMIT 1", (rest, slug, loop))
            if t:
                self.brief.mark_todo(t["id"], False)
            return bool(t)
        extra = json.loads(mark["extra"] or "{}")
        if mark["action"] != "later":
            if kind == "todo" and mark["action"] == "done":
                self.brief.mark_todo(rest, False)
            for tid in extra.get("todos") or []:
                self.db.x("UPDATE todos SET done = 0, done_at = 0 WHERE id = ?", (tid,))
            if kind == "loop":
                for slug in {mark["slug"], *(t[0] for t in extra.get("twins") or [])}:
                    ws = self.db.one("SELECT open_loops, closed FROM workstreams WHERE slug = ?", (slug,))
                    if not ws:
                        continue
                    loops, closed = json.loads(ws["open_loops"] or "[]"), json.loads(ws["closed"] or "[]")
                    for c in [c for c in closed if c.get("todo") == key]:
                        closed.remove(c)
                        if c.get("loop"):
                            loops.append(c["loop"])
                    self.db.x("UPDATE workstreams SET open_loops = ?, closed = ? WHERE slug = ?",
                              (json.dumps(loops), json.dumps(closed), slug))
            elif kind == "nudge":
                self.db.x("UPDATE nudges SET dismissed_at = NULL WHERE id = ?", (rest,))
            self.db.put("not_mine", [n for n in self.db.get("not_mine", []) or [] if n.get("key") != key])
        if mark["draft"]:
            self.db.x("UPDATE marks SET action = '', until = '' WHERE key = ?", (key,))
        else:
            self.db.x("DELETE FROM marks WHERE key = ?", (key,))
        return True

    # -- reply drafts ----------------------------------------------------------
    async def draft(self, key: str) -> dict:
        """Write the reply (or, for something owed to the user, the follow-up) and keep it with the item."""
        got = self.list()
        item = next((i for i in got["mine"] + got["waiting"] if i["key"] == key), None)
        if not item:
            return {"error": "That item is no longer on the list."}
        owed_to_me = any(i["key"] == key for i in got["waiting"])
        loop = self._loop(item["slug"], key) if item["kind"] == "loop" else None
        refs = [loop["ref"]] if loop and str(loop.get("ref") or "").startswith("slack:") else \
            self.brief._slack_refs(item["slug"], item["url"])
        try:
            threads = await self.brief._slack_threads(refs[:2])
        except Exception as e:  # the browser went away mid-read; draft from what is on record
            log.info("draft: thread not read: %s", e)
            threads = {}
        tz = self.cfg.tz
        ws = self.db.one("SELECT title, overview FROM workstreams WHERE slug = ?", (item["slug"],)) if item["slug"] else None
        events = self.db.all(
            "SELECT e.* FROM events e JOIN memberships m ON m.ref = e.ref WHERE m.slug = ? AND e.kind != 'context' "
            "ORDER BY e.ts DESC LIMIT 8", (item["slug"],)) if item["slug"] else []
        if item["kind"] == "nudge":
            nudge = self.db.one("SELECT payload FROM nudges WHERE id = ?", (key.partition(":")[2],)) or {}
            events = self.db.all("SELECT * FROM events WHERE ref = ? ORDER BY ts DESC LIMIT 8",
                                 (json.loads(nudge.get("payload") or "{}").get("ref") or "",))
        context = ((f"{ws['title']}: {ws['overview']}\n" if ws else "") + "\n".join(
            f"- [{e['kind']}] {e['author']}→{e['target'] or '-'}: {e['text'][:300]} ({day_label(e['ts'], tz, clock=True)})"
            for e in reversed(events))) or "(nothing on record)"
        about = (f"{item['text']}" + (f" — {item['detail']}" if item["detail"] else "")
                 + (f" · {'owed by' if owed_to_me else 'asked by'} {item['who']}" if item["who"] else "")
                 + (f" · open since {item['since']}" if item["since"] else "") + (f" · {item['url']}" if item["url"] else ""))
        try:
            data = await self.claude.complete_json(
                prompts.fill(prompts.REPLY_SYSTEM, me=self.me_fn()),
                prompts.fill(prompts.REPLY, me=self.me_fn(), now=self.cfg.now().strftime("%A %-d %B %Y, %H:%M"),
                             side=f"someone owes {self.me_fn()} this" if owed_to_me else f"{self.me_fn()} owes this",
                             item=about, context=context,
                             thread="\n".join(f"{r}:\n{t}" for r, t in threads.items()) or "(could not be read)",
                             tools="Do not use tools: everything needed is above." if threads else
                             "You may make at most 3 read-only tool calls to read the email thread or ticket behind the link."),
                connectors=not threads, max_turns=9, label="reply", timeout=240)
        except Exception as e:
            log.warning("draft for %s failed: %s", key, e)
            return {"error": str(e)[:300]}
        if not isinstance(data, dict) or not str(data.get("reply") or "").strip():
            return {"error": "No draft came back. Try again."}
        draft = {"reply": str(data["reply"]).strip()[:4000], "where": str(data.get("where") or "")[:160],
                 "note": str(data.get("note") or "")[:300], "at": time.time()}
        self._save(key, text=item["text"], who=item["who"], slug=item["slug"], draft=json.dumps(draft))
        return draft


def _label(source: str, ref: str) -> str:
    if source == "slack":
        return "Open thread"
    if source == "gmail":
        return "Open email"
    name = ref.split(":", 1)[-1]
    return f"Open {name}" if source in ("atlassian", "jira") and len(name) <= 20 else "Open"


def _neg(since: str) -> tuple:
    """Sort key that puts the most recent date first and undated items last."""
    try:
        return (0, -date.fromisoformat(since).toordinal())
    except ValueError:
        return (1, 0)
