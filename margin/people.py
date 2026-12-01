"""Author names, compared loosely.

Sources write the same person differently: OpenAlex and arXiv give "Jane A. Smith", PubMed and Europe PMC give
"Smith JA". For papers that carry OpenAlex author IDs we match on the ID, which is exact. For papers without IDs
we fall back to surname plus initials, which is a guess: a common name can belong to several people, so these
matches are shown to the reader as "possible match"."""
from __future__ import annotations

import re
import unicodedata


def _plain(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c))


def parse(name) -> tuple[str, str] | None:
    """(surname, initials), both lower case with spaces and hyphens removed from the surname. None if there is
    no initial to go on (a lone surname is too vague to match)."""
    s = _plain(str(name or "")).strip()
    if not s:
        return None
    if "," in s:                                           # "Smith, Jane A."
        sur, giv = s.split(",", 1)
        surname_tokens = re.findall(r"[A-Za-z][A-Za-z'\-]*", sur)
        given = re.findall(r"[A-Za-z][A-Za-z'\-]*", giv)
        initials = "".join(p[0] for g in given for p in g.split("-") if p)
    else:
        toks = re.findall(r"[A-Za-z][A-Za-z'\-]*", s)
        if len(toks) >= 2 and toks[-1].isupper() and len(toks[-1]) <= 3:      # "Smith JA"
            surname_tokens, initials = [t for t in toks[:-1] if not t[0].islower()] or toks[:-1], toks[-1]
        elif len(toks) >= 2:                                                  # "Jane A. Smith"
            surname_tokens = toks[-1:]
            initials = "".join(p[0] for g in toks[:-1] if not g[0].islower() for p in g.split("-") if p)
        else:
            return None
    surname = re.sub(r"[\s\-']", "", "".join(surname_tokens)).lower()
    initials = initials.lower()
    return (surname, initials) if surname and initials else None


def same_person_maybe(a: tuple[str, str], b: tuple[str, str]) -> bool:
    """Same surname, same first initial, and no clash between further initials (J vs JA is fine, JA vs JB is not)."""
    if a[0] != b[0] or a[1][0] != b[1][0]:
        return False
    x, y = a[1], b[1]
    return x.startswith(y) or y.startswith(x)
