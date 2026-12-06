"""RL / B30 计算，与 musedash.moe 的 runDiffPlayer 保持一致。

    accJudge(acc) = 1                    (acc == 100)
                  = f - f^2 + f^4        (f = acc / 100)
    单谱值         = accJudge(最佳准确率) * 相对难度(relative)
    RL            = Σ 单谱值(降序第 k 个) * 0.8^k / 5

- 同一张谱跨平台取最高准确率；
- 使用自动类角色 / 精灵打出的成绩不计入 RL（与 moe 的 characterSkip / elfinSkip 相同）；
- 0.8^k 衰减意味着前 30 张谱占了 99.9% 的权重，所以 B30 基本就是 RL 的全部来源。
"""

from __future__ import annotations

import math
import statistics
from dataclasses import dataclass, field
from typing import Any

from .songs import Chart, SongDB, diff_index

SKIP_CHARACTERS = frozenset({"1", "2", "12", "13", "14", "19", "22", "25", "26", "27"})
SKIP_ELFINS = frozenset({"3", "8", "10"})
DECAY = 0.8
PLATFORM_NAMES = {"pc": "Steam", "mobile": "移动端", "ns": "Switch", "all": "全平台", "cloud": "官方云存档"}


def acc_judge(acc: float) -> float:
    f = acc / 100.0
    if f >= 1.0:
        return 1.0
    if f <= 0:
        return 0.0
    return f - f * f + f ** 4


def platform_name(platform: str) -> str:
    return PLATFORM_NAMES.get(platform, platform or "?")


@dataclass(slots=True)
class Record:
    uid: str
    difficulty: int
    acc: float
    score: int
    platform: str
    rank: int
    total_rank: int
    character: str
    elfin: str
    chart: Chart | None = None
    rl_acc: float | None = None
    value: float = 0.0
    platforms: list[str] = field(default_factory=list)

    @property
    def title(self) -> str:
        return self.chart.song.title if self.chart else self.uid

    @property
    def level(self) -> str:
        return self.chart.level if self.chart else "?"

    @property
    def relative(self) -> float:
        return self.chart.relative if self.chart else 0.0

    @property
    def eligible(self) -> bool:
        return self.rl_acc is not None

    @property
    def is_ap(self) -> bool:
        return self.acc >= 99.995


def build_records(player: dict[str, Any], db: SongDB) -> list[Record]:
    best: dict[tuple[str, int], Record] = {}
    plays = player.get("plays")
    for p in plays if isinstance(plays, list) else ():
        if not isinstance(p, dict):
            continue
        try:
            uid = str(p.get("uid") or "")
            difficulty = diff_index(p.get("difficulty"))
            acc = float(p.get("acc") or 0.0)
            score = int(p.get("score") or 0)
        except (TypeError, ValueError, OverflowError):
            continue
        # 非有限的准确率（NaN / inf，含字符串 "nan"）会污染排序与 RL，整条丢弃
        if not uid or difficulty is None or not math.isfinite(acc):
            continue
        platform = str(p.get("platform") or "")
        character = str(p.get("character_uid") or "")
        elfin = str(p.get("elfin_uid") or "")
        try:
            rank = int(p.get("i")) + 1
        except (TypeError, ValueError, OverflowError):
            rank = 0
        try:
            total_rank = int(p.get("sum")) + 1
        except (TypeError, ValueError, OverflowError):
            total_rank = 0
        eligible = character not in SKIP_CHARACTERS and elfin not in SKIP_ELFINS
        key = (uid, difficulty)
        rec = best.get(key)
        if rec is None:
            rec = Record(uid, difficulty, acc, score, platform, rank, total_rank, character, elfin,
                         rl_acc=acc if eligible else None, platforms=[platform])
            best[key] = rec
            continue
        if platform not in rec.platforms:
            rec.platforms.append(platform)
        if (acc, score) > (rec.acc, rec.score):
            rec.acc, rec.score, rec.platform, rec.rank, rec.total_rank = acc, score, platform, rank, total_rank
            rec.character, rec.elfin = character, elfin
        if eligible and (rec.rl_acc is None or acc > rec.rl_acc):
            rec.rl_acc = acc
    out = list(best.values())
    for rec in out:
        rec.chart = db.chart(rec.uid, rec.difficulty)
        rel = rec.chart.relative if rec.chart and rec.chart.rated else 0.0
        rec.value = acc_judge(rec.rl_acc) * rel if rec.rl_acc is not None else 0.0
    out.sort(key=lambda r: (-r.value, -r.relative, -r.acc))
    return out


def rl_from_values(values: list[float]) -> float:
    total, w = 0.0, 1.0
    for v in sorted(values, reverse=True):
        total += v * w
        w *= DECAY
        if w < 1e-9:
            break
    return total / 5.0


def compute_rl(records: list[Record]) -> float:
    return rl_from_values([r.value for r in records if r.value > 0])


def weight(k: int) -> float:
    """降序第 k 个（从 0 开始）单谱值在 RL 里的权重。"""
    return DECAY ** k / 5.0


def best_n(records: list[Record], n: int = 30) -> list[Record]:
    return [r for r in records if r.value > 0][:n]


def b30_average(records: list[Record]) -> float:
    top = best_n(records, 30)
    return sum(r.value for r in top) / len(top) if top else 0.0


@dataclass(slots=True)
class Suggestion:
    chart: Chart
    kind: str  # "improve" / "new"
    cur_acc: float | None
    target_acc: float
    gain: float


def suggestions(records: list[Record], db: SongDB, limit: int = 8) -> list[Suggestion]:
    values = sorted((r.value for r in records if r.value > 0), reverse=True)[:80]
    base = rl_from_values(values)
    top = best_n(records, 30)
    floor = top[-1].value if len(top) >= 30 else 0.0
    typical_acc = statistics.median([r.rl_acc for r in top if r.rl_acc is not None]) if top else 95.0
    played = {(r.uid, r.difficulty): r for r in records}
    out: list[Suggestion] = []

    def gain_with(old: float, new: float) -> float:
        vs = list(values)
        if old > 0 and old in vs:
            vs.remove(old)
        vs.append(new)
        vs.sort(reverse=True)
        return rl_from_values(vs[:80]) - base

    for r in records[:60]:
        if r.chart is None or not r.chart.rated or r.rl_acc is None or r.rl_acc >= 99.995:
            continue
        target = 100.0 if r.rl_acc >= 99.0 else min(100.0, round(r.rl_acc + 1.0, 2))
        g = gain_with(r.value, acc_judge(target) * r.chart.relative)
        if g > 1e-5:
            out.append(Suggestion(r.chart, "improve", r.rl_acc, target, g))
    if top:
        hi = top[0].relative + 0.3
        lo = max(0.0, (floor / max(acc_judge(typical_acc), 0.01)) - 0.4) if floor else 0.0
        for c in db.rated_charts():
            if c.relative < lo or c.relative > hi:
                continue
            rec = played.get(c.key)
            if rec is not None and rec.rl_acc is not None:
                continue
            g = gain_with(0.0, acc_judge(typical_acc) * c.relative)
            if g > 1e-5:
                out.append(Suggestion(c, "new", None, round(typical_acc, 2), g))
    out.sort(key=lambda s: -s.gain)
    improve = [s for s in out if s.kind == "improve"][: max(3, limit // 2)]
    new = [s for s in out if s.kind == "new"][: limit - len(improve)]
    return sorted(improve + new, key=lambda s: -s.gain)[:limit]
