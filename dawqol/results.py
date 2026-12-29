"""What the Cleaner's last search found, as its page sees it: the lists, the folders, which copies could go, and what's picked.

Nothing in here touches a file. Whatever is picked, cleaner.py looks at each one again before it goes.
"""

from __future__ import annotations

import os
from collections import Counter, defaultdict
from dataclasses import dataclass
from functools import lru_cache
from itertools import combinations
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

from . import system
from .checks import alike
from .folders import Problem, fitting
from .search import DAY, LISTS, MATTERS, Folder, Found, Group, Item, above, called, spare

MOST_PAIRS = 3000  # of folders that are compared, the ones with the most in common first
SUGGESTED = {"audio", "midi", "pack", "leftover"}  # projects, pictures and texts are never picked by themselves
CHANGED = "The lists have changed since you selected these. Look at them once more."


@dataclass(frozen=True)
class Filter:
    """What the page looks for in a list. right: only what's right in the folder "at", not what's deeper. also: only copies of what's
    in that folder too."""
    kind: str = ""
    words: Tuple[str, ...] = ()
    at: Optional[Folder] = None
    right: bool = False
    also: Optional[Folder] = None
    suggested: bool = False


class Guard:
    """What's protected: files, and folders with everything in them. By where they really are, so it doesn't matter which folder
    of the page they're in."""

    def __init__(self, paths: Iterable[str] = ()):
        self._paths = set(map(self.key, paths))
        self._folders: Dict[str, bool] = {}

    @staticmethod
    def key(path: str) -> str:
        return system.key(path).lower().rstrip(os.sep)

    def holds(self, path: str) -> bool:
        """Whether a file or a folder is protected, or one that it's in."""
        if not self._paths:
            return False
        key = self.key(path)
        return key in self._paths or self._around(key.rpartition(os.sep)[0])

    def _around(self, folder: str) -> bool:
        if folder not in self._folders:
            self._folders[folder] = folder in self._paths or bool(folder) and self._around(folder.rpartition(os.sep)[0])
        return self._folders[folder]

    def __call__(self, item: Item) -> bool:
        return self.holds(item.path)


def under(item: Item, location: int, place: str) -> bool:
    return item.location == location and (not place or item.place.startswith(place + "/"))


class Results:
    def __init__(self, found: Found, guard: Guard, before: Optional["Results"] = None):
        """before: the search before this one. What somebody decided there about single files still counts: which copy stays, and what
        they took out."""
        self.found, self.guard = found, guard
        self._known: Dict[Any, Any] = {}  # what was worked out since the last change
        self._by_hand: Dict[str, Dict[int, bool]] = {}  # list -> the files that were picked or taken out by themselves, and whether they're picked now
        self._out: Set[Tuple[str, str]] = set()  # a list, and a file in it that isn't picked by itself any more
        self._stay: Set[str] = set()  # the copies that stay because somebody said so, also of searches that didn't find them
        if before:
            items, key = before.found.items, Guard.key
            touched = {(name, key(items[number].path)): on for name, those in before._by_hand.items() for number, on in those.items() if number in items}  # the others went
            self._out = {each for each in before._out if not touched.get(each)} | {each for each, on in touched.items() if not on}
            groups = before.found.groups.values()
            again = {key(items[number].path) for group in groups for number in group.copies} if before._stay else set()  # what counts there is what it says now
            self._stay = before._stay - again | {key(items[group.keep].path) for group in groups if group.chosen}
            for group in found.groups.values() if self._stay else ():
                kept = next((number for number in group.copies if key(found.items[number].path) in self._stay), None)
                if kept is not None:
                    group.keep, group.chosen = kept, True

    def fresh(self) -> None:
        """Something changed, so all that was worked out has to be again."""
        self._known = {}

    def _once(self, name: Any, work: Callable[[], Any]) -> Any:
        if name not in self._known:
            self._known[name] = work()
        return self._known[name]

    def item(self, number: Any) -> Item:
        item = self.found.items.get(number) if type(number) is int else None
        if not item:
            raise Problem("That isn’t in what the last search found. Search again.")
        return item

    def is_protected(self, number: int) -> bool:
        return self.guard(self.found.items[number])

    # Copies

    def extra(self, group: Group) -> List[int]:
        """The copies that could go."""
        return [number for number in group.copies if number != group.keep and not self.is_protected(number)]

    def groups(self) -> Dict[int, List[int]]:
        """group -> the copies that could go. Without the groups whose other copies are all protected: they'd come back with every
        search."""
        def work() -> Dict[int, List[int]]:
            extras = {number: self.extra(group) for number, group in self.found.groups.items()}
            return {number: extra for number, extra in extras.items() if extra}

        return self._once("groups", work)

    def held(self) -> Counter:
        """How many files that matter are in each folder, with everything below it."""
        def work() -> Counter:
            held: Counter = Counter()
            for (location, place), kinds in self.found.filled.items():
                count = sum(kinds[kind] for kind in MATTERS)
                for folder in (place, *above(place)):
                    held[location, folder] += count
            return held

        return self._once("held", work)

    def _spare(self) -> List[int]:
        """Copies that nobody would miss. A folder that has some of its files only here stays whole, and so does one that songs use. A copy
        that stays in it because somebody said so isn't only here, so the others in there are as spare as before."""
        items, held, noted, used, came, chosen = self.found.items, self.held(), self.found.noted, self.found.used, defaultdict(dict), Counter()
        for group in self.found.groups.values():
            stay = [group.keep]
            for number in group.copies:
                if number == group.keep:
                    continue
                for other in stay[:10]:
                    whole = spare(items[number], items[other])
                    if whole is not None:
                        came[items[number].location, whole][number] = other
                        break
                else:
                    stay.append(number)  # a kick can be in a kit, in that kit's copy, and as "ad lib" somewhere else, which is the one that's kept
            if group.chosen and group.keep not in used and items[group.keep].kind in MATTERS:
                chosen.update((items[group.keep].location, whole) for whole in {spare(items[group.keep], items[other]) for other in group.copies if other != group.keep} - {None})
        return [number for folder, twins in came.items() if sum(items[each].kind in MATTERS for each in twins) + chosen[folder] >= held[folder] and not any(each in used for each in twins)
                for number, other in twins.items() if number not in noted or other in noted]

    def suggested(self, name: str) -> Dict[int, None]:
        """What's safe enough to be picked by itself. Of old files that's none: only their owner knows what they're worth. And of
        copies it's none as long as nobody knows which ones the songs use."""
        def work() -> Dict[int, None]:
            found, numbers = self.found, []
            if name == "duplicates" and found.projects and not (found.away or found.missing or found.back):  # nor when some came back that aren't in here
                numbers = self._spare()
            if name == "packed":
                numbers = [number for number, each in found.packed.items() if each.spare]
            if name == "broken":
                numbers = [number for number, (level, _) in found.broken.items() if level == "broken"]
            return dict.fromkeys(number for number in numbers if found.items[number].kind in SUGGESTED and number not in found.used and not self.is_protected(number)
                                 and (not self._out or (name, Guard.key(found.items[number].path)) not in self._out))

        return self._once(("suggested", name), work)

    def choose(self, message: dict, at: Optional[Folder]) -> None:
        """Which copy stays: one of a group, or in every group the one in a folder."""
        found = self.found
        if at:
            for group in found.groups.values():
                here = [number for number in group.copies if under(found.items[number], *at)]
                group.chosen = group.chosen or bool(here)
                if here and group.keep not in here:
                    group.keep = next((number for number in here if found.items[number].folder == at), here[0])  # otherwise the best one, see Search.rank
            return
        item = self.item(message.get("id"))
        group = found.groups.get(found.group_of.get(item.id, 0))
        if not group:
            raise Problem("That isn’t one of several copies.")
        group.keep, group.chosen = item.id, True

    # The lists

    def listed(self, name: str) -> Dict[int, Any]:
        """All that could go of a list. What's protected can't, but it's there again when somebody takes that back."""
        def work() -> Dict[int, Any]:
            if name == "duplicates":
                return dict.fromkeys(number for extra in self.groups().values() for number in extra)
            return {number: each for number, each in getattr(self.found, name).items() if not self.is_protected(number)}

        return self._once(("listed", name), work)

    def matching(self, wanted: Filter) -> Callable[[int], bool]:
        items, groups, group_of = self.found.items, self.found.groups, self.found.group_of
        names = self._once("names", dict)  # number -> where words are looked for

        def fits(number: int) -> bool:
            item = items[number]
            if wanted.kind and item.kind != wanted.kind or wanted.at and not (item.folder == wanted.at if wanted.right else under(item, *wanted.at)):
                return False
            if wanted.also and not (number in group_of and any(under(items[copy], *wanted.also) for copy in groups[group_of[number]].copies if copy != number)):
                return False
            if wanted.words and number not in names:
                names[number] = alike(f"{os.path.basename(item.top)}/{item.place}")
            return all(word in names[number] for word in wanted.words)

        return fits

    def _fitting(self, name: str, wanted: Filter) -> List[int]:
        """What a filter takes of a list. Somebody can pick hundreds of folders one by one, so each is only asked for its own files."""
        def work() -> Dict[Folder, List[int]]:
            inside = defaultdict(list)
            for number in self.listed(name):
                item = self.found.items[number]
                for place in above(item.place):
                    inside[item.location, place].append(number)
            return inside

        some = self.suggested(name) if wanted.suggested else self._once(("inside", name), work).get(wanted.at, ()) if wanted.at else self.listed(name)
        return list(filter(self.matching(wanted), some))

    def picks(self, name: str, steps: Iterable[Tuple[bool, Any]]) -> Tuple[Dict[int, None], List[int]]:
        """The files that the page picked in a list. Each step takes some in or out again, by their numbers or by a filter, so for each
        file the last one that it's in counts. The copy that stays never is one of them. What a project uses only goes when it was
        picked by its number. Otherwise it's among the second ones here, which stay. A number that isn't in the list any more means
        nothing. One of another search means that the page shows something else."""
        steps = tuple(steps)
        before, answer = self._known.get(("picks", name)) or (None, None)  # a list, its folders and the count ask for the same
        if before == steps:
            return answer
        can, single = self.listed(name), {}  # number -> whether it was picked by itself
        for on, what in steps:
            many = isinstance(what, Filter)
            if not many and any(number not in self.found.numbers for number in what):
                raise Problem(CHANGED)
            for number in self._fitting(name, what) if many else [number for number in what if number in can]:
                if on:
                    single[number] = not many or single.get(number, False)
                else:
                    single.pop(number, None)
        used = self.found.used
        answer = {number: None for number, alone in single.items() if alone or number not in used}, [number for number, alone in single.items() if not alone and number in used]
        self._by_hand[name] = {number: number in answer[0] for _, what in steps if not isinstance(what, Filter) for number in what if number in self.found.items}
        self._known["picks", name] = steps, answer
        return answer

    def summary(self) -> dict:
        return self._once("summary", self._summary)

    def sizes(self, numbers: Iterable[int]) -> dict:
        sizes = [self.found.items[number].size for number in numbers]
        return {"count": len(sizes), "size": sum(sizes)}

    def _summary(self) -> dict:
        found = self.found
        swept = [item.touched for item in map(found.items.get, self.listed("old")) if item.swept and item.touched >= found.when - found.days * DAY]
        return {"when": found.when, "days": found.days, "files": sum(found.files.values()), "groups": len(self.groups()), "missing": found.missing, "full": found.full,
                **{name: getattr(found, name) for name in ("projects", "presets", "samplers", "beside", "unread", "skipped", "cloud", "online", "failing", "back")}, "away": [called(path) or path for path in found.away[:20]], "programs": len(found.programs),
                "closed": {"count": len(found.closed), "names": sorted(found.closed)[:3]},
                "left_out": [{"location": location, "path": place} for location, place in found.programs[:20]], "swept": {"count": len(swept), "when": int(max(swept, default=0))}, **self.lists()}

    def lists(self, at: Optional[Folder] = None, picked: Dict[str, Dict[int, None]] = {}) -> dict:
        """How much is in each list and could go, on the whole page or in a folder, and how many of those are picked."""
        found, sizes = self.found, self.sizes

        def work() -> Tuple[dict, Dict[str, List[int]]]:
            here = {name: self._fitting(name, Filter(at=at)) for name in found.looked}
            return {name: {**sizes(those), "kinds": dict(Counter(found.items[number].kind for number in those)), "suggested": sizes(self._fitting(name, Filter(at=at, suggested=True)))}
                    for name, those in here.items()}, here

        lists, here = self._once(("lists", at), work)
        return {"any": sizes({number for those in here.values() for number in those if number not in found.used}),
                "lists": {name: {**each, "picked": sum(number in picked.get(name, ()) for number in here[name])} for name, each in lists.items()}}

    def row(self, number: int, name: str = "", picked: Dict[str, Dict[int, None]] = {}) -> dict:
        """A file, as one of the lists shows it. picked: list -> what the page picked in it. "goes": it's picked in another one."""
        item, found = self.found.items[number], self.found
        level, why = found.broken.get(number, ("", ""))
        location, place = found.packed[number].folder if number in found.packed else (0, "")
        return {"id": number, "at": {"location": item.location, "path": item.place}, "size": item.size, "kind": item.kind,
                "last": int(item.last), "level": level, "why": why, "used": found.used.get(number, ""), "own": number in found.own, "protected": self.is_protected(number),
                "old": number in found.old, "swept": item.swept, "unpacked": {"location": location, "path": place} if location else None,
                "suggested": bool(name) and number in self.suggested(name), "picked": number in picked.get(name, ()),
                "goes": next((other for other, those in picked.items() if other != name and number in those), "")}

    def page(self, message: dict, wanted: Filter, picked: Dict[str, Dict[int, None]]) -> dict:
        """One list, a page at a time: "from" is where to go on. "count" and "size" are what a step with the same filter takes,
        "picked" how many of those are, and "needed" how many more fit, but a project uses them. With the "id" of a group, all of its copies."""
        name, begin, found, items = message.get("list"), max(0, message.get("from") or 0), self.found, self.found.items
        if name not in LISTS:
            raise Problem("There’s no such list.")
        fits = self.matching(wanted)
        if name == "duplicates" and message.get("id"):
            group = found.groups.get(message["id"])
            if not group:
                raise Problem("That isn’t in what the last search found. Search again.")
            copies = self._ordered(group, fits)
            return {"rows": fitting([self.row(number, name, picked) for number in copies[begin:begin + 400]]), "total": len(copies), "from": begin}
        orders = {"size": lambda number: (-items[number].size, items[number].place), "last": lambda number: (items[number].last, items[number].place),
                  "name": lambda number: (items[number].name.casefold(), number)}
        sort = message.get("sort") if message.get("sort") in orders else "size"

        def sorted_groups(here: List[int]) -> List[Group]:
            """Of a folder only the ones that something in there could go of: when all that's in there stays, they're about another folder."""
            some = dict.fromkeys(found.group_of[number] for number in here) if wanted.at and not wanted.also else [number for number in self.groups() if any(map(fits, found.groups[number].copies))]
            return sorted(map(found.groups.get, some), key=(lambda group: (-group.size * (len(group.copies) - 1), group.id)) if sort == "size" else lambda group: orders[sort](group.keep))

        asked = name, sort, wanted
        if self._known.get("asked") != asked:  # only the last one is kept: whoever goes on in a list asks the same again
            here = self._fitting(name, wanted)
            self._known.update(asked=asked, sorted=sorted_groups(here) if name == "duplicates" else sorted(here, key=orders[sort]), takes=[number for number in here if number not in found.used])
            self._known["sums"] = {**self.sizes(self._known["takes"]), "needed": len(here) - len(self._known["takes"])}
        rows, sums = self._known["sorted"], {**self._known["sums"], "picked": sum(number in picked.get(name, ()) for number in self._known["takes"])}
        if name != "duplicates":
            return {**sums, "rows": fitting([self.row(number, name, picked) for number in rows[begin:begin + 400]]), "total": len(rows), "from": begin}
        # One copy in 40 folders doesn't fill the page, and one with the longest names there are still fits into a message
        return {**sums, "groups": fitting([{"id": group.id, "size": group.size, "keep": group.keep, "count": len(group.copies),
                                            "copies": fitting([self.row(number, name, picked) for number in self._ordered(group, fits)[:40]], 60_000)} for group in rows[begin:begin + 200]]),
                "total": len(rows), "from": begin}

    @staticmethod
    def _ordered(group: Group, fits: Callable[[int], bool]) -> List[int]:
        """The one that stays first, then what somebody looks for."""
        return sorted(group.copies, key=lambda number: (number != group.keep, not fits(number)))

    # Folders

    def folders(self, at: Optional[Folder], begin: int, picked: Dict[str, Dict[int, None]]) -> dict:
        """Old files by folder: the ones right inside a folder ("at"), or first of all the locations, each with everything below it, and
        how many of those are picked."""
        rows, count = self._once(("folders", at), lambda: self._old_folders(at)), Counter(self._part(self.found.items[number].folder, at) for number in picked.get("old", ()))
        return {"old": fitting([{**row, "picked": count[row["at"]["location"], row["at"]["path"]]} for row in rows[begin:]]), "total": len(rows), "from": begin}

    @staticmethod
    def _part(folder: Folder, at: Optional[Folder]) -> Optional[Folder]:
        """The folder right inside another one ("at") that this one is, or is in."""
        if not at:
            return folder[0], ""
        start = at[1] + "/" if at[1] else ""
        if folder[0] != at[0] or not (folder[1] + "/").startswith(start):
            return None
        rest = folder[1][len(start):]
        return (folder[0], start + rest.split("/")[0]) if rest else None

    def _old_folders(self, at: Optional[Folder]) -> List[dict]:
        found, rows = self.found, {}
        for number in self.listed("old"):
            item = found.items[number]
            folder = self._part(item.folder, at)
            if folder:
                each = rows.setdefault(folder, {"at": {"location": folder[0], "path": folder[1]}, "count": 0, "size": 0, "last": 0, "of": 0, "projects": 0, "own": 0, "swept": 0})
                each["count"], each["size"], each["last"] = each["count"] + 1, each["size"] + item.size, max(each["last"], int(item.last))
                each["projects"], each["own"], each["swept"] = each["projects"] + (item.kind == "project"), each["own"] + (number in found.own), each["swept"] + item.swept
        for folder, kinds in found.filled.items():
            each = rows.get(self._part(folder, at) or (0, ""))
            if each:
                each["of"] += sum(kinds.values()) - kinds["leftover"]
        return sorted(rows.values(), key=lambda each: -each["size"])

    def twins(self, begin: int, picked: Dict[str, Dict[int, None]]) -> dict:
        """Pairs of folders that hold the same files, like a pack that was downloaded twice. "can" is how many a step takes that wants
        those of the first folder ("at") that are in the second one too ("also"), and "picked" how many of those are."""
        found, inner, rows = self.found, self._once("inner", self._inner), self._once("twins", self._twins)
        some = rows[begin:begin + 200]
        ones, sums = {(row["one"]["location"], row["one"]["path"]) for row in some}, []
        for those in (self.listed("duplicates"), picked.get("duplicates", ())):
            there: Dict[Folder, Counter] = defaultdict(Counter)  # folder -> group -> how many of those are in there
            for number in those:
                if number in found.used:
                    continue
                item = found.items[number]
                for place in above(item.place) if item.kind in MATTERS else ():
                    if (item.location, place) in ones:
                        there[item.location, place][found.group_of[number]] += 1
            sums.append(there)

        def count(there: Dict[Folder, Counter], row: dict) -> int:
            other = inner[row["other"]["location"], row["other"]["path"]]
            return sum(copies for group, copies in there.get((row["one"]["location"], row["one"]["path"]), {}).items() if group in other)

        return {"twins": fitting([{**row, "can": count(sums[0], row), "picked": count(sums[1], row)} for row in some]), "total": len(rows), "from": begin}

    def _inner(self) -> Dict[Folder, Counter]:
        """folder -> group -> how many of its copies are in there, however deep."""
        found, inner = self.found, defaultdict(Counter)
        for group in map(found.groups.get, self.groups()):
            for item in map(found.items.get, group.copies):
                for place in above(item.place) if item.kind in MATTERS else ():
                    inner[item.location, place][group.id] += 1
        return inner

    def _twins(self) -> List[dict]:
        """The first one of each pair, "one", has the files that can go, the other one those that stay. A pack that's there twice is one
        pair, not one for each of its folders: where all of a folder is in the other one too, it goes up as far as that stays true."""
        found, held, pairs, inner = self.found, self.held(), Counter(), self._once("inner", self._inner)
        for group in map(found.groups.get, self.groups()):
            copies = [found.items[number] for number in (group.keep, *(each for each in group.copies if each != group.keep)) if found.items[number].kind in MATTERS]
            pairs.update(combinations(list(dict.fromkeys(item.folder for item in copies))[:20], 2))
        used = Counter((item.location, place) for item in map(found.items.get, found.used) for place in above(item.place))
        free: Dict[Folder, Set[int]] = defaultdict(set)  # folder -> the groups with a copy in there that can go
        for item in (found.items[number] for number in self.listed("duplicates") if number not in found.used):
            for place in above(item.place):
                free[item.location, place].add(found.group_of[item.id])

        @lru_cache(maxsize=None)  # all pairs go up through the same folders
        def shared(one: Folder, other: Folder) -> int:
            return sum(count for group, count in inner[one].items() if group in inner[other])

        def apart(one: Folder, other: Folder) -> bool:
            """Whether none of the two is in the other one. What's in "Kicks/Best" is in "Kicks" anyway."""
            return one[0] != other[0] or not (one[1] + "/").startswith(other[1] + "/" if other[1] else "") and not (other[1] + "/").startswith(one[1] + "/" if one[1] else "")

        def whole(one: Folder, other: Folder) -> bool:
            return apart(one, other) and shared(one, other) == held[one]

        def stay(one: Folder, other: Folder) -> int:
            """How many of the copies that stay are in a folder, of those that another one has too."""
            return sum(under(found.items[found.groups[group].keep], *one) for group in inner[one] if group in inner[other])

        def up(folder: Folder) -> Folder:
            return folder[0], folder[1].rpartition("/")[0]

        rows: Dict[frozenset, dict] = {}
        for stays, goes in [pair for pair, _ in pairs.most_common() if apart(*pair)][:MOST_PAIRS]:
            one, other = (stays, goes) if not whole(goes, stays) and whole(stays, goes) else (goes, stays)
            at, there = one, other
            while at[1] and whole(at, there):
                there = next((each for each in (there, *((there[0], place) for place in above(there[1]))) if whole(up(at), each)), None)
                if not there:
                    break
                at = up(at)
                if held[at] > held[one]:  # a folder that only holds the next one says nothing new
                    one, other = at, there
            if frozenset((one, other)) in rows:
                continue
            if stay(one, other) > stay(other, one):
                one, other = other, one
            count = shared(one, other)
            if count > 2 and not free[one].isdisjoint(inner[other]):
                rows[frozenset((one, other))] = {
                    **{f"{name}{part}": value for name, folder in (("one", one), ("other", other)) for part, value in (
                        ("", {"location": folder[0], "path": folder[1]}), ("_files", held[folder]), ("_used", used[folder]))},
                    "count": count, "size": sum(found.groups[group].size * copies for group, copies in inner[one].items() if group in inner[other])}
        return sorted(rows.values(), key=lambda row: (row["count"] < min(row["one_files"], row["other_files"]), -row["size"]))

    # What changes

    def protect(self, guard: Guard) -> None:
        """What's protected now isn't in the lists any more. Of copies, the protected one stays."""
        self.guard, found = guard, self.found
        for number in filter(self.is_protected, found.group_of):
            group = found.groups[found.group_of[number]]
            if not self.is_protected(group.keep):
                group.keep = number
        self.fresh()

    def drop(self, numbers: Iterable[int], gone: bool = False) -> None:
        """Takes files out of what was found. gone: they aren't there any more."""
        found, less = self.found, set()  # folders that had more in them before
        for number in numbers:
            item = found.items[number]
            if gone:
                found.files[item.location] -= 1
                found.sizes[item.location] -= item.size
                found.filled[item.folder][item.kind] -= 1
                less.update((item.location, place) for place in above(item.place) if item.kind != "leftover")  # those of a Mac are in no pack
            for part in (found.packed, found.broken, found.old, found.used):
                part.pop(number, None)
            found.own.discard(number)
            group = found.groups.get(found.group_of.pop(number, 0))
            if group:
                group.copies.remove(number)
                if len(group.copies) < 2:
                    del found.groups[group.id]
                    for last in group.copies:
                        found.group_of.pop(last, None)
                elif group.keep == number:
                    group.keep, group.chosen = group.copies[0], False
        found.packed = {number: each for number, each in found.packed.items() if each.folder not in less}
        listed = {*found.group_of, *found.packed, *found.broken, *found.old}
        found.items = {number: item for number, item in found.items.items() if number in listed}
        found.used = {number: by for number, by in found.used.items() if number in listed}
        self.fresh()
