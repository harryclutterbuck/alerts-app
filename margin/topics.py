"""Starter topics: ready-made alerts people can create in one click (/topics) and share by link.

The list lives in topics.json next to this file, so adding or editing a topic means changing that file and nothing else.
Each topic: slug (used in the web address), group, title, blurb, include (search terms, as typed on the sign-up page) and exclude."""
from __future__ import annotations

import json
import os
import re
from urllib.parse import urlencode

_PATH = os.path.join(os.path.dirname(__file__), "topics.json")


def load(path: str = _PATH) -> list[dict]:
    try:
        raw = json.load(open(path, encoding="utf-8"))
    except (OSError, ValueError):
        return []
    out, seen = [], set()
    for t in raw if isinstance(raw, list) else []:
        try:
            slug, inc = str(t["slug"]), [str(x) for x in t["include"]]
        except (KeyError, TypeError):
            continue
        if not re.fullmatch(r"[a-z0-9-]{1,60}", slug) or slug in seen or not inc:
            continue
        seen.add(slug)
        out.append({"slug": slug, "group": str(t.get("group", "Other")), "title": str(t.get("title", slug)),
                    "blurb": str(t.get("blurb", "")), "include": inc, "exclude": [str(x) for x in t.get("exclude", [])]})
    return out


def share_query(include, exclude=(), frequency=None) -> str:
    """The part of a web address that fills in the sign-up page: ?t=topic&t=topic&x=leave-out&f=weekly."""
    pairs = [("t", x) for x in list(include)[:10]] + [("x", x) for x in list(exclude)[:10]]
    if frequency in ("instant", "daily", "weekly"):
        pairs.append(("f", frequency))
    return urlencode(pairs)
