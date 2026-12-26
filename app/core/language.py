"""Hindi and Punjabi for the texts on the screen.

app/lang/texts.tsv has one line per text: English, Hindi, Punjabi, separated by tabs.
{} stands for a value that is taken over as it is. If the values come in another order in
the translation, it says {0}, {1} …; {0:t} translates the value too (a kind, a day).
Texts that are missing there stay English."""
import logging
import os
import re
from functools import lru_cache
from typing import Dict, List, Optional, Tuple

from app.config import resource_path

logger = logging.getLogger(__name__)

LANGUAGES = {"en": "English", "hi": "हिन्दी", "pa": "ਪੰਜਾਬੀ"}
COLUMN = {"hi": 1, "pa": 2}
_HOLE = re.compile(r"\{(\d*)(:t)?\}")
_TRIM = re.compile(r"([^A-Za-z0-9]*)(.*?)([\s:…]*)", re.S)

_exact: Dict[str, str] = {}
_patterns: List[Tuple[str, re.Pattern, str]] = []        # first words, expression, translation


def read_catalogue() -> List[List[str]]:
    path = os.path.join(resource_path("app", "lang"), "texts.tsv")
    with open(path, encoding="utf-8") as f:
        rows = [line.rstrip("\n").split("\t") for line in f
                if line.strip() and not line.startswith("#")]
    return [[c.replace("\\n", "\n") for c in r] for r in rows]


def set_language(code: Optional[str]):
    _exact.clear()
    _patterns.clear()
    _look_up.cache_clear()
    column = COLUMN.get(code or "en")
    if column is None:
        return
    try:
        rows = read_catalogue()
    except OSError:
        logger.exception("The translations could not be read")
        return
    for row in rows:
        if len(row) <= column or not row[column]:
            continue
        english, other = row[0], row[column]
        if "{}" not in english:
            _exact[english] = other
            continue
        words = "(.*?)".join(re.escape(part) for part in english.split("{}"))
        _patterns.append((english.split("{}")[0], re.compile(words, re.S), other))
    # The most exact first: "Cameras: {} of {}" before "Cameras: {}".
    _patterns.sort(key=lambda p: -len(p[1].pattern))


def active() -> bool:
    return bool(_exact)


def tr(text: str) -> str:
    """The text in the chosen language, or unchanged."""
    return _look_up(text) if _exact and text else text


@lru_cache(maxsize=8000)
def _look_up(text: str) -> str:
    found = _exact.get(text)
    if found is not None:
        return found
    bare = text.strip()
    if not re.search("[A-Za-z]{2}", bare):
        return text
    # "▶  Play", "Name:", "Add…", Qt's own "&Yes": the words in it are what counts.
    m = _TRIM.fullmatch(text)
    before, core, after = m.groups()
    for c in (core + after.strip(), core, core.replace("&", "")):
        if c in _exact:
            return before + _exact[c] + (after if c == core or "&" in core else "")
    for start, words, other in _patterns:
        if text.startswith(start):
            m = words.fullmatch(text)
            # "{}, {} to {}" would fit half the program: only with numbers and dates.
            if m and (len(re.sub(r"\\.|\(\.\*\?\)|[^A-Za-z]", "", words.pattern)) > 4
                      or re.search(r"\d", m.groups()[-1]) or text[0] == "["):
                return _fill(other, m.groups())
    if "\n" in bare:                                       # line by line
        return "\n".join(_look_up(line) for line in text.split("\n"))
    return text


def _fill(other: str, values) -> str:
    count = iter(range(len(values)))

    def value(m):
        i = int(m.group(1)) if m.group(1) else next(count)
        v = values[i] if i < len(values) else ""
        return ", ".join(_look_up(x) for x in v.split(", ")) if m.group(2) else v
    return _HOLE.sub(value, other)
