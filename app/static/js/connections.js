// The Connections panel: keys for Trading 212 and the AI services. A key is sent once, to
// be checked and saved on the server, and never comes back to the page.

const KEY = ["key", "API key"];
const SECRET = ["secret", "API secret"];
const link = (href, text) =>
  `<a href="${href}" target="_blank" rel="noopener noreferrer">${text}</a>`;

const GROUPS = [
  { title: "Trading 212",
    help: "Each account has its own key. In Trading 212, switch to the account, go to Settings, "
      + "then API (Beta), and generate a key. Allow account data, history and portfolio. Leave "
      + "orders off: Vigil only ever reads.",
    items: {
      "t212-gia": { name: "Invest account", short: "Invest", fields: [KEY, SECRET] },
      "t212-isa": { name: "Stocks ISA", short: "ISA", fields: [KEY, SECRET] },
    } },
  { title: "AI review",
    help: "Add any you'd like to choose between on the Ask tab. Claude, Gemini and Lumo charge "
      + "for each question.",
    items: {
      claude: { name: "Claude", fields: [KEY],
        help: `A key from ${link("https://platform.claude.com", "platform.claude.com")}, with some credit on the account.` },
      gemini: { name: "Gemini", fields: [KEY],
        help: `A key from ${link("https://aistudio.google.com", "Google AI Studio")}, with billing on. Google keeps questions that search the web for 30 days.` },
      lumo: { name: "Lumo", fields: [KEY],
        help: `A key from ${link("https://lumo.proton.me", "lumo.proton.me")}, under API. It comes with Lumo Ultra, business plans and Visionary.` },
      ollama: { name: "Ollama", fields: [["url", "Server address"], ["key", "Key, if it needs one"]],
        help: "Your own Ollama server. With a model it runs itself, nothing leaves your network." },
    } },
];
const ITEMS = Object.assign({}, ...GROUPS.map((g) => g.items));

let ui = null;       // the dialog, API and toast helpers from app.js
let rows = {};       // what the server says about each service
let notes = {};      // what to say under a service after a change

const money = (n) => new Intl.NumberFormat("en-GB",
  { style: "currency", currency: "GBP" }).format(n);
const plural = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;

function status(row) {
  if (row.state === "server") return "Connected in the server's settings file";
  if (row.state === "off") return "Not connected";
  const day = new Date(row.saved_at).toLocaleDateString("en-GB",
    { day: "numeric", month: "short", year: "numeric" });
  return `Connected${row.practice ? " to a practice account" : ""}, ${day}`;
}

function drawRow(id) {
  const row = rows[id], item = ITEMS[id];
  const buttons = {
    off: `<button type="button" class="btn btn-sm" data-do="open">Connect</button>`,
    saved: `<button type="button" class="btn btn-sm" data-do="open">Replace</button>
      <button type="button" class="btn btn-sm" data-do="remove">Remove</button>`,
    server: "",
  }[row.state];
  return `
    <div class="conn" data-id="${id}" role="group" aria-label="${item.name}">
      <div class="conn-head">
        <div><strong>${item.name}</strong>
          <p class="conn-state${row.state === "off" ? "" : " on"}">${status(row)}</p></div>
        <div class="conn-buttons">${buttons}</div>
      </div>
      <p class="hint" role="status" data-note></p>
      <div data-form-here></div>
    </div>`;
}

function draw() {
  const t212On = ["t212-gia", "t212-isa"].some((id) => rows[id].state !== "off");
  ui.openModal("Connections", `
    ${GROUPS.map((g, i) => `
      <div class="section-title">${g.title}</div>
      <p class="hint">${g.help}</p>
      ${Object.keys(g.items).map(drawRow).join("")}
      ${i === 0 && t212On ? `<div class="actions"><button type="button" class="btn btn-primary" data-do="sync">Sync now</button></div>` : ""}`).join("")}
    <p class="hint conn-foot">Keys are kept on your server in a file only Vigil can read. They aren't shown again, and aren't in your backups.</p>`);
  for (const [id, text] of Object.entries(notes)) box(id).querySelector("[data-note]").textContent = text;
}

const box = (id) => document.querySelector(`#modal-body .conn[data-id="${id}"]`);

async function load() {
  rows = Object.fromEntries((await ui.api("GET", "/api/connections")).map((r) => [r.id, r]));
}

// One form at a time, under its service.
function openForm(id) {
  document.querySelectorAll("#modal-body [data-form-here]").forEach((x) => { x.innerHTML = ""; });
  document.querySelectorAll("#modal-body .conn-buttons").forEach((x) => { x.hidden = false; });
  const item = ITEMS[id], here = box(id);
  here.querySelector("[data-note]").textContent = "";
  here.querySelector(".conn-buttons").hidden = true;
  here.querySelector("[data-form-here]").innerHTML = `
    <form class="conn-form" autocomplete="off">
      ${item.help ? `<p class="hint">${item.help}</p>` : ""}
      ${item.fields.map(([name, label]) => `
        <div class="field"><label for="conn-${name}">${label}</label>
          <input id="conn-${name}" name="${name}" type="${name === "url" ? "url" : "password"}"
            autocomplete="off" autocapitalize="off" spellcheck="false" data-1p-ignore data-lpignore="true"
            ${name === "url" ? 'placeholder="http://192.168.1.30:11434"' : ""}
            ${id === "ollama" && name === "key" ? "" : "required"}></div>`).join("")}
      <p class="form-error" role="alert" data-problem></p>
      <div class="actions" data-choices>
        <button type="button" class="btn" data-do="cancel">Cancel</button>
        <button type="submit" class="btn btn-primary">Check and save</button>
      </div>
    </form>`;
  here.querySelector("input").focus();
}

function closeForm(id) {
  const here = box(id);
  here.querySelector("[data-form-here]").innerHTML = "";
  here.querySelector(".conn-buttons").hidden = false;
  here.querySelector("[data-do=open]").focus();
}

const values = (form) => Object.fromEntries(new FormData(form));

async function save(id, given, form) {
  const buttons = [...form.querySelectorAll("button")];
  const go = form.querySelector(".btn-primary"), before = go.textContent;
  buttons.forEach((b) => { b.disabled = true; });
  go.textContent = "Checking…";
  form.querySelector("[data-problem]").textContent = "";
  try {
    const r = await ui.api("PUT", `/api/connections/${id}`, given);
    if (!form.isConnected) {             // the dialog was closed meanwhile
      if (r.saved) { ui.toast(`${ITEMS[id].name} connected`); await load(); ui.changed(rows); }
      return;
    }
    if (!r.saved) { askWhichAccount(id, given, form, r); return; }
    notes = { [id]: saidWhenSaved(id, r) };
    await load();
    draw();
    box(id).scrollIntoView({ block: "nearest" });
    (document.querySelector("#modal-body [data-do=sync]") || box(id).querySelector("button")).focus();
    ui.changed(rows);
  } catch (e) {
    if (!form.isConnected) { ui.toast(e.message, "err"); return; }
    form.querySelector("[data-problem]").textContent = e.message;
    buttons.forEach((b) => { b.disabled = false; });
    go.textContent = before;
  }
}

function saidWhenSaved(id, r) {
  if (id.startsWith("t212")) {
    const worth = r.total_value == null ? "" : `, worth ${money(r.total_value)}`;
    return `The key works: ${plural(r.holdings, "holding")}${worth}.`
      + (r.practice ? " This is a practice account, so its trades aren't real." : "");
  }
  return r.checked ? "The key works." : "Saved. Your first question will show whether it works.";
}

// Trading 212 never says which account a key is for, and mixing them up would count
// every share twice.
function askWhichAccount(id, given, form, r) {
  const other = r.looks_like, theirs = ITEMS[other].short, mine = ITEMS[id].short;
  form.querySelector("[data-problem]").textContent =
    `This looks like your ${theirs} key: ${r.matches} of its holdings `
    + `${r.matches === 1 ? "is" : "are"} under ${theirs} in Vigil.`;
  const choices = form.querySelector("[data-choices]");
  choices.innerHTML = `
    <button type="button" class="btn" data-pick="keep">No, it's ${mine}</button>
    ${rows[other].state === "server" ? "" : `<button type="button" class="btn btn-primary" data-pick="swap">Save as ${theirs}</button>`}`;
  const keep = choices.querySelector("[data-pick=keep]"), swap = choices.querySelector("[data-pick=swap]");
  if (!swap) keep.classList.add("btn-primary");
  keep.addEventListener("click", () => save(id, { ...given, confirm: true }, form));
  if (swap) swap.addEventListener("click", () => save(other, given, form));
  (swap || keep).focus();
}

async function removeKey(id) {
  const name = ITEMS[id].name;
  if (!confirm(`Remove the ${name} key from Vigil? Anything already imported or asked stays.`)) return;
  try {
    await ui.api("DELETE", `/api/connections/${id}`);
    notes = { [id]: "Removed. If you won't use the key again, delete it where you made it too." };
    await load();
    draw();
    box(id).querySelector("button").focus();
    ui.changed(rows);
  } catch (e) { ui.toast(e.message, "err"); }
}

function onClick(e) {
  const btn = e.target.closest("#modal-body [data-do]");
  if (!btn) return;
  const here = btn.closest(".conn"), id = here && here.dataset.id;
  switch (btn.dataset.do) {
    case "open": openForm(id); break;
    case "cancel": closeForm(id); break;
    case "remove": removeKey(id); break;
    case "sync": ui.closeModal(); ui.sync(); break;
  }
}

function onSubmit(e) {
  if (!e.target.matches(".conn-form")) return;
  e.preventDefault();
  save(e.target.closest(".conn").dataset.id, values(e.target), e.target);
}

export async function openConnections(helpers) {
  if (!ui) {
    document.addEventListener("click", onClick);
    document.addEventListener("submit", onSubmit);
  }
  ui = helpers;
  notes = {};
  try { await load(); } catch (e) { ui.toast(e.message, "err"); return; }
  draw();
}
