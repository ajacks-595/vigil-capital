"""Layouts and themes: the saved choice, how it reaches the page, and the theme
colours themselves (every text colour readable on every ground it is used on)."""
from __future__ import annotations

import re
import sqlite3
from pathlib import Path

import pytest

from app import appearance

STATIC = Path(__file__).resolve().parent.parent / "app" / "static"
TEMPLATES = STATIC.parent / "templates"
THEMES_CSS = (STATIC / "css" / "themes.css").read_text()
REAL_THEMES = [t for t in appearance.THEMES if t != "auto"]


def html_tag(page: str) -> str:
    return re.search(r"<html[^>]*>", page).group(0)


# --- the saved choice ------------------------------------------------------ #
def test_new_install_gets_the_defaults(client):
    tag = html_tag(client.get("/").get_data(as_text=True))
    assert 'data-layout="studio"' in tag and 'data-theme="midnight"' in tag
    settings = client.get("/api/settings").get_json()["data"]
    assert (settings["ui_layout"], settings["ui_theme"]) == ("studio", "midnight")


@pytest.mark.parametrize("key", ["ui_layout", "ui_theme"])
def test_every_choice_can_be_saved_and_is_offered(client, key):
    for choice in appearance.CHOICES[key]:
        assert client.put("/api/settings", json={key: choice}).status_code == 200
        assert client.get("/api/settings").get_json()["data"][key] == choice
        page = client.get("/").get_data(as_text=True)
        assert f'name="{key}" value="{choice}"' in page


def test_choice_is_in_the_first_html_sent(client):
    client.put("/api/settings", json={"ui_layout": "desk", "ui_theme": "broadsheet"})
    page = client.get("/").get_data(as_text=True)
    assert 'data-layout="desk"' in html_tag(page) and 'data-theme="broadsheet"' in html_tag(page)
    # boot.js settles the rest and must come before anything is drawn.
    assert page.index("js/boot.js") < page.index("css/themes.css") < page.index("<body")


def test_match_device_starts_from_a_real_theme(client):
    client.put("/api/settings", json={"ui_theme": "auto"})
    tag = html_tag(client.get("/").get_data(as_text=True))
    assert 'data-theme="midnight"' in tag and 'data-theme-choice="auto"' in tag


@pytest.mark.parametrize("payload", [
    {"ui_theme": "neon"}, {"ui_layout": ""}, {"ui_layout": None}, {"ui_theme": ["dusk"]},
    {"ui_theme": '"><script>alert(1)</script>'},
])
def test_unknown_choice_is_refused(client, payload):
    r = client.put("/api/settings", json=payload)
    assert r.status_code == 400 and "must be one of" in r.get_json()["error"]


def test_a_choice_this_version_does_not_know_falls_back(app, client):
    """After a rollback, or restoring a backup from a newer version."""
    with sqlite3.connect(app.config["DB_PATH"]) as db:
        db.execute("UPDATE settings SET value = '\"><b>x' WHERE key = 'ui_theme'")
        db.execute("DELETE FROM settings WHERE key = 'ui_layout'")
    page = client.get("/").get_data(as_text=True)
    assert 'data-theme="midnight"' in html_tag(page) and 'data-layout="studio"' in html_tag(page)
    assert "<b>x" not in page


def test_saving_other_settings_leaves_the_look_alone(client):
    client.put("/api/settings", json={"ui_layout": "cards", "ui_theme": "dusk"})
    client.put("/api/settings", json={"benchmark_isa": "4.1"})
    s = client.get("/api/settings").get_json()["data"]
    assert (s["ui_layout"], s["ui_theme"]) == ("cards", "dusk")


def test_the_look_is_in_backups_and_older_backups_still_restore(client):
    client.put("/api/settings", json={"ui_layout": "desk", "ui_theme": "carbon"})
    backup = client.get("/api/backup").get_json()
    client.put("/api/settings", json={"ui_layout": "cards", "ui_theme": "dusk"})
    assert client.post("/api/restore", json=backup).status_code == 200
    s = client.get("/api/settings").get_json()["data"]
    assert (s["ui_layout"], s["ui_theme"]) == ("desk", "carbon")
    tables = backup["tables"]
    tables["settings"] = [r for r in tables["settings"] if not r["key"].startswith("ui_")]
    assert client.post("/api/restore", json=backup).status_code == 200
    s = client.get("/api/settings").get_json()["data"]
    assert (s["ui_layout"], s["ui_theme"]) == ("studio", "midnight")


# --- the files match the list ---------------------------------------------- #
def test_each_layout_and_theme_has_its_styles():
    layouts = (STATIC / "css" / "layouts.css").read_text()
    style = (STATIC / "css" / "style.css").read_text()
    for name in appearance.LAYOUTS:
        assert f'[data-layout="{name}"]' in layouts and f".thumb-{name}" in style
    assert set(re.findall(r'data-theme="(\w+)"', THEMES_CSS)) == set(REAL_THEMES)


def test_nothing_the_strict_csp_would_block():
    """style-src and script-src are 'self': no inline styles, scripts or handlers."""
    for path in [*TEMPLATES.glob("*.html"), *(STATIC / "js").glob("*.js")]:
        text = path.read_text()
        assert not re.search(r"\sstyle=[\"']", text), path.name
        assert not re.search(r"\son[a-z]+=[\"']", text), path.name
        assert "<style" not in text and "<script>" not in text, path.name


def test_no_external_requests():
    for path in [*TEMPLATES.glob("*.html"), *STATIC.rglob("*.css"), *STATIC.rglob("*.js")]:
        text = re.sub(r"http://www\.w3\.org/\S+", "", path.read_text())
        text = re.sub(r"<a [^>]*>", "", text)  # a link is followed only if clicked
        assert not re.search(r"(src|href|url|import)[=(\s]+[\"']?(https?:)?//", text), path.name


@pytest.mark.parametrize("name, wanted", [("midnight", "archivo"), ("terminal", "jetbrains-mono")])
def test_the_page_preloads_the_font_its_theme_uses(client, name, wanted):
    client.put("/api/settings", json={"ui_theme": name})
    page = client.get("/").get_data(as_text=True)
    assert re.findall(r'rel="preload" href="(/static/fonts/[^"]+)"', page) == [f"/static/fonts/{wanted}.woff2"]
    r = client.get(f"/static/fonts/{wanted}.woff2")
    assert r.status_code == 200 and r.mimetype == "font/woff2" and r.data[:4] == b"wOF2"


def test_terminal_rules_cannot_reach_another_theme():
    css = re.sub(r"/\*.*?\*/", "", (STATIC / "css" / "terminal.css").read_text(), flags=re.S)
    css = re.sub(r"@font-face\s*\{[^}]*\}", "", css)
    selectors = [s.strip() for s in re.findall(r"([^{}]+)\{", css) if not s.strip().startswith("@media")]
    assert len(selectors) > 60
    for selector in selectors:
        # Commas inside :is(...) don't start a new selector.
        for part in re.split(r",\s*(?![^()]*\))", selector):
            assert part.strip().startswith(':root[data-theme="terminal"]'), part


# --- theme colours ---------------------------------------------------------- #
def theme(name: str) -> dict[str, str]:
    """All hex variables a theme sets, from every block that names it."""
    out: dict[str, str] = {}
    for selector, body in re.findall(r"([^{}]+)\{([^{}]*)\}", re.sub(r"/\*.*?\*/", "", THEMES_CSS, flags=re.S)):
        if f'"{name}"' in selector:
            out.update(re.findall(r"--([\w-]+):\s*(#[0-9a-f]{6})", body))
    return out


def linear(colour: str) -> list[float]:
    rgb = [int(colour[i:i + 2], 16) / 255 for i in (1, 3, 5)]
    return [c / 12.92 if c <= .04045 else ((c + .055) / 1.055) ** 2.4 for c in rgb]


def contrast(a: str, b: str) -> float:
    la, lb = sorted((sum(k * c for k, c in zip((.2126, .7152, .0722), linear(x), strict=True))
                     for x in (a, b)), reverse=True)
    return (la + .05) / (lb + .05)


def mix(top: str, under: str, share: float) -> str:
    """CSS color-mix(in oklab, top share, under)."""
    def lab(c):
        r, g, b = linear(c)
        lms = [(.4122214708 * r + .5363325363 * g + .0514459929 * b) ** (1 / 3),
               (.2119034982 * r + .6806995451 * g + .1073969566 * b) ** (1 / 3),
               (.0883024619 * r + .2817188376 * g + .6299787005 * b) ** (1 / 3)]
        return [.2104542553 * lms[0] + .7936177850 * lms[1] - .0040720468 * lms[2],
                1.9779984951 * lms[0] - 2.4285922050 * lms[1] + .4505937099 * lms[2],
                .0259040371 * lms[0] + .7827717662 * lms[1] - .8086757660 * lms[2]]
    L, A, B = (share * x + (1 - share) * y for x, y in zip(lab(top), lab(under), strict=True))
    lms = [(L + .3963377774 * A + .2158037573 * B) ** 3, (L - .1055613458 * A - .0638541728 * B) ** 3,
           (L - .0894841775 * A - 1.2914855480 * B) ** 3]
    rgb = [4.0767416621 * lms[0] - 3.3077115913 * lms[1] + .2309699292 * lms[2],
           -1.2684380046 * lms[0] + 2.6097574011 * lms[1] - .3413193965 * lms[2],
           -.0041960863 * lms[0] - .7034186147 * lms[1] + 1.7076147010 * lms[2]]
    enc = [12.92 * c if c <= .0031308 else 1.055 * c ** (1 / 2.4) - .055 for c in (max(0, min(1, x)) for x in rgb)]
    return "#" + "".join(f"{round(c * 255):02x}" for c in enc)


def test_contrast_helpers():
    assert contrast("#000000", "#ffffff") == pytest.approx(21)
    assert contrast("#777777", "#ffffff") == pytest.approx(4.48, abs=.01)
    assert mix("#ffffff", "#000000", 1) == "#ffffff"
    assert mix("#ffffff", "#000000", .5) == "#636363"  # what browsers give


@pytest.mark.parametrize("name", REAL_THEMES)
def test_theme_text_is_readable(name):
    """WCAG AA: at least 4.5:1 for text, on each ground that text is put on."""
    t = theme(name)
    # The page's own colours, then the hero's, which take the same names inside it.
    page = {k: v for k, v in t.items() if not k.startswith("h-")}
    hero = {**page, **{k[2:]: v for k, v in t.items() if k.startswith("h-")}}
    hero.update(surface=hero["bg"], **{"ink-3": hero["ink-2"], "accent-text": hero["accent"]})
    low = []
    for where, c in (("page", page), ("hero", hero)):
        surface = c["surface"]
        hover = mix(c["ink"], surface, .05)
        soft = {k: mix(c[k], surface, share) for k, share in
                (("accent", .17), ("pos", .13), ("neg", .13), ("warn", .14))}
        button = mix(c["ink"], c["raised"], .14)
        seg = mix(c["ink"], surface, .09)
        pairs = [(ink, ground) for ink in ("ink", "ink-2", "accent-text", "pos", "neg")
                 for ground in (c["bg"], surface, hover)]
        pairs += [("ink-3", surface), ("ink", c["raised"]), ("ink-2", c["raised"]), ("ink", button),
                  ("ink-2", seg), ("accent-ink", c["accent"]),
                  ("accent-ink", mix(c["accent"], c["ink"], .86)), ("ink", soft["accent"]),
                  ("ink-2", soft["accent"])]
        if where == "page":
            pairs += [("warn", surface), ("warn", hover), ("ink", soft["warn"]), ("warn", soft["warn"]),
                      ("pos", soft["pos"]), ("neg", soft["neg"]), ("bg", c["ink"]), ("bg", c["neg"])]
        low += [f"{where}: {ink} {c[ink]} on {ground} is {contrast(c[ink], ground):.2f}"
                for ink, ground in pairs if contrast(c[ink], ground) < 4.5]
    assert not low


@pytest.mark.parametrize("name", REAL_THEMES)
def test_themes_define_the_same_colours(name):
    extra = {"signature", "on-signature"} if name == "terminal" else set()
    assert set(theme(name)) == set(theme("midnight")) | extra


def test_terminal_contrast():
    """The theme's own, stricter promise: body text at 7:1 and everything else it
    writes in at 4.5:1, on each of its three greens."""
    t = theme("terminal")
    for ground in (t["bg"], t["surface"], t["raised"]):
        assert contrast(t["ink"], ground) >= 7
        for name in ("ink-2", "accent", "signature", "pos", "warn", "neg"):
            assert contrast(t[name], ground) >= 4.5, (name, ground)
    # The amber button: resting on a panel, hovered (12% fill), and solid.
    assert contrast(t["signature"], mix(t["signature"], t["surface"], .12)) >= 4.5
    assert contrast(t["on-signature"], t["signature"]) >= 4.5
    # Tag text on every tinted tag.
    for name in ("c1", "c2", "c4", "c6", "c8", "ink-2", "pos", "neg", "warn"):
        assert contrast(t["ink"], mix(t[name], t["surface"], .13)) >= 4.5, name
