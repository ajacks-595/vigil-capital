"""The layouts and themes the dashboard offers, and which ones are chosen.

Both are ordinary settings, so the choice follows the user between devices and is
part of a backup. This is the only list of them: the Appearance panel is rendered
from it and the settings API validates against it. A layout's rules are in
``static/css/layouts.css`` and a theme's colours in ``static/css/themes.css``.
"""
from __future__ import annotations

import sqlite3

LAYOUTS = {
    "studio": ("Studio", "Side menu, one big figure and a wide chart"),
    "cards": ("Cards", "A card for each holding, roomy and touch-friendly"),
    "desk": ("Desk", "Everything on one screen, small and tightly packed"),
    "classic": ("Classic", "Tabs on top with figures in tiles, as it was before"),
}

# "auto" follows the device: Midnight when it is in dark mode, else Daylight
# (see static/js/boot.js).
THEMES = {
    "midnight": ("Midnight", "Navy"),
    "evergreen": ("Evergreen", "Forest and lime"),
    "carbon": ("Carbon", "True black"),
    "dusk": ("Dusk", "Plum and peach"),
    "terminal": ("Terminal", "Green phosphor"),
    "daylight": ("Daylight", "White and cobalt"),
    "broadsheet": ("Broadsheet", "Financial-paper pink"),
    "auto": ("Match device", "Daylight or Midnight"),
}

DEFAULTS = {"ui_layout": "studio", "ui_theme": "midnight"}
CHOICES = {"ui_layout": LAYOUTS, "ui_theme": THEMES}


def current() -> dict:
    """The chosen layout and theme. Anything unknown, such as a theme saved by a
    newer version, falls back to the default, and so does an unreadable database:
    the page must still render to say what is wrong."""
    from .repository import get_settings

    try:
        saved = get_settings()
    except sqlite3.Error:
        saved = {}
    chosen = {k: saved[k] if saved.get(k) in CHOICES[k] else d for k, d in DEFAULTS.items()}
    return {"layout": chosen["ui_layout"], "theme": chosen["ui_theme"],
            "layouts": LAYOUTS, "themes": THEMES}
