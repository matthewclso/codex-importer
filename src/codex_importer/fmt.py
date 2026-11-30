"""Small text formatting helpers."""

from __future__ import annotations

import datetime as dt


def clip(text: str, width: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= width else text[: max(1, width - 1)] + "…"


def plural(n: int, word: str) -> str:
    return f"{n} {word}{'s' * (n != 1)}"


def size(n: int | None) -> str:
    if n is None:
        return "-"
    value = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return str(n)


def timestamp(ts: float | None) -> str:
    return dt.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M") if ts else "-"


def ago(ts: float | None, now: dt.datetime | None = None) -> str:
    """A short, friendly 'when': 5 min ago, 3 h ago, yesterday, Mon, Nov 26, Nov 26 2025."""
    if not ts:
        return "-"
    when = dt.datetime.fromtimestamp(ts)
    now = now or dt.datetime.now()
    seconds = (now - when).total_seconds()
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{int(seconds // 60)} min ago"
    if when.date() == now.date():
        return f"{int(seconds // 3600)} h ago"
    days = (now.date() - when.date()).days
    if days == 1:
        return "yesterday"
    if days < 7:
        return when.strftime("%A")
    if when.year == now.year:
        return when.strftime("%b %-d")
    return when.strftime("%b %-d %Y")
