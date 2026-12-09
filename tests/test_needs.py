"""Checks for the Needs-you list, "not mine" and "later", reply drafts, the week in review and one-click sign-in.

No network and no Claude: the same stand-ins as test_freshness.py, a throwaway data folder and made-up people.

    .venv/bin/python tests/test_needs.py
"""
import asyncio
import json
import logging
import stat
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_freshness import DAY, FakeBridge, FakeClaude, check, event, results, todo, workstream  # noqa: E402  (sets DAYBREAK_HOME)

from daybreak import artifacts, config  # noqa: E402
from daybreak.app import App  # noqa: E402
from daybreak.brief import Brief  # noqa: E402
from daybreak.db import DB  # noqa: E402
from daybreak.needs import Needs  # noqa: E402
from daybreak.pipeline import Pipeline, loop_id  # noqa: E402
from daybreak.review import Review  # noqa: E402
from daybreak.signin import SignIn  # noqa: E402

ME = "Ada Lovelace"


def fake_cli(folder: Path, logged_in: bool) -> str:
    """A stand-in for the Claude Code CLI: `auth login` opens a link and exits, `auth status` says who is signed in."""
    path = folder / f"claude-{'ok' if logged_in else 'no'}"
    path.write_text("#!/bin/sh\n"
                    'if [ "$2" = "login" ]; then open "https://example.test/authorize"; exit 0; fi\n'
                    f"echo '{json.dumps({'loggedIn': logged_in, 'authMethod': 'claude.ai'})}'\n")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return str(path)


async def main():
    cfg = config.load()
    db = DB()
    claude, bridge = FakeClaude(), FakeBridge()
    today = cfg.now()
    iso = lambda days_ago: (today - timedelta(days=days_ago)).date().isoformat()  # noqa: E731
    brief = Brief(cfg, db, claude, lambda: ME, bridge)
    needs = Needs(cfg, db, claude, lambda: ME, brief)

    # --- a live effort: two things I owe, one thing owed to me, one that is between other people ----------------
    thread = "https://example.slack.com/archives/C1/p111111"
    event(db, "slack:T1:C1:111.111", "slack", "request", "Can you review the cutover checklist?", 3600, url=thread,
          author="Grace Hopper", title="#billing")
    event(db, "jira:BILL-7", "atlassian", "context", "BILL-7 moved to In Progress.", 2 * 3600,
          url="https://example.atlassian.net/browse/BILL-7", title="BILL-7 Cutover")
    review_loop = {"kind": "request", "who": "me", "to": "Grace Hopper", "text": "Review the cutover checklist",
                   "since": iso(1), "ref": "slack:T1:C1:111.111"}
    invoice = {"kind": "commitment", "who": ME, "to": "Grace Hopper", "text": "Send the invoice sample", "since": iso(3)}
    owed = {"kind": "request", "who": "Grace Hopper", "to": "me", "text": "Share the ledger export", "since": iso(6)}
    owed_new = {"kind": "request", "who": "Alan Turing", "to": "me", "text": "Confirm the rollback window", "since": iso(1)}
    theirs = {"kind": "request", "who": "Grace Hopper", "to": "Alan Turing", "text": "Approve the budget line", "since": iso(2)}
    workstream(db, "billing-migration", "Billing Migration", "Moving invoices to the new ledger.",
               refs=("slack:T1:C1:111.111", "jira:BILL-7"), loops=[review_loop, invoice, owed_new, owed, theirs])
    # Something that went quiet weeks ago.
    event(db, "gmail:old", "gmail", "request", "Old ask.", 30 * DAY)
    workstream(db, "old-effort", "Old Effort", "Long finished.", state="dormant", refs=("gmail:old",),
               loops=[{"kind": "request", "who": "me", "to": "Alan Turing", "text": "Dig out the old report", "since": iso(30)}])
    db.x("INSERT INTO briefs(day, data, created) VALUES(?, '{}', ?)", (iso(0), time.time()))
    t_invoice = todo(db, iso(0), "Send Grace the invoice sample", slug="billing-migration", loop=loop_id(invoice["text"]),
                     url="https://example.atlassian.net/browse/BILL-7")
    db.x("UPDATE todos SET detail = 'She asked twice.', position = 0 WHERE id = ?", (t_invoice,))
    t_loose = todo(db, iso(0), "Book the rehearsal room")
    db.x("UPDATE todos SET position = 1 WHERE id = ?", (t_loose,))
    # Two pop-ups from today: one Daybreak hasn't filed anywhere yet, one whose workstream was updated afterwards.
    event(db, "slack:T1:C9:999.999", "slack", "request", "Can you restart the staging queue?", 1800, author="Alan Turing",
          url="https://example.slack.com/archives/C9/p999999")
    db.add_nudge("followup", "Alan needs the staging queue restarted", "He asked in #staging.",
                 {"url": "https://example.slack.com/archives/C9/p999999", "ref": "slack:T1:C9:999.999", "prompt": "Draft a reply"},
                 deliver_at=time.time() - 1200)
    db.add_nudge("followup", "Grace is waiting on the checklist review", "Asked in #billing.",
                 {"url": thread, "ref": "slack:T1:C1:111.111"}, deliver_at=time.time() - 7200)

    # --- the list -----------------------------------------------------------------------------------------------
    got = needs.list()
    mine = {i["text"]: i for i in got["mine"]}
    check("the list shows open loops I owe, with who asked and since when",
          mine.get("Review the cutover checklist", {}).get("who") == "Grace Hopper"
          and mine["Review the cutover checklist"]["since"] == iso(1) and mine["Review the cutover checklist"]["days"] == 1,
          str(sorted(mine)))
    check("a loop links to the thread it was raised in",
          mine.get("Review the cutover checklist", {}).get("url") == thread
          and mine["Review the cutover checklist"]["label"] == "Open thread")
    check("a to-do that came from a loop is shown once, with the to-do's detail and link",
          "Send the invoice sample" in mine and "Send Grace the invoice sample" not in mine
          and mine["Send the invoice sample"]["detail"] == "She asked twice."
          and mine["Send the invoice sample"]["url"].endswith("BILL-7"), str(sorted(mine)))
    check("a to-do with no loop behind it is listed too", mine.get("Book the rehearsal room", {}).get("key") == f"todo:{t_loose}")
    check("today's to-dos come first, in the brief's order",
          [i["text"] for i in got["mine"][:2]] == ["Send the invoice sample", "Book the rehearsal room"],
          str([i["text"] for i in got["mine"]]))
    check("loops in a workstream that has gone quiet are left out", "Dig out the old report" not in mine)
    check("a pop-up that hasn't been filed into a workstream is listed",
          mine.get("Alan needs the staging queue restarted", {}).get("who") == "Alan Turing")
    check("a pop-up whose workstream was updated since is not repeated", "Grace is waiting on the checklist review" not in mine)
    check("what others owe me is listed oldest first, without what they owe each other",
          [(i["text"], i["who"]) for i in got["waiting"]] == [("Share the ledger export", "Grace Hopper"),
                                                              ("Confirm the rollback window", "Alan Turing")],
          str([i["text"] for i in got["waiting"]]))
    check("the count is what I still owe", needs.count() == 4, str(needs.count()))

    # --- done, undo ---------------------------------------------------------------------------------------------
    key_invoice = mine["Send the invoice sample"]["key"]
    brief.mark_todo(t_invoice, True)  # ticked some other way, so the list has no record of it
    undone = needs.act(key_invoice, "undo")
    check("something ticked without a record can still be unticked",
          undone and db.one("SELECT done FROM todos WHERE id = ?", (t_invoice,))["done"] == 0 and needs.count() == 4)
    needs.act(key_invoice, "done")
    ws = db.one("SELECT open_loops, closed FROM workstreams WHERE slug = 'billing-migration'")
    ticked = db.one("SELECT done FROM todos WHERE id = ?", (t_invoice,))["done"]
    after = needs.list()
    row = next((i for i in after["mine"] if i["key"] == key_invoice), {})
    check("done closes the loop and ticks its to-do",
          invoice["text"] not in [l["text"] for l in json.loads(ws["open_loops"])]
          and invoice["text"] in [c["text"] for c in json.loads(ws["closed"])] and ticked == 1)
    check("a thing done today stays on the list, struck off", row.get("done") is True and needs.count() == 3, str(row))
    needs.act(key_invoice, "undo")
    ws = db.one("SELECT open_loops, closed FROM workstreams WHERE slug = 'billing-migration'")
    check("undo reopens it", invoice["text"] in [l["text"] for l in json.loads(ws["open_loops"])]
          and json.loads(ws["closed"]) == [] and db.one("SELECT done FROM todos WHERE id = ?", (t_invoice,))["done"] == 0
          and needs.count() == 4)

    # --- later --------------------------------------------------------------------------------------------------
    key_review = mine["Review the cutover checklist"]["key"]
    needs.act(key_review, "later", iso(-1))  # tomorrow
    after = needs.list()
    check("later hides it until that day", key_review not in [i["key"] for i in after["mine"]] and after["later"] == 1)
    loops = json.loads(db.one("SELECT open_loops FROM workstreams WHERE slug = 'billing-migration'")["open_loops"])
    for l in loops:
        if l["text"] == "Review the cutover checklist":
            l["text"] = "Review the cutover checklist for Grace"  # the next workstream update words it differently
    db.x("UPDATE workstreams SET open_loops = ? WHERE slug = 'billing-migration'", (json.dumps(loops),))
    check("a snoozed thing stays hidden when the next update rewords it",
          not any("cutover checklist" in i["text"] for i in needs.list()["mine"]))
    db.x("UPDATE marks SET until = ? WHERE key = ?", (iso(0), key_review))
    check("and it comes back on the day", any("cutover checklist" in i["text"] for i in needs.list()["mine"]))

    # --- not mine -----------------------------------------------------------------------------------------------
    key_queue = mine["Alan needs the staging queue restarted"]["key"]
    needs.act(key_queue, "not_mine")
    needs.act(f"todo:{t_loose}", "not_mine")
    after = [i["text"] for i in needs.list()["mine"]]
    check("not mine takes it off the list", "Alan needs the staging queue restarted" not in after
          and "Book the rehearsal room" not in after, str(after))
    check("and is remembered", {n["text"] for n in db.get("not_mine", [])} ==
          {"Alan needs the staging queue restarted", "Book the rehearsal room"})
    check("a to-do set aside as not mine is not counted as done",
          not [r for r in db.all("SELECT text FROM todos WHERE done = 1")] and "Book the rehearsal room"
          not in [t["text"] for t in brief.get(iso(0))["todos"]])

    # A loop I'm wrongly given, set aside, and then raised again by the next workstream update.
    wrong = {"kind": "request", "who": "me", "to": "Alan Turing", "text": "Fill in the seating tracker", "since": iso(0)}
    loops = json.loads(db.one("SELECT open_loops FROM workstreams WHERE slug = 'billing-migration'")["open_loops"])
    db.x("UPDATE workstreams SET open_loops = ?, updated = ? WHERE slug = 'billing-migration'",
         (json.dumps(loops + [wrong]), time.time() - 600))
    needs.act(f"loop:billing-migration:{loop_id(wrong['text'])}", "not_mine")
    event(db, "jira:BILL-7", "atlassian", "request", "Please fill in the seating tracker.", 60, author="Alan Turing")
    claude.answers["synth"] = {"title": "Billing Migration", "overview": "Cutover checklist is out for review.", "update": "",
                               "state": "active", "open_loops": loops + [
                                   {"kind": "request", "who": "me", "to": "Alan Turing", "text": "Fill in the seating tracker sheet"}]}
    claude.answers["curate"] = [{"kind": "surface", "slugs": ["billing-migration"]}]
    await Pipeline(cfg, db, claude, ME).run()
    synth = (claude.prompts.get("synth") or [""])[-1]
    check("the next workstream update is told what isn't mine", "Fill in the seating tracker" in synth.split("NOT")[-1]
          and "NOT" in synth)
    after = [i["text"] for i in needs.list()["mine"]]
    check("and can't hand it back to me", not any("seating tracker" in t for t in after), str(after))
    claude.answers["proactive"] = {"nudges": []}
    await App.proactive(type("A", (), {"db": db, "cfg": cfg, "claude": claude, "me": ME, "in_work_hours": lambda self: True})(),
                        time.time() - 3600)
    class Broken:
        def count(self):
            raise ValueError("bad row")
    logging.disable(logging.CRITICAL)  # the failure is logged on purpose; keep it out of the test output
    check("a list that can't be read doesn't take the whole page down with it",
          App._needs_count(type("A", (), {"needs": Broken()})()) == 0)
    logging.disable(logging.NOTSET)
    check("the pop-up filter is told what isn't mine", "staging queue" in (claude.prompts.get("proactive") or [""])[-1])

    # --- the brief respects both --------------------------------------------------------------------------------
    needs.act(key_review, "later", iso(-2))
    db.put(f"painting:{iso(0)}", {"file": "x.jpg"})
    (config.PAINTINGS_DIR / f"{iso(0)}.jpg").write_bytes(b"x")
    claude.answers["verify"] = {"checks": []}
    claude.answers["brief"] = {"caption": "A calm day.", "push_forward": [], "updates": [], "your_day": {}, "looking_ahead": {},
                               "todos": [{"text": "Review the cutover checklist for Grace"},
                                         {"text": "Book the rehearsal room"}, {"text": "Draft the ledger rollback note"}]}
    await brief.generate(today)
    prompt = claude.prompts["brief"][-1]
    texts = [r["text"] for r in db.all("SELECT text FROM todos WHERE day = ? AND done = 0", (iso(0),))]
    check("the brief leaves out what I snoozed or said isn't mine",
          "Draft the ledger rollback note" in texts and "Book the rehearsal room" not in texts
          and not any("cutover checklist" in t for t in texts), str(texts))
    check("and the snoozed loop is kept away from the writer", "Review the cutover checklist" not in prompt.split("ALREADY DONE")[0])
    needs.act(key_review, "undo")

    # --- reply drafts -------------------------------------------------------------------------------------------
    claude.answers["reply"] = {"reply": "Hi Grace, the checklist looks right. Two notes on step 4.", "where": "Slack thread",
                               "note": "Read step 4 before sending."}
    item = next(i for i in needs.list()["mine"] if "cutover checklist" in i["text"])
    out = await needs.draft(item["key"])
    asked = bridge.asked[-1][1]["refs"] if bridge.asked else []
    check("a reply draft is written from the thread it answers",
          out.get("reply", "").startswith("Hi Grace") and "slack:T1:C1:111.111" in asked
          and "nothing left to do on 111" in claude.prompts["reply"][-1], str(out)[:80])
    saved = next(i for i in needs.list()["mine"] if i["key"] == item["key"])
    check("the draft stays with the item", (saved.get("draft") or {}).get("note") == "Read step 4 before sending.")

    # --- week in review -----------------------------------------------------------------------------------------
    review = Review(cfg, db, claude, lambda: ME, brief)
    needs.act(key_invoice, "done")
    db.x("INSERT INTO workstream_log(slug, ts, text) VALUES('billing-migration', ?, 'Dry run of the cutover passed.')",
         (time.time() - 2 * DAY,))
    db.x("INSERT INTO workstream_log(slug, ts, text) VALUES('billing-migration', ?, 'Kick-off meeting held.')",
         (time.time() - 20 * DAY,))
    claude.answers["review"] = {"headline": "Cutover is nearly ready.", "done": [{"title": "Sent the invoice sample", "detail": "To Grace."}],
                                "moved": [], "stuck": [], "waiting": [], "next": ["Review the checklist"],
                                "text": "Done\n- Sent the invoice sample"}
    aid = await review.generate(today)
    prompt = claude.prompts["review"][-1]
    check("the week in review is written from what was closed, logged and is still open this week",
          "Send the invoice sample" in prompt and "Dry run of the cutover passed." in prompt
          and "Review the cutover checklist" in prompt and "Share the ledger export" in prompt, prompt[:60])
    check("it leaves out older history and things set aside as not mine",
          "Kick-off meeting held." not in prompt and "seating tracker" not in prompt)
    page = db.one("SELECT kind, path FROM artifacts WHERE id = ?", (aid,)) or {}
    check("it is saved as a page with a copy-ready text version", page.get("kind") == "recap"
          and "Sent the invoice sample" in Path(page["path"]).read_text() and "Cutover is nearly ready." in Path(page["path"]).read_text())
    check("and announced", db.one("SELECT COUNT(*) AS n FROM nudges WHERE kind = 'artifact'")["n"] == 1
          and (db.get("review_last") or {}).get("artifact") == aid)

    fri = datetime(2026, 3, 6, 16, 5, tzinfo=cfg.tz)  # a Friday
    db.put("review_last", None)
    check("a review is due on Friday afternoon", review.due(fri) is not None and review.due(fri - timedelta(days=1)) is None
          and review.due(fri.replace(hour=15)) is None)
    check("a missed one is caught up on Monday, not midweek",
          review.due(fri + timedelta(days=3)) is not None and review.due(fri + timedelta(days=5)) is None)
    db.put("review_last", {"due": review.due(fri).isoformat()})
    check("and it is written once", review.due(fri + timedelta(hours=1)) is None and review.due(fri + timedelta(days=7)) is not None)
    check("the review time can be set or turned off in the config",
          config.parse_review("thu 17:30") == ("thu", (17, 30)) and config.parse_review("off") is None)

    # --- pages opened -------------------------------------------------------------------------------------------
    artifacts.opened(db, aid)
    artifacts.opened(db, aid)
    check("opening a page is counted", json.loads(db.one("SELECT meta FROM artifacts WHERE id = ?", (aid,))["meta"]).get("opens") == 2)

    # --- the same ask tracked by two workstreams ----------------------------------------------------------------
    twin = {"kind": "request", "who": "me", "to": "Alan Turing", "text": "Rotate the signing keys before the audit", "since": iso(2)}
    workstream(db, "audit-prep", "Audit Prep", "Getting ready for the audit.", loops=[twin])
    workstream(db, "key-rotation", "Key Rotation", "Rotating keys.",
               loops=[{**twin, "text": "Rotate the signing keys before the audit starts"}])

    def keys_open():
        return sum(len(json.loads(w["open_loops"])) for w in
                   db.all("SELECT open_loops FROM workstreams WHERE slug IN ('audit-prep', 'key-rotation')"))

    def keys_rows():
        return [i for i in needs.list()["mine"] if "signing keys" in i["text"] and not i["done"]]
    rows = keys_rows()
    check("an ask tracked by two workstreams is listed once", len(rows) == 1, str([i["text"] for i in rows]))
    needs.act(rows[0]["key"], "done")
    check("ticking it settles it in both", not keys_rows() and keys_open() == 0, f"{len(keys_rows())} listed, {keys_open()} open")
    needs.act(rows[0]["key"], "undo")
    check("and undo reopens both", len(keys_rows()) == 1 and keys_open() == 2, f"{len(keys_rows())} listed, {keys_open()} open")
    needs.act(rows[0]["key"], "later", (cfg.now().date() + timedelta(days=3)).isoformat())
    check("putting it off hides both copies", not keys_rows(), str([i["text"] for i in keys_rows()]))
    needs.act(rows[0]["key"], "undo")

    # --- sign-in ------------------------------------------------------------------------------------------------
    marker = config.CLAUDE_DIR / ".signed-in"
    told = []
    bad = SignIn(lambda ok: told.append(ok), cli=fake_cli(config.DATA_DIR, False))
    await bad.start(open_browser=False)
    await bad.wait()
    check("a sign-in that didn't complete says so and changes nothing",
          told == [False] and not marker.exists() and "wasn't completed" in bad.state()["error"]
          and not bad.state()["running"], str(bad.state()))
    good = SignIn(lambda ok: told.append(ok), cli=fake_cli(config.DATA_DIR, True))
    first = await good.start(open_browser=False)
    await good.wait()
    check("the sign-in button runs the login and marks Daybreak signed in",
          told == [False, True] and marker.exists() and not good.state()["error"], str(good.state()))
    check("it hands back the sign-in link for the browser to open", first.get("url") == "https://example.test/authorize", str(first))

    failed = [r for r in results if not r[1]]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    asyncio.run(main())
