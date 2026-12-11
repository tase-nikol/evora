"""Rewrite links that leave docs/ (e.g. ../README.md) to GitHub URLs."""
import re

BASE = "https://github.com/tase-nikol/evora/blob/main/"
PATTERN = re.compile(r"\]\(\.\./([^)\s]+)\)")


def on_page_markdown(markdown, **_kwargs):
    return PATTERN.sub(lambda m: f"]({BASE}{m.group(1)})", markdown)
