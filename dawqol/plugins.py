"""Turn a plugin window title into "what is the user doing", and find the plugin's logo.

plugins.json has every maker's plugins, grouped by what they do. "|" separates other names for the
same plugin, and "#" stands for any version number. logos.json is written by tools/logos.py.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Pattern

log = logging.getLogger(__name__)
# What may stand next to a one-word name: "Serum FX", "Kontakt 8 Player", "Diva x64"
EXTRAS = frozenset(
    "by vst au aax clap ara x plugin player instrument effect fx demo trial free lite le se cm pro plus elements essential standard "
    "advanced studio editor live mono stereo quad ii iii iv mk mkii v".split()
)
_LATIN = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|\d+|#")
# The same with the capitals and small letters of all alphabets that have them. Other letters, like Japanese ones, are a word together
_BIG, _SMALL = (ascii + "".join(filter(kind, map(chr, range(0x80, 0x2000)))) for ascii, kind in (("A-Z", str.isupper), ("a-z", str.islower)))
_TOKEN = re.compile(rf"[{_BIG}]+(?=[{_BIG}][{_SMALL}])|[{_BIG}]?[{_SMALL}]+|[{_BIG}]+|\d+|#|[^\W\d_{_BIG}{_SMALL}]+")
OWN = "dawqol own"  # the makers in dawqol.com's list for plugins with a name that somebody gave them, like "dawqol own 1 Image-Line"
_NOT_HOSTED = re.compile(rf"{re.escape(OWN)} \d+(?: Image-Line)?")  # such a maker for one of FL Studio's own plugins, or for a name no list knows


@dataclass(frozen=True)
class Plugin:
    name: str
    category: str
    known: bool
    maker: str = ""


def built_in_list() -> dict:
    folder = Path(__file__).parent
    plugins, logos = (json.loads((folder / f"{name}.json").read_text(encoding="utf-8")) for name in ("plugins", "logos"))
    return {**plugins, "logos": logos}


def tokenize(text: str, words: Pattern = _TOKEN) -> List[str]:
    """"ValhallaDelay" -> ["valhalla", "delay"]; "Serum2" -> ["serum", "2"]"""
    return [t.lower() for t in words.findall(text)]


def compact(text: str) -> str:
    return "".join(tokenize(text))


def _version(word: str) -> bool:
    """Whether a number behind a plugin's name is its version, like the "4" of "Pro-Q 4". "64" is more often the "x64" of a title."""
    return word.isdigit() and len(word) <= 2 and word not in ("32", "64")


def clean_title(title: str, start: int = 0) -> str:
    """start is where a name with a "/" of its own ends."""
    title = title[:start] + title[start:].split("/", 1)[0]  # Live appends "/Track name"
    title = re.sub(r"\s*[\(\[][^\)\]]*[\)\]]", "", title)  # "(Insert 1)", "(x64)"
    title = re.sub(r"\s*#\d+$", "", title.strip())  # FL numbers duplicates
    title = re.sub(r"[_ ]x64$", "", title, flags=re.I)
    return title.strip()


class PluginDatabase:
    def __init__(self, custom: Optional[Dict[str, str]] = None, data: Optional[dict] = None):
        """custom maps plugin names to a category and wins over the list.

        data is the list from dawqol.com. Without it, the built-in one is used.
        """
        data = data or built_in_list()
        self.phrases: Dict[str, str] = {}
        self._keywords: Dict[str, str] = {}
        self._names: Dict[str, Plugin] = {}  # compact name -> plugin
        self._own: Dict[str, str] = {}  # compact name -> the category that somebody gave it
        self._logos: Dict[str, str] = dict(data["logos"])

        for category, entry in data["categories"].items():
            self.phrases[category] = entry["phrase"]
            entry["phrase"].index("{plugin}")  # a list without it is broken
            for word in entry["keywords"]:
                self._keywords[word] = category
        names: List[str] = []
        for maker, groups in data["makers"].items():
            for category, plugins in groups.items():
                self.phrases[category]  # so is one with an unknown category
                for spec in plugins:
                    display, *aliases = spec.split("|")
                    names += display, *aliases
                    for name in (display, *aliases):
                        self._names[compact(name)] = Plugin(display, category, True, maker)
        for name, category in (custom or {}).items():
            if category not in self.phrases:
                log.warning("Ignoring custom plugin %r: unknown category %r", name, category)
                continue
            listed = self._names.get(compact(name))
            self._names[compact(name)] = Plugin(name, category, True, listed.maker if listed else "")
            self._own[compact(name)] = category
        # "KORG Mono/Poly" at the start of a title, or behind its maker
        slashed = sorted((re.escape(name).replace(r"\#", r"\d+") for name in (*names, *(custom or {})) if "/" in name), key=len, reverse=True)
        self._slashed = re.compile(rf"[^/]*(?<![^\W_])(?:{'|'.join(slashed)})(?![^\W_])", re.I)

    def identify(self, title: str) -> Optional[Plugin]:
        slashed = self._slashed.match(title)
        cleaned = clean_title(title, slashed.end() if slashed else 0)
        tokens = tokenize(cleaned)
        if not tokens:
            return None
        # First the names with other letters than A to Z. For all others those letters aren't there: "Serum 合成器 2" is Serum 2
        latin = tokenize(cleaned, _LATIN)
        plugin = self._search(tokens, other_letters=True) or self._search(latin)
        if plugin:
            return plugin
        for token in latin:
            if token in self._keywords:
                return Plugin(cleaned, self._keywords[token], False)
        return Plugin(cleaned, "other", False)

    def whole(self, plugin: Plugin, title: str) -> bool:
        """Whether the plugin that identify() found is the whole title, for windows that may be named after a sample. No window has
        the name that somebody gave a plugin (an OWN maker's), so there its other names count too, with or without the version that
        _search() puts behind them: for FL Studio's own plugins and names that no list knows. FL never opens a hosted plugin in such
        a window (backends/windows.py _fl_class), so a look on one would only find samples there."""
        cleaned = clean_title(title)
        if compact(plugin.name) == compact(cleaned):
            return True
        if not _NOT_HOSTED.fullmatch(plugin.maker):
            return False  # "Choir" is a sample, although the list has it as another name of AVOX CHOIR, with a look on that or not
        words = tokenize(cleaned)
        found = self._find(words)
        if found:
            return found.name == plugin.name
        if len(words) < 2:
            return False
        found, last = self._find(words[:-1]), words[-1]  # "Fruity Reeverb" and the "2" of FL Studio's window
        return bool(found) and _version(last) and plugin.name == (found.name if found.name[-1].isdigit() else f"{found.name} {last}")

    def _search(self, tokens: List[str], other_letters: bool = False) -> Optional[Plugin]:
        # Longest run of whole words that is a known name, so "OTT" never
        # matches "Bottom" and "Ozone 11 Equalizer" beats "Ozone".
        for length in range(len(tokens), 0, -1):
            for start in range(len(tokens) - length + 1):
                end = start + length
                if other_letters and all(map(str.isascii, tokens[start:end])):
                    continue
                plugin = self._find(tokens[start:end])
                if not plugin or not self._fits(plugin, tokens[:start], tokens[start:end], tokens[end:]):
                    continue
                version = tokens[end] if end < len(tokens) else ""
                if _version(version) and not plugin.name[-1].isdigit():
                    return Plugin(f"{plugin.name} {version}", plugin.category, True, plugin.maker)  # "Pro-Q" + "4"
                return plugin
        return None

    def _find(self, words: List[str]) -> Optional[Plugin]:
        plugin, number = self._names.get("".join(words)), next((word for word in words if word.isdigit()), "")
        if not plugin and number:
            plugin = self._names.get("".join("#" if word.isdigit() else word for word in words))
        if not plugin:
            return None
        # A window can have another name than the list, like "Analog Lab V" for "Analog Lab" and "Ozone 11 Equalizer" for
        # "Ozone # Equalizer". Somebody's own words are under the list's one, as dawqol.com shows it: there without the "#".
        name = plugin.name.replace("#", number)
        own = self._own.get(compact(name)) or self._own.get(compact(plugin.name.replace("#", "")))
        return Plugin(name, own or plugin.category, True, plugin.maker)

    def _fits(self, plugin: Plugin, before: List[str], found: List[str], after: List[str]) -> bool:
        """Names like "Life" and "DeEsser" are ordinary words, so "Acme DeEsser" and "Life Coach" are other plugins."""
        maker = tokenize(plugin.maker)
        one_word = len(found) == 1 and found[0].isalpha()
        if (one_word or any(word in self._keywords for word in found)) and not all(word in maker for word in before):
            return False
        return not one_word or all(
            word.isdigit() or word in EXTRAS or word in maker or self._keywords.get(word) == plugin.category for word in after)

    def describe(self, plugin: Plugin) -> str:
        return self.phrases[plugin.category].replace("{plugin}", plugin.name)

    def logo(self, plugin: Plugin) -> str:
        """The logo's file name: for "Serum 2 FX" that of "Serum 2", else of "Serum", else the maker's."""
        words = plugin.name.split()
        names = [f"{plugin.maker}/{' '.join(words[:count])}" for count in range(len(words), 0, -1)]
        return next((self._logos[name] for name in (*names, plugin.maker) if name in self._logos), "")

    def daw_logo(self, daw: str) -> str:
        return self._logos.get(daw, "")
