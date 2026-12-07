"""Sources that are checkable proof of something, recognised from the link alone.

A Stuntman record link, https://stuntmanhq.xyz/a/<0x address>/t/<number>, points to a
signed practice trade anyone can open and check. A memory whose source is exactly such
a link is marked as that proof. Nothing here calls Stuntman: only the link's shape is
checked. A link that doesn't match exactly is an ordinary source.
"""
import re

STUNTMAN_TRADE = "stuntman_practice_trade"
LABELS = {STUNTMAN_TRADE: "Stuntman practice trade"}

# The whole source must be this link: https, this host, a 0x address of 40 hex
# characters and a whole number (digits only, no leading zeros), nothing before or after.
_STUNTMAN = re.compile(r"https://stuntmanhq\.xyz/a/0x[0-9a-fA-F]{40}/t/(?:0|[1-9][0-9]*)")


def kind_of(source) -> str | None:
    """The kind of proof a source is, or None when it's an ordinary source."""
    if isinstance(source, str) and _STUNTMAN.fullmatch(source):
        return STUNTMAN_TRADE
    return None


def describe(source) -> dict | None:
    """What results show for a source that is proof, or None when it isn't."""
    kind = kind_of(source)
    if kind is None:
        return None
    return {"kind": kind, "label": f"proof: {LABELS[kind]}", "url": source}
