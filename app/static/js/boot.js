// Runs in <head>, before the first paint, so the page never flashes another look.
// The server puts the saved layout and theme on <html>; this settles what only the
// browser knows: whether the device is in dark mode, and whether the screen is
// narrow enough for holdings to read better as cards than as a wide table.
(() => {
  const root = document.documentElement;
  const dark = matchMedia("(prefers-color-scheme: dark)");
  const narrow = matchMedia("(max-width: 970px)");
  const narrowMono = matchMedia("(max-width: 1060px)");  // Terminal's letters are wider
  function settle() {
    const { themeChoice, layout } = root.dataset;
    root.dataset.theme = themeChoice === "auto" ? (dark.matches ? "midnight" : "daylight") : themeChoice;
    const tight = (themeChoice === "terminal" ? narrowMono : narrow).matches;
    root.dataset.rows = layout === "cards" || (tight && layout !== "desk") ? "cards" : "table";
    root.dispatchEvent(new Event("vigil:look"));
  }
  settle();
  dark.addEventListener("change", settle);
  narrow.addEventListener("change", settle);
  narrowMono.addEventListener("change", settle);
  window.vigilSettleLook = settle;  // for appearance.js, after a new choice
})();
