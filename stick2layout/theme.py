# SPDX-FileCopyrightText: 2026 stick2layout contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Follow the desktop theme with the pip-installed Qt, which has no KDE/GNOME integration plugin.

KDE: colours from ~/.config/kdeglobals (the active colour scheme) and its icon theme.
Elsewhere: Qt's reported light/dark preference picks a light or dark Fusion palette.
"""
import configparser
import os
from pathlib import Path

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QColor, QIcon, QPalette

_applied = False


def _kdeglobals():
    """Read the active KDE palette when available, falling back to Qt on missing or invalid data."""
    path = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "kdeglobals"
    if not path.is_file():
        path = Path.home() / ".config" / "kdeglobals"
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    try:
        parser.read(path, encoding="utf-8")
    except (OSError, configparser.Error, UnicodeError):
        return None
    return parser if parser.has_section("Colors:Window") else None


def _rgb(parser, section, key):
    try:
        r, g, b = (int(v) for v in parser.get(section, key).split(",")[:3])
        return QColor(r, g, b)
    except (configparser.Error, ValueError):
        return None


def _palette(window, window_text, base, alt_base, text, button, button_text, highlight, highlighted_text,
             tooltip, tooltip_text, link, inactive):
    p = QPalette()
    R, G = QPalette.ColorRole, QPalette.ColorGroup
    for role, colour in [(R.Window, window), (R.WindowText, window_text), (R.Base, base),
                         (R.AlternateBase, alt_base), (R.Text, text), (R.Button, button),
                         (R.ButtonText, button_text), (R.Highlight, highlight),
                         (R.HighlightedText, highlighted_text), (R.ToolTipBase, tooltip),
                         (R.ToolTipText, tooltip_text), (R.Link, link), (R.PlaceholderText, inactive),
                         (R.BrightText, QColor("#ff5050"))]:
        p.setColor(role, colour)
    dark = window.lightness() < 128
    p.setColor(R.Light, button.lighter(150 if dark else 120))
    p.setColor(R.Midlight, button.lighter(125 if dark else 110))
    p.setColor(R.Mid, button.darker(130))
    p.setColor(R.Dark, button.darker(160))
    p.setColor(R.Shadow, QColor(0, 0, 0))
    for role in (R.WindowText, R.Text, R.ButtonText):
        p.setColor(G.Disabled, role, inactive)
    p.setColor(G.Disabled, R.Highlight, button.darker(115))
    return p


def _kde_palette(k):
    c = lambda section, key: _rgb(k, section, key)
    try:
        return _palette(
            c("Colors:Window", "BackgroundNormal"), c("Colors:Window", "ForegroundNormal"),
            c("Colors:View", "BackgroundNormal"), c("Colors:View", "BackgroundAlternate"),
            c("Colors:View", "ForegroundNormal"), c("Colors:Button", "BackgroundNormal"),
            c("Colors:Button", "ForegroundNormal"), c("Colors:Selection", "BackgroundNormal"),
            c("Colors:Selection", "ForegroundNormal"),
            c("Colors:Tooltip", "BackgroundNormal") or c("Colors:Window", "BackgroundNormal"),
            c("Colors:Tooltip", "ForegroundNormal") or c("Colors:Window", "ForegroundNormal"),
            c("Colors:View", "ForegroundLink") or QColor("#3daee9"),
            c("Colors:View", "ForegroundInactive") or QColor("#a1a9b1"))
    except (AttributeError, TypeError):
        return None


def _dark_palette():
    return _palette(QColor(45, 45, 48), QColor(230, 230, 230), QColor(30, 30, 32), QColor(38, 38, 41),
                    QColor(230, 230, 230), QColor(55, 55, 59), QColor(230, 230, 230), QColor(61, 142, 201),
                    QColor(255, 255, 255), QColor(55, 55, 59), QColor(230, 230, 230), QColor(90, 170, 240),
                    QColor(140, 140, 145))


def _icon_theme(k, dark):
    """Choose an installed icon theme when Qt has only its fallback theme."""
    if not QIcon.themeName() or QIcon.themeName() == "hicolor":
        wanted = []
        if k is not None and k.has_option("Icons", "Theme"):
            wanted.append(k.get("Icons", "Theme"))
        wanted += ["breeze-dark", "Adwaita", "breeze"] if dark else ["breeze", "Adwaita", "breeze-dark"]
        roots = [Path(p) for p in QIcon.themeSearchPaths()] + [Path("/usr/share/icons")]
        for name in wanted:
            if any((root / name / "index.theme").is_file() for root in roots):
                QIcon.setThemeName(name)
                break


def apply(app, force=False):
    """Fusion style with the desktop's palette and icon theme. Safe to call more than once."""
    global _applied
    if _applied and not force:
        return
    _applied = True
    app.setStyle("Fusion")
    k = _kdeglobals()
    palette = _kde_palette(k) if k is not None else None
    if palette is None and app.styleHints().colorScheme() == Qt.ColorScheme.Dark:
        palette = _dark_palette()
    if palette is None:
        palette = app.style().standardPalette()
    app.setPalette(palette)
    _icon_theme(k, app.palette().window().color().lightness() < 128)
    if not force:
        app.styleHints().colorSchemeChanged.connect(lambda _scheme: apply(app, force=True))
