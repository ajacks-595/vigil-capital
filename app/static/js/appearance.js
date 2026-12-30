// The Appearance panel: pick a layout and a theme, see it at once, saved as you go.
// The choices are listed in app/appearance.py and rendered into a <template>.

const root = document.documentElement;
const calm = matchMedia("(prefers-reduced-motion: reduce)");
let fading = null;

// Phones colour the browser's own bar to match the page.
function paintBrowserBar() {
  const meta = document.querySelector('meta[name="theme-color"]');
  const bar = document.querySelector(".topbar");
  if (!meta) return;
  const own = bar ? getComputedStyle(bar).backgroundColor : "";
  meta.content = own && own !== "rgba(0, 0, 0, 0)" ? own
    : getComputedStyle(root).getPropertyValue("--bg").trim();
}
root.addEventListener("vigil:look", () => requestAnimationFrame(paintBrowserBar));
paintBrowserBar();

export function currentLook() {
  return { ui_layout: root.dataset.layout, ui_theme: root.dataset.themeChoice };
}

export function applyLook({ ui_layout: layout, ui_theme: theme } = {}) {
  // Colours fade across. Not a view transition: those swallow clicks while they run.
  if (theme && !calm.matches) {
    root.classList.add("is-recolouring");
    clearTimeout(fading);
    fading = setTimeout(() => root.classList.remove("is-recolouring"), 200);
  }
  if (layout) root.dataset.layout = layout;
  if (theme) root.dataset.themeChoice = theme;
  window.vigilSettleLook();
}

// Saves go one after another, so flicking through the options with the arrow keys
// can't leave an earlier one stored last.
let saving = Promise.resolve();

// `ui` brings the dialog, API and toast helpers from app.js.
export function openAppearance(ui) {
  ui.openModal("Appearance", document.getElementById("appearance-panel").innerHTML, { sheet: true });
  const panel = document.getElementById("modal-body");
  for (const [name, value] of Object.entries(currentLook())) {
    const input = panel.querySelector(`input[name="${name}"][value="${value}"]`);
    if (input) input.checked = true;
  }
  const chosen = panel.querySelector("input:checked");
  if (chosen) chosen.focus();
  for (const input of panel.querySelectorAll("input")) {
    input.addEventListener("change", () => {
      const pick = { [input.name]: input.value };
      applyLook(pick);
      saving = saving.then(() => ui.api("PUT", "/api/settings", pick))
        .catch((e) => ui.toast(`Changed for now, but not saved: ${e.message}`, "err"));
    });
  }
}
