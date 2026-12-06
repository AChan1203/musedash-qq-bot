"""曲目库：musedash.moe 的 albums + diffdiff → Song / Chart，并提供模糊搜索。"""

from __future__ import annotations

import difflib
import json
import math
import random
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DIFF_NAMES = ["萌新", "高手", "大触", "里谱", "特殊"]
DIFF_EN = ["EASY", "HARD", "MASTER", "HIDDEN", "SPECIAL"]
DIFF_COLORS = [(63, 210, 138), (58, 167, 255), (184, 100, 255), (255, 90, 140), (255, 180, 58)]
DIFF_UNKNOWN_COLOR = (150, 150, 160)
DIFF_ALIASES = {
    "萌新": 0, "easy": 0, "ez": 0, "e": 0,
    "高手": 1, "hard": 1, "hd": 1, "h": 1,
    "大触": 2, "master": 2, "ma": 2, "m": 2, "mas": 2,
    "里谱": 3, "里": 3, "隐藏": 3, "hidden": 3, "hi": 3, "ura": 3,
    "特殊": 4, "special": 4, "sp": 4,
}
# 谱面数值的合理范围（实测：定数 1.0–12.5，绝对难度约 ±1000），超出的行直接丢弃
RELATIVE_LIMIT = 100.0
ABSOLUTE_LIMIT = 100_000.0
LEVEL_MAX_CHARS = 16
QUERY_MAX_CHARS = 40
FUZZY_MIN_RATIO = 0.55


def finite_number(value: Any) -> bool:
    """是真正的有限实数（排除 bool、NaN、±inf 以及转 float 会溢出的超大整数）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def diff_index(value: Any) -> int | None:
    """难度下标：与原来的 int(x) 语义一致，但只接受 0–4，NaN / inf / 溢出一律返回 None。"""
    try:
        if isinstance(value, float) and not math.isfinite(value):
            return None
        index = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return index if 0 <= index <= 4 else None


def diff_color(index: Any) -> tuple[int, int, int]:
    """越界 / 非法下标给中性色，渲染不会因脏数据 IndexError。"""
    return DIFF_COLORS[index] if isinstance(index, int) and 0 <= index < len(DIFF_COLORS) else DIFF_UNKNOWN_COLOR


def diff_name(index: Any) -> str:
    return DIFF_NAMES[index] if isinstance(index, int) and 0 <= index < len(DIFF_NAMES) else "未知"


def _level_label(value: Any) -> str:
    """等级标签（字符串，如 "11" / "?"）；非有限数视为没有这张谱。"""
    if isinstance(value, float) and not math.isfinite(value):
        return "0"
    return str(value)[:LEVEL_MAX_CHARS]


def norm(text: Any) -> str:
    t = unicodedata.normalize("NFKC", str(text or "")).lower()
    return "".join(ch for ch in t if ch.isalnum())


def _lang_name(obj: Any, key: str = "name") -> str:
    if isinstance(obj, dict):
        return str(obj.get(key) or obj.get("title") or "")
    if isinstance(obj, str):
        return obj
    return ""


@dataclass(slots=True)
class Song:
    uid: str
    name: str
    name_cn: str
    author: str
    author_cn: str
    cover: str
    bpm: str
    album: str
    album_cn: str
    levels: list[str]
    designers: list[str]
    names: list[str] = field(default_factory=list)

    @property
    def title(self) -> str:
        return self.name_cn or self.name

    @property
    def artist(self) -> str:
        return self.author_cn or self.author


@dataclass(slots=True)
class Chart:
    song: Song
    difficulty: int
    level: str
    relative: float
    absolute: float
    rated: bool = True

    @property
    def key(self) -> tuple[str, int]:
        return (self.song.uid, self.difficulty)


class SongDB:
    def __init__(self) -> None:
        self.songs: dict[str, Song] = {}
        self.charts: dict[tuple[str, int], Chart] = {}
        self.aliases: dict[str, str] = {}
        self.loaded_at = 0.0
        self._index: list[tuple[str, Song]] = []

    @classmethod
    def build(cls, albums: dict[str, Any], diffdiff: list[list[Any]], aliases: dict[str, str] | None = None) -> "SongDB":
        """容忍任意畸形输入：坏条目 / 坏行直接跳过，不会抛 TypeError / KeyError / OverflowError。"""
        db = cls()
        for album_key, album in (albums.items() if isinstance(albums, dict) else ()):
            if not isinstance(album, dict):
                continue
            album_title = str(album.get("title") or album_key)
            album_cn = _lang_name(album.get("ChineseS"), "title") or album_title
            music = album.get("music")
            if not isinstance(music, dict):
                continue
            for uid, m in music.items():
                if not isinstance(m, dict):
                    continue
                try:
                    song = cls._song_from(uid, m, album_title, album_cn)
                except (TypeError, ValueError, KeyError, OverflowError):
                    continue
                db.songs[song.uid] = song
        for row in (diffdiff if isinstance(diffdiff, list) else ()):
            if not isinstance(row, (list, tuple)) or len(row) < 5:
                continue
            difficulty = diff_index(row[1])
            if difficulty is None or (isinstance(row[2], float) and not math.isfinite(row[2])):
                continue
            try:
                uid, level, absolute, relative = str(row[0]), _level_label(row[2]), float(row[3]), float(row[4])
            except (TypeError, ValueError, OverflowError):
                continue
            if not (math.isfinite(absolute) and math.isfinite(relative)):
                continue
            if abs(absolute) > ABSOLUTE_LIMIT or abs(relative) > RELATIVE_LIMIT:
                continue
            song = db.songs.get(uid)
            if song is None:
                continue
            db.charts[(song.uid, difficulty)] = Chart(song, difficulty, level, relative, absolute)
        # 曲目里有难度、但 diffdiff 还没收录（新歌）的谱面：定数记 0，不参与 RL
        for song in db.songs.values():
            for d, level in enumerate(song.levels):
                if level not in ("0", "", "None") and (song.uid, d) not in db.charts:
                    db.charts[(song.uid, d)] = Chart(song, d, level, 0.0, 0.0, rated=False)
        db.aliases = {norm(k): v for k, v in (aliases or {}).items() if norm(k) and v in db.songs}
        db._index = [(norm(n), s) for s in db.songs.values() for n in s.names if norm(n)]
        db.loaded_at = time.time()
        return db

    @staticmethod
    def _song_from(uid: Any, m: dict[str, Any], album_title: str, album_cn: str) -> Song:
        uid = str(m.get("uid") or uid)
        raw_levels = m.get("difficulty")
        diffs = [_level_label(x) for x in (raw_levels[:5] if isinstance(raw_levels, list) else [])]
        diffs += ["0"] * (5 - len(diffs))
        names = {str(m.get("name") or "")}
        for lang in ("ChineseS", "ChineseT", "English", "Japanese", "Korean"):
            names.add(_lang_name(m.get(lang)))
        cs = m.get("ChineseS") if isinstance(m.get("ChineseS"), dict) else {}
        designers = m.get("levelDesigner")
        if isinstance(designers, str):
            designers = [designers]
        elif not isinstance(designers, list):
            designers = []
        return Song(
            uid=uid,
            name=str(m.get("name") or uid),
            name_cn=str(cs.get("name") or ""),
            author=str(m.get("author") or ""),
            author_cn=str(cs.get("author") or ""),
            cover=str(m.get("cover") or ""),
            bpm=str(m.get("bpm") or ""),
            album=album_title,
            album_cn=album_cn,
            levels=diffs,
            designers=[str(x) for x in designers if x][:5],
            names=[n for n in names if n],
        )

    @staticmethod
    def load_aliases(path: Path) -> dict[str, str]:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}

    def __len__(self) -> int:
        return len(self.songs)

    def song(self, uid: str) -> Song | None:
        return self.songs.get(uid)

    def chart(self, uid: str, difficulty: int) -> Chart | None:
        return self.charts.get((uid, difficulty))

    def song_charts(self, uid: str) -> list[Chart]:
        return [c for d in range(5) if (c := self.charts.get((uid, d))) is not None]

    def search(self, query: str, limit: int = 8) -> list[Song]:
        # 归一化后截到 40 字符：超长输入不会把 difflib 拖成 O(n·m) 的 CPU 黑洞
        q = norm(query)[:QUERY_MAX_CHARS]
        if not q:
            return []
        if query.strip() in self.songs:
            return [self.songs[query.strip()]]
        if q in self.aliases:
            return [self.songs[self.aliases[q]]]
        scored: dict[str, float] = {}
        for name, song in self._index:
            score = 0.0
            if name == q:
                score = 100.0
            elif name.startswith(q):
                score = 90.0 - min(20.0, (len(name) - len(q)) * 0.5)
            elif q in name:
                score = 80.0 - min(20.0, (len(name) - len(q)) * 0.3)
            elif len(q) >= 2:
                # real_quick_ratio ≥ quick_ratio ≥ ratio，都是上界：先用便宜的上界筛掉，结果与直接算 ratio 完全一致
                sm = difflib.SequenceMatcher(None, q, name)
                if sm.real_quick_ratio() >= FUZZY_MIN_RATIO and sm.quick_ratio() >= FUZZY_MIN_RATIO:
                    ratio = sm.ratio()
                    if ratio >= FUZZY_MIN_RATIO:
                        score = ratio * 70.0
            if score > scored.get(song.uid, 0.0):
                scored[song.uid] = score
        ranked = sorted(scored.items(), key=lambda kv: (-kv[1], kv[0]))
        return [self.songs[uid] for uid, _ in ranked[:limit]]

    def rated_charts(self) -> list[Chart]:
        return [c for c in self.charts.values() if c.rated and c.relative > 0]

    def random_chart(self, *, level: str | None = None, lo: float | None = None, hi: float | None = None, rng: random.Random | None = None) -> Chart | None:
        rng = rng or random
        pool = list(self.charts.values())
        if level is not None:
            pool = [c for c in pool if c.level == level]
        if lo is not None:
            pool = [c for c in pool if c.rated and c.relative >= lo]
        if hi is not None:
            pool = [c for c in pool if c.rated and c.relative <= hi]
        return rng.choice(pool) if pool else None
