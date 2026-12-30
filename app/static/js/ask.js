// The Ask tab: a conversation with the AI about the portfolio. It only reads: there is
// no control here, or in the API behind it, that lets an answer change anything.
import { externalLink, renderMarkdown, safeUrl } from "./markdown.js";

const el = (id) => document.getElementById(id);
const STARTERS = [
  "Review my holdings. What are the strongest and weakest, and why?",
  "What are the biggest risks in this portfolio?",
  "How safe is my dividend income, and where could it be in a year?",
  "What trends do you see in how my shares have moved?",
];
const WEB_KEY = "vigil_ask_web";
const MODEL_KEY = "vigil_ask_model";
const SERVICES = { anthropic: "Claude", gemini: "Gemini", lumo: "Lumo", ollama: "Ollama" };

let ui = null;          // api, post and toast from app.js
let chatId = null;
let asking = null;      // the AbortController of the answer being written
let ready = false;
let models = [];        // what a new chat can use

function bubble(role, text) {
  const item = document.createElement("article");
  item.className = `msg msg-${role}`;
  const body = document.createElement("div");
  body.className = "msg-body";
  item.append(body);
  if (role === "user") body.textContent = text;
  el("ask-log").append(item);
  return item;
}

function fillAnswer(item, message) {
  const body = item.querySelector(".msg-body");
  body.replaceChildren(renderMarkdown(message.text, message.sources || []));
  item.querySelectorAll(".msg-foot, .msg-sources, .msg-google").forEach((x) => x.remove());
  if (message.cut_short) {
    const note = document.createElement("p");
    note.className = "hint";
    note.textContent = "The answer hit its length limit. Ask it to carry on.";
    body.append(note);
  }
  const links = (message.sources || []).map((s) => [s, safeUrl(s.url)]).filter(([, url]) => url);
  if (links.length) {
    const list = document.createElement("ol");
    list.className = "msg-sources";
    for (const [s, url] of links) {
      const li = document.createElement("li");
      li.append(externalLink(url, s.title), ` ${new URL(url).hostname.replace(/^www\./, "")}`);
      list.append(li);
    }
    item.append(list);
  }
  if (message.suggestions) {
    // Google's terms: its search links go with an answer that used its search.
    const frame = document.createElement("iframe");
    frame.className = "msg-google";
    frame.title = "Related Google searches";
    frame.setAttribute("sandbox", "allow-popups allow-popups-to-escape-sandbox");
    frame.src = `/api/ai/suggestions/${Number(message.suggestions)}`;
    item.append(frame);
  }
  const credits = message.cost_credits, cost = credits ?? message.cost_usd;
  if (cost != null) {
    const foot = document.createElement("p");
    foot.className = "msg-foot";
    const amount = cost < 0.01 ? cost.toFixed(3) : cost.toFixed(2);
    foot.textContent = credits != null ? `About ${amount} Lumo credits` : `About $${amount}`;
    item.append(foot);
  }
}

function showStart() {
  const log = el("ask-log");
  log.replaceChildren();
  const box = document.createElement("div");
  box.className = "ask-start";
  const title = document.createElement("h3");
  title.textContent = "Ask about your portfolio";
  const row = document.createElement("div");
  row.className = "ask-starters";
  for (const question of STARTERS) {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "btn";
    b.textContent = question;
    b.addEventListener("click", () => send(question));
    row.append(b);
  }
  box.append(title, row);
  log.append(box);
}

function drawChats(chats) {
  const list = el("ask-chats");
  list.replaceChildren(...chats.map((c) => {
    const li = document.createElement("li");
    const open = document.createElement("button");
    open.type = "button";
    open.className = `ask-chat${c.id === chatId ? " active" : ""}`;
    open.textContent = c.title;
    if (c.id === chatId) open.setAttribute("aria-current", "true");
    open.addEventListener("click", () => openChat(c.id));
    const drop = document.createElement("button");
    drop.type = "button";
    drop.className = "icon-btn";
    drop.setAttribute("aria-label", `Delete chat: ${c.title}`);
    drop.innerHTML = '<svg class="icon" aria-hidden="true"><use href="#i-close"></use></svg>';
    drop.addEventListener("click", () => removeChat(c));
    li.append(open, drop);
    return li;
  }));
  el("ask-chats-empty").hidden = chats.length > 0;
}

async function refreshChats() {
  const s = await ui.api("GET", "/api/ai");
  ready = s.configured;
  models = s.models;
  el("ask-setup").hidden = ready;
  el("ask-room").hidden = !ready;
  if (!ready) return;
  drawChats(s.chats);
  if (chatId === null) drawModels();
  el("ask-problem").textContent = s.problems.join(" ");
  el("ask-problem").hidden = !s.problems.length;
}

// The choice for a new chat. An open chat shows its own model and can't change it.
function drawModels(fixed) {
  const select = el("ask-model");
  let wanted = fixed;
  if (!wanted) try { wanted = localStorage.getItem(MODEL_KEY); } catch { /* ignore */ }
  const shown = !fixed || models.some((m) => m.id === fixed) ? models : [...models,
    { id: fixed, provider: fixed.split(":")[0], label: fixed.slice(fixed.indexOf(":") + 1) }];
  const groups = new Map();
  for (const m of shown) {
    if (!groups.has(m.provider)) {
      const group = document.createElement("optgroup");
      group.label = SERVICES[m.provider] || m.provider;
      groups.set(m.provider, group);
    }
    groups.get(m.provider).append(new Option(m.label, m.id));
  }
  select.replaceChildren(...groups.values());
  if (shown.some((m) => m.id === wanted)) select.value = wanted;
  select.disabled = Boolean(fixed) || !models.length;
  select.title = fixed ? "Set when the chat starts. Start a new chat to change it." : "";
  modelChosen();
}

function modelChosen() {
  const model = models.find((m) => m.id === el("ask-model").value);
  const box = el("ask-web");
  if (chatId === null) {
    box.disabled = !model?.web;
    box.closest("label").title = model && !model.web ? "This model can't search the web." : "";
  }
  let where = "";
  if (model) where = model.sent_to ? ` Sent to ${model.sent_to}.` : " Stays on your own Ollama server.";
  el("ask-note").textContent = `Reads your portfolio, can't change it.${where} It can be wrong.`;
}

function setWebLocked(locked, on) {
  const box = el("ask-web");
  box.disabled = locked;
  if (on !== undefined) box.checked = on;
  box.closest("label").title = locked ? "Set when the chat starts. Start a new chat to change it." : "";
}

export function newChat() {
  if (asking) return;
  chatId = null;
  let web = true;
  try { web = localStorage.getItem(WEB_KEY) !== "0"; } catch { /* ignore */ }
  setWebLocked(false, web);
  drawModels();
  showStart();
  refreshChats().catch(() => {});
  el("ask-text").focus();
}

async function openChat(id) {
  if (asking) return;
  try {
    const chat = await ui.api("GET", `/api/ai/chats/${id}`);
    chatId = chat.id;
    setWebLocked(true, chat.web);
    drawModels(chat.model);
    el("ask-log").replaceChildren();
    for (const m of chat.messages) {
      const item = bubble(m.role, m.text);
      if (m.role === "assistant") fillAnswer(item, m);
    }
    await refreshChats();
    el("ask-log").lastElementChild?.scrollIntoView({ block: "start" });
  } catch (e) { ui.toast(e.message, "err"); }
}

async function removeChat(chat) {
  if (asking || !confirm(`Delete the chat “${chat.title}”? This can't be undone.`)) return;
  try {
    await ui.api("DELETE", `/api/ai/chats/${chat.id}`);
    if (chat.id === chatId) newChat(); else await refreshChats();
  } catch (e) { ui.toast(e.message, "err"); }
}

// One JSON event per "data:" line; a chunk can end in the middle of one.
async function* events(response) {
  const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
  let rest = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) return;
    const parts = (rest + value).split(/\r?\n\r?\n/);
    rest = parts.pop();
    for (const part of parts) if (part.startsWith("data: ")) yield JSON.parse(part.slice(6));
  }
}

const DRAW_MS = 80;  // a long answer is drawn again from the start each time

async function send(question) {
  const text = question.trim();
  if (!text || asking) return;
  const box = el("ask-text"), button = el("ask-send"), log = el("ask-log");
  if (chatId === null) log.replaceChildren();
  const mine = bubble("user", text), answer = bubble("assistant", "");
  const body = answer.querySelector(".msg-body");
  const status = document.createElement("p");
  status.className = "msg-status";
  status.setAttribute("role", "status");
  answer.append(status);
  answer.setAttribute("aria-busy", "true");
  box.value = "";
  asking = new AbortController();
  button.textContent = "Stop";
  mine.scrollIntoView({ block: "start" });

  let written = "", due = false, finished = null, failure = null;
  const draw = () => { due = false; if (!finished) body.replaceChildren(renderMarkdown(written)); };
  try {
    const response = await ui.post("/api/ai/ask", {
      message: text,
      ...(chatId === null ? { web: el("ask-web").checked, model: el("ask-model").value } : { chat_id: chatId }),
    }, asking.signal);
    for await (const e of events(response)) {
      if (e.type === "status") status.textContent = `${e.text}…`;
      else if (e.type === "text") {
        status.textContent = "";
        written += e.text;
        if (!due) { due = true; setTimeout(draw, DRAW_MS); }
      } else if (e.type === "error") failure = e.error;
      else if (e.type === "done") finished = e;
    }
    if (!finished && !failure) failure = "The connection dropped before the answer finished.";
  } catch (e) {
    failure = e.name === "AbortError" ? "Stopped." : e.message;
  }
  asking = null;
  button.textContent = "Ask";
  status.remove();
  answer.removeAttribute("aria-busy");
  if (finished) {
    chatId = finished.chat.id;
    setWebLocked(true, finished.chat.web);
    drawModels(finished.chat.model);
    fillAnswer(answer, finished.message);
    refreshChats().catch(() => {});
    return;
  }
  // Nothing was saved: say so, and give the question back.
  const note = document.createElement("p");
  note.className = "form-error";
  note.setAttribute("role", "alert");
  note.textContent = `${failure} Your question is back in the box; this attempt isn't part of the chat.`;
  answer.append(note);
  if (!box.value) box.value = text;
}

export function initAsk(helpers) {
  ui = helpers;
  el("ask-form").addEventListener("submit", (e) => {
    e.preventDefault();
    if (asking) asking.abort(); else send(el("ask-text").value);
  });
  el("ask-text").addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
      e.preventDefault();
      if (!asking) send(el("ask-text").value);
    }
  });
  el("ask-web").addEventListener("change", (e) => {
    try { localStorage.setItem(WEB_KEY, e.target.checked ? "1" : "0"); } catch { /* ignore */ }
  });
  el("ask-model").addEventListener("change", (e) => {
    try { localStorage.setItem(MODEL_KEY, e.target.value); } catch { /* ignore */ }
    modelChosen();
  });
  el("ask-new").addEventListener("click", newChat);
}

export async function loadAsk() {
  try {
    await refreshChats();
    if (ready && chatId === null && !asking && !el("ask-log").childElementCount) showStart();
  } catch (e) { ui.toast("Couldn't open the AI review: " + e.message, "err"); }
}
