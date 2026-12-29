from bisect import bisect_right
from dataclasses import dataclass, replace
import re
import secrets

SECOND = 1_000_000_000
MS = 1_000_000


def timestamp(ns: int, precision: int = 3) -> str:
    seconds, fraction = divmod(ns, SECOND)
    hours, seconds = divmod(seconds, 3600)
    minutes, seconds = divmod(seconds, 60)
    return f"{hours:02}:{minutes:02}:{seconds:02}." + f"{fraction:09}"[:precision]


def parse_time(value: str, *, xml: bool = False) -> int:
    match = re.fullmatch(r"([0-9]{2,}):([0-5][0-9]):([0-5][0-9])\.([0-9]{1,9})", value)
    if not match or (not xml and len(match[4]) != 3):
        raise ValueError("時刻は HH:MM:SS.mmm で入力してください。")
    h, m, s = map(int, match.groups()[:3])
    return ((h * 60 + m) * 60 + s) * SECOND + int(match[4].ljust(9, "0"))


def new_uid(reserved: set[int]) -> int:
    while True:
        uid = secrets.randbits(64)
        if uid and uid not in reserved:
            return uid


@dataclass(frozen=True)
class Chapter:
    uid: int
    start_ns: int
    title: str

    def label(self) -> str:
        return f"{timestamp(self.start_ns)}  {self.title}"


@dataclass(frozen=True)
class ChapterTimeline:
    """MKV segment timestamps and the selected video interval, in nanoseconds."""
    origin_ns: int
    container_ns: int
    reference_ns: int
    duration_ns: int
    reference_index: int

    def in_range(self, ns):
        return self.reference_ns <= ns < self.reference_ns + self.duration_ns

    def split(self, physical):
        editable = tuple(replace(c, start_ns=c.start_ns - self.reference_ns)
                         for c in physical if self.in_range(c.start_ns))
        return editable, tuple(c for c in physical if not self.in_range(c.start_ns))

    def combine(self, editable, outside):
        physical = [replace(c, start_ns=c.start_ns + self.reference_ns) for c in editable]
        physical.extend(outside)
        result = tuple(sorted(physical, key=lambda c: c.start_ns))
        ChapterModel.validate(result, self.container_ns)
        return result


class ChapterModel:
    def __init__(self, items: tuple[Chapter, ...] = (), *, reserved=()):
        self.reserved = frozenset(reserved)
        self.items = self.saved = items
        # An empty list after a manual deletion is not a new recording.
        self._first_add = not items

    @property
    def dirty(self) -> bool:
        return self.items != self.saved

    @staticmethod
    def validate(items: tuple[Chapter, ...], duration: int):
        if duration <= 0:
            raise ValueError("総時間が確定していません。")
        seen = set()
        previous = -1
        for item in items:
            if not 0 <= item.start_ns < duration:
                raise ValueError("開始時刻は0以上、総時間未満にしてください。")
            if item.start_ns // MS <= previous:
                raise ValueError("同じミリ秒に複数のチャプターは登録できません。")
            previous = item.start_ns // MS
            if not 0 < item.uid < 2**64 or item.uid in seen:
                raise ValueError("チャプターUIDが不正です。")
            seen.add(item.uid)
            if re.search(r"[\x00-\x08\x0b-\x1f\ud800-\udfff\ufffe\uffff]", item.title):
                raise ValueError("名前に使用できない文字が含まれています。")

    def put(self, ns: int, duration: int, *, row: int | None = None, title: str | None = None) -> int:
        items = list(self.items)
        if row is None:
            duplicate = next((i for i, c in enumerate(items) if c.start_ns // MS == ns // MS), None)
            if duplicate is not None:
                return duplicate
            if self._first_add and ns >= MS:
                items.append(Chapter(new_uid(set(self.reserved)), 0, "Chapter 01"))
            names = {c.title for c in items}
            n = len(items) + 1
            while f"Chapter {n:02}" in names:
                n += 1
            uid = new_uid(set(self.reserved) | {c.uid for c in items} | {c.uid for c in self.saved})
            item = Chapter(uid, ns, f"Chapter {n:02}")
        else:
            old = items.pop(row)
            item = replace(old, start_ns=ns, title=old.title if title is None else title)
        items.append(item)
        items.sort(key=lambda c: c.start_ns)
        self.validate(tuple(items), duration)
        self.items = tuple(items)
        self._first_add = False
        return items.index(item)

    def current(self, ns: int) -> int:
        return bisect_right(self.items, ns, key=lambda item: item.start_ns) - 1

    def adjacent(self, ns: int, forward: bool, current: int | None = None) -> Chapter | None:
        index = self.current(ns) if current is None else current
        if forward:
            index += 1
        elif index >= 0 and ns - self.items[index].start_ns <= SECOND:
            index -= 1
        return self.items[index] if 0 <= index < len(self.items) else None
