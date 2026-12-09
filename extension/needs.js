// The Needs-you list: what you owe and what you're waiting on, live. Shared by the new tab and the side panel.
import { api, post } from "./api.js";

const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const age = (i) => (!i.days || i.days < 0 ? "" : i.days === 1 ? "since yesterday" : `${i.days} days`);

function nextMonday() {
  const d = new Date();
  d.setDate(d.getDate() + (((8 - d.getDay()) % 7) || 7));
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
}

// mine / waiting: the <ul>s to fill. meta / waitingMeta: where the counts go. waitingRow: hidden while nobody owes you.
// compact: the side panel's short form (no detail, no drafts, at most `limit` rows). onCount: called with what's open.
export function mountNeeds({ mine, waiting, meta, waitingMeta, waitingRow, box, compact = false, limit = 0, onCount }) {
  let data = { mine: [], waiting: [], later: 0 };
  const gone = new Map();   // key → { label, item, side }: acted on in this page, shown as one line with Undo
  const shown = new Set();  // drafts open
  const busy = new Set();   // drafts being written
  const menu = new Set();   // rows showing the "later" choices
  const errors = new Map();

  const find = (key) => data.mine.find((i) => i.key === key) || data.waiting.find((i) => i.key === key) || gone.get(key)?.item;

  function row(i, side) {
    const g = gone.get(i.key);
    if (g) {
      return `<li class="need gone" data-key="${esc(i.key)}"><span></span>
        <div class="set-aside"><span class="what">${esc(i.text)}</span> · ${esc(g.label)} · <button class="mini" data-a="undo">Undo</button></div></li>`;
    }
    if (i.done) {
      return `<li class="need done" data-key="${esc(i.key)}"><input type="checkbox" checked data-a="undo" aria-label="Not done after all">
        <div><div class="t">${esc(i.text)}</div></div></li>`;
    }
    const facts = [i.who && (side === "waiting" ? `from ${i.who}` : `for ${i.who}`), age(i), !compact && i.title].filter(Boolean).join(" · ");
    const link = i.url && /^https?:/.test(i.url) ? `<a class="src" href="${esc(i.url)}" target="_blank" rel="noreferrer">${esc(i.label || "Open")}</a>` : "";
    const d = i.draft;
    const draftLabel = busy.has(i.key) ? "Writing…" : d ? (shown.has(i.key) ? "Hide draft" : "Show draft") : side === "waiting" ? "Draft a nudge" : "Draft reply";
    const acts = menu.has(i.key)
      ? `<span class="hint-inline">Bring it back</span><button class="mini" data-a="later" data-until="">Tomorrow</button>
         <button class="mini" data-a="later" data-until="${nextMonday()}">Next week</button><button class="mini" data-a="cancel">Cancel</button>`
      : `${compact ? "" : `<button class="mini primary" data-a="draft" ${busy.has(i.key) ? "disabled" : ""}>${draftLabel}</button>`}
         <button class="mini" data-a="${side === "waiting" ? "drop" : "not_mine"}">${side === "waiting" ? "Stop waiting" : "Not mine"}</button>
         <button class="mini" data-a="menu">Later</button>${link}`;
    const draft = d && shown.has(i.key) && !compact ? `<div class="draft">
        ${d.where ? `<div class="draft-head">${esc(d.where)}</div>` : ""}
        <div class="draft-text">${esc(d.reply)}</div>
        ${d.note ? `<div class="draft-note">Before sending: ${esc(d.note)}</div>` : ""}
        <div class="acts"><button class="mini primary" data-a="copy">Copy</button><button class="mini" data-a="redraft">Write again</button></div>
      </div>` : "";
    return `<li class="need" data-key="${esc(i.key)}">
      <input type="checkbox" data-a="done" aria-label="${side === "waiting" ? "Got it" : "Mark done"}">
      <div>
        <div class="t">${esc(i.text)}</div>
        ${i.detail && !compact ? `<div class="d">${esc(i.detail)}</div>` : ""}
        ${facts ? `<div class="need-facts">${esc(facts)}</div>` : ""}
        <div class="acts">${acts}</div>
        ${errors.has(i.key) ? `<div class="draft-err">${esc(errors.get(i.key))}</div>` : ""}${draft}
      </div></li>`;
  }

  function draw() {
    const fill = (el, items, side, empty) => {
      if (!el) return;
      const acted = [...gone.values()].filter((g) => g.side === side && !items.some((i) => i.key === g.item.key)).map((g) => g.item);
      let rows = [...items, ...acted];
      const more = limit && rows.length > limit ? rows.length - limit : 0;
      if (more) rows = rows.slice(0, limit);
      el.innerHTML = rows.map((i) => row(i, side)).join("") || `<li class="need-empty"><span></span><div>${empty}</div></li>`;
      if (more) el.insertAdjacentHTML("beforeend", `<li class="need-more"><span></span><div>and ${more} more on the brief</div></li>`);
    };
    const open = data.mine.filter((i) => !i.done && !gone.has(i.key)).length;
    const done = data.mine.filter((i) => i.done && !gone.has(i.key)).length + [...gone.values()].filter((g) => g.side === "mine" && g.label === "done").length;
    fill(mine, data.mine, "mine", "Nothing is waiting on you.");
    fill(waiting, data.waiting, "waiting", "");
    if (meta) meta.textContent = [`${open} open`, done && `${done} done today`, data.later && `${data.later} put off`].filter(Boolean).join(" · ");
    const owed = data.waiting.filter((i) => !gone.has(i.key)).length;
    if (waitingMeta) waitingMeta.textContent = owed ? `${owed} open, oldest first` : "";
    if (waitingRow) waitingRow.hidden = !data.waiting.length;
    if (box) box.hidden = !data.mine.length && !gone.size;
    onCount?.(open);
  }

  async function refresh() {
    try {
      data = await api("/api/needs");
      draw();
    } catch { /* the helper is restarting; the next refresh will catch up */ }
  }

  async function act(key, side, action, label, until) {
    const item = find(key);
    if (!item) return;
    gone.set(key, { label, item, side });
    menu.delete(key);
    draw();
    const r = await post("/api/needs/act", { key, action, until }).catch(() => null);
    if (!r?.ok) gone.delete(key);
    draw();
  }

  async function writeDraft(key) {
    busy.add(key);
    errors.delete(key);
    draw();
    const d = await post("/api/needs/draft", { key }).catch((e) => ({ error: e.message }));
    busy.delete(key);
    if (d.error) errors.set(key, `Couldn't write a draft: ${d.error}`);
    else {
      const item = find(key);
      if (item) item.draft = d;
      shown.add(key);
    }
    draw();
  }

  function onClick(side) {
    return async (e) => {
      const a = e.target?.dataset?.a;
      const key = e.target?.closest?.("li[data-key]")?.dataset.key;
      if (!a || !key) return;
      const item = find(key);
      if (a === "done") return act(key, side, "done", "done");
      if (a === "not_mine") return act(key, side, "not_mine", "not yours, and Daybreak will remember");
      if (a === "drop") return act(key, side, "drop", "no longer waiting");
      if (a === "later") return act(key, side, "later", e.target.dataset.until ? "put off until next week" : "put off until tomorrow", e.target.dataset.until);
      if (a === "menu") { menu.add(key); return draw(); }
      if (a === "cancel") { menu.delete(key); return draw(); }
      if (a === "undo") {
        e.preventDefault();
        await post("/api/needs/act", { key, action: "undo" }).catch(() => null);
        gone.delete(key);
        return refresh();
      }
      if (a === "draft") {
        if (!item?.draft) return writeDraft(key);
        shown.has(key) ? shown.delete(key) : shown.add(key);
        return draw();
      }
      if (a === "redraft") return writeDraft(key);
      if (a === "copy" && item?.draft) {
        await navigator.clipboard.writeText(item.draft.reply).catch(() => {});
        e.target.textContent = "Copied";
      }
    };
  }

  mine?.addEventListener("click", onClick("mine"));
  waiting?.addEventListener("click", onClick("waiting"));
  document.addEventListener("visibilitychange", () => document.visibilityState === "visible" && refresh());
  setInterval(() => document.visibilityState === "visible" && !busy.size && !menu.size && refresh(), 60_000);
  refresh();
  return { refresh };
}
