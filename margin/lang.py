"""Is a paper in English? Margin starts in England, so only English papers are alerted.

Order of evidence:
  1. A language tag from the source (OpenAlex, PubMed and Europe PMC give one). A paper tagged with any non-English
     language and not English is dropped; one tagged with both is kept (it has an English abstract).
  2. The title. A paper can be tagged English because its abstract is translated while its title is still in another
     language. A title with several Portuguese, Spanish, French, German or Italian function words is treated as not English.
  3. With no tag at all (arXiv), the text decides, but only on positive evidence: a non-Latin script, or several
     other-language function words outnumbering English ones. English is never dropped for lacking common words.
"""
from __future__ import annotations

import re

from .text import tokens

_ENGLISH_TAGS = {"en", "eng", "english"}
_EN = frozenset("the of and to is for with on by that this are from was were we at or which not it can has have been using study results".split())
_FOREIGN = frozenset("""de do da dos das em na nas nos para com uma pelo pela pelos pelas ao aos como mais
    el del los las por con sin una sobre entre
    des du les et dans pour avec sur une
    der die das und mit von zur zum ein eine bei nach
    il che della dei degli alla nel nei per le""".split()) - {"per", "die", "le"}


def _tags(language) -> set[str]:
    if not language:
        return set()
    parts = language if isinstance(language, (list, tuple, set)) else [language]
    return {t for p in parts for t in re.split(r"[^a-z]+", str(p).lower()) if t}


def _foreign_title(title: str) -> bool:
    toks = tokens(title)
    foreign = sum(t in _FOREIGN for t in toks)
    return foreign >= 2 and foreign > sum(t in _EN for t in toks)


def _prose_is_foreign(title: str, abstract: str) -> bool:
    """Only positive evidence counts: clearly non-Latin script, or several other-language function words that
    outnumber the English ones. Short or unusual English is never dropped for merely lacking common words."""
    text = f"{title} {abstract}"
    letters = [c for c in text if c.isalpha()]
    if letters and sum(ord(c) > 0x024F for c in letters) / len(letters) > 0.3:
        return True
    toks = tokens(text)[:120]
    foreign = sum(t in _FOREIGN for t in toks)
    return foreign >= 3 and foreign > sum(t in _EN for t in toks)


def is_english(language, title: str, abstract: str = "") -> bool:
    tags = _tags(language)
    if tags and not tags & _ENGLISH_TAGS:
        return False
    if _foreign_title(title):
        return False
    return True if tags else not _prose_is_foreign(title, abstract)
