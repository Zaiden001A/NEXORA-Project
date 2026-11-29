"""Number formatting. Currency and digit grouping come from the organization's profile (set per request)."""
import contextvars

CURRENCY = contextvars.ContextVar("currency", default={"symbol": "\u20b9", "style": "indian"})


def set_currency(symbol="\u20b9", style="indian"):
    return CURRENCY.set({"symbol": symbol, "style": style})


def money(v):
    if v is None:
        return "n/a"
    c = CURRENCY.get()
    s, a, sym = "-" if v < 0 else "", abs(v), c["symbol"]
    if c["style"] == "indian":
        if a >= 1e7: return f"{s}{sym}{a/1e7:,.2f} Cr"
        if a >= 1e5: return f"{s}{sym}{a/1e5:,.2f} L"
        return f"{s}{sym}{a:,.0f}"
    if a >= 1e9: return f"{s}{sym}{a/1e9:,.2f}B"
    if a >= 1e6: return f"{s}{sym}{a/1e6:,.2f}M"
    if a >= 1e4: return f"{s}{sym}{a/1e3:,.1f}K"
    return f"{s}{sym}{a:,.0f}"


def pct(v, signed=False):
    if v is None: return "n/a"
    return f"{v*100:+.1f}%" if signed else f"{v*100:.1f}%"


def pts(v):
    return "n/a" if v is None else f"{v*100:+.1f} points"


def num(v):
    return "n/a" if v is None else f"{v:,.0f}"


def times(v):
    return "n/a" if v is None else f"{v:.2f}x"


def by_format(kind, v):
    return {"money": money, "pct": pct, "int": num, "times": times}.get(kind, lambda x: f"{x:,.2f}")(v)
