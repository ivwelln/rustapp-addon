"""Small Telegram HTML helpers. Escape external text before mixing it with markup."""

import math
import re
from datetime import datetime
from html import escape

from app.services.moderation.patterns.autoregistration import MSK


def text(value: object, limit: int = 80) -> str:
    raw = " ".join(str(value).split()) if value is not None else ""
    if len(raw) > limit:
        raw = raw[: limit - 1].rstrip() + "…"
    return escape(raw, quote=False) or "—"


def number(value: int | float) -> str:
    if not math.isfinite(value):
        return "—"
    if 0 < value < 0.1:
        return "менее 0,1"
    return f"{value:.1f}".removesuffix(".0").replace(".", ",")


def count(value: int) -> str:
    return f"{value:,}".replace(",", "\u202f")


def reason_text(value: str) -> str:
    # Only shorten measured quantities, not dates, item names, IDs or IP addresses.
    raw = re.sub(
        r"(?<![\w.])\d+\.\d+(?=\s*(?:%|(?:м|с|ч|мин)\b))", lambda m: number(float(m[0])), value
    )
    return text(raw, 500)


def table(rows: list[tuple[str, ...]]) -> str:
    """Plain text columns; pad before HTML escaping to preserve alignment."""
    widths = [max(map(len, col)) for col in zip(*rows, strict=True)]
    lines = [
        "  ".join(
            value.rjust(w) if i == len(row) - 1 else value.ljust(w)
            for i, (value, w) in enumerate(zip(row, widths, strict=True))
        )
        for row in rows
    ]
    return "<pre>" + escape("\n".join(lines), quote=False) + "</pre>"


def registration_period(start_s: int, end_s: int) -> str:
    start = datetime.fromtimestamp(start_s, MSK)
    end = datetime.fromtimestamp(end_s, MSK)
    right = end.strftime("%H:%M:%S" if start.date() == end.date() else "%d.%m.%Y %H:%M:%S")
    return f"{start:%d.%m.%Y %H:%M:%S}–{right} МСК"
