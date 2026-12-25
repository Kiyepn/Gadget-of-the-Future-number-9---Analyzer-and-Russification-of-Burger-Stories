# brain/launcher_theme.py
"""Палитры лаунчера «Гаджет Будущего» и нормализация имени темы.

Тема меняет оформление самого лаунчера (фон, карточки, акцент), а не только
карточки перевода. Модуль не зависит от Tk: здесь живут только данные и чистые
функции, а актуальные цвета окна хранит gui_launcher (см. apply_theme).
"""

DEFAULT_THEME = "violet"

THEMES = {
    "violet": {
        "bg": "#12121a", "card": "#1c1c28", "border": "#2a2a3a",
        "text": "#e6e6ef", "muted": "#8a8aa0",
        "accent": "#7c3aed", "accent_hover": "#8f52ff",
    },
    "blue": {
        "bg": "#0e1621", "card": "#16222f", "border": "#233648",
        "text": "#e4eef7", "muted": "#8aa0b4",
        "accent": "#2563eb", "accent_hover": "#3b82f6",
    },
    "green": {
        "bg": "#0f1714", "card": "#17251f", "border": "#264034",
        "text": "#e4f2ea", "muted": "#8cb09c",
        "accent": "#16a34a", "accent_hover": "#22c55e",
    },
    "orange": {
        "bg": "#1a1410", "card": "#251b14", "border": "#3d2b1e",
        "text": "#f5e9dd", "muted": "#b39a83",
        "accent": "#ea580c", "accent_hover": "#f97316",
    },
    "crimson": {
        "bg": "#1a1013", "card": "#251519", "border": "#3d2229",
        "text": "#f7e4e8", "muted": "#b4878f",
        "accent": "#dc2626", "accent_hover": "#ef4444",
    },
    "mono": {
        "bg": "#101012", "card": "#1a1a1d", "border": "#2c2c31",
        "text": "#e8e8ea", "muted": "#9a9aa2",
        "accent": "#6b7280", "accent_hover": "#9ca3af",
    },
}

THEME_LABELS = {
    "Фиолетовая": "violet",
    "Синяя": "blue",
    "Зелёная": "green",
    "Оранжевая": "orange",
    "Багровая": "crimson",
    "Монохромная": "mono",
}
THEME_KEYS = {v: k for k, v in THEME_LABELS.items()}

#: Ключ палитры -> имя модульной глобальной переменной в gui_launcher.
PALETTE_GLOBALS = {
    "bg": "BG",
    "card": "CARD",
    "border": "CARD_BORDER",
    "text": "TEXT",
    "muted": "MUTED",
    "accent": "ACCENT",
    "accent_hover": "ACCENT_HOVER",
}


def normalize_theme_name(name):
    """Фактическое имя темы: неизвестное/пустое значение -> «violet»."""
    name = str(name or DEFAULT_THEME).strip().lower()
    return name if name in THEMES else DEFAULT_THEME


def theme_palette(name):
    """Копия палитры темы (для неизвестного имени — палитра violet)."""
    return dict(THEMES[normalize_theme_name(name)])


def theme_globals(name):
    """Палитра в виде ``{ИМЯ_ГЛОБАЛА: цвет}`` для gui_launcher.apply_theme()."""
    palette = theme_palette(name)
    return {variable: palette[key] for key, variable in PALETTE_GLOBALS.items()}
