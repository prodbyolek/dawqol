"""Makes the two small fonts of Audio Monitor's windows: one weight each of Mona Sans, for its labels, and of Doto, for its numbers, with
only the letters that are needed there.

    python tools/native/fonts.py <a folder with MonaSans.ttf, MonaSans-OFL.txt, Doto.ttf and Doto-OFL.txt>

It needs fontTools. What goes in is from github.com/google/fonts: ofl/monasans at 8b0a1d0, ofl/doto at 638909b. The same files always give the
same fonts. Their licence, the SIL Open Font License, allows all of this, but it has to come along, and a font that was changed must not be
called Mona. So ours have names of their own."""

from __future__ import annotations

import sys
from pathlib import Path

from fontTools.subset import Options, Subsetter
from fontTools.ttLib import TTFont
from fontTools.varLib.instancer import instantiateVariableFont

HERE = Path(__file__).resolve().parent.parent.parent / "dawqol" / "fonts"
LETTERS = "".join(map(chr, range(32, 127))) + "ąćęłńóśźżĄĆĘŁŃÓŚŹŻäöüßéèñÄÖÜÉÈÑ−–·°±∞…≈“”’"
NUMBERS = "0123456789−–-+.,:%/#·° " + "ABCDEFGHLPSTUVabcdhklmnstuxz"  # with their units, and notes
FONTS = {  # which weight, how wide, how round
    "MonaSans": ("label", "dawqol Label", {"wght": 600, "wdth": 108}, LETTERS),
    "Doto": ("reading", "dawqol Reading", {"wght": 800, "ROND": 100}, NUMBERS),
}


def make(source: Path, name: str, family: str, axes: dict, letters: str) -> None:
    font = TTFont(source, recalcTimestamp=False)
    said = {number: str(font["name"].getName(number, 3, 1)) for number in (0, 13, 14)}  # whose it is, and its licence
    font = instantiateVariableFont(font, axes)
    options = Options(layout_features=["kern", "mark", "mkmk", "ccmp", "locl", "tnum"], hinting=False, notdef_outline=True, name_IDs=[], recalc_timestamp=False)
    options.drop_tables += ["STAT", "MVAR", "HVAR", "avar", "prep", "gasp"]
    subsetter = Subsetter(options)
    subsetter.populate(text=letters)
    subsetter.subset(font)
    names = {**said, 1: family, 2: "Regular", 3: f"{family}, made of {source.stem}", 4: family, 5: "Version 1.000", 6: family.replace(" ", "")}
    for number, text in sorted(names.items()):
        font["name"].setName(text, number, 3, 1, 0x409)
    font["OS/2"].usWeightClass, font["OS/2"].usWidthClass, font["OS/2"].fsSelection, font["head"].macStyle = 400, 5, 0x40, 0  # the only one of its family
    font.save(HERE / f"{name}.ttf")
    (HERE / f"{name}-OFL.txt").write_bytes((source.parent / f"{source.stem}-OFL.txt").read_bytes().replace(b"\r\n", b"\n"))
    print(f"{name}.ttf: {(HERE / f'{name}.ttf').stat().st_size:,} bytes, {len(font.getGlyphOrder())} letters")


if __name__ == "__main__":
    HERE.mkdir(exist_ok=True)
    for stem, how in FONTS.items():
        make(Path(sys.argv[1]) / f"{stem}.ttf", *how)
