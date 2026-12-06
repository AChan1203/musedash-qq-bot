"""个人信息卡（RL / 统计 / 趋势缩略图 / Top 6）与 RL 趋势大图。"""

from __future__ import annotations

import math
import statistics
import time

from PIL import ImageDraw

from ..rating import Record
from ..songs import DIFF_COLORS, DIFF_NAMES, diff_color, diff_name
from .b30 import HEADER, M, PlayerView, header
from .chart import line_chart
from .common import (
    CARD, CARD_LIGHT, CYAN, DIM, GOLD, GREEN, Layer, PINK, PURPLE, RED, SUB, WHITE,
    acc_color, background, cover_tile, fmt_acc, footer, pill, text, to_jpeg,
)


def _delta_since(points: list[tuple[float, float]], seconds: float) -> float | None:
    if len(points) < 2:
        return None
    now_v = points[-1][1]
    cutoff = points[-1][0] - seconds
    older = [v for t, v in points if t <= cutoff]
    base = older[-1] if older else points[0][1]
    return now_v - base


def render_profile(
    view: PlayerView,
    records: list[Record],
    covers: dict[str, bytes],
    history: list[tuple[float, float]],
    snapshots: list[tuple[float, float]],
) -> bytes:
    W, H = 1200, 1660
    top = [r for r in records if r.value > 0][:6]
    top_cover = covers.get(top[0].chart.song.cover) if top and top[0].chart else None
    img = background(W, H, top_cover)
    img = header(img, view, top_cover, title="MUSE DASH · PLAYER INFO", width=W)

    eligible = [r for r in records if r.eligible]
    accs = [r.acc for r in records]
    stats = [
        ("收录谱面", f"{len(records)}"),
        ("AP（100%）", f"{sum(1 for r in records if r.is_ap)}"),
        ("99% 以上", f"{sum(1 for r in records if r.acc >= 99)}"),
        ("平均准确率", f"{statistics.mean(accs):.2f}%" if accs else "—"),
        ("计入 RL", f"{len(eligible)}"),
        ("最高定数", f"{max((r.relative for r in eligible), default=0):.2f}"),
        ("近 7 天 RL", _fmt_delta(_delta_since(history or snapshots, 7 * 86400))),
        ("近 30 天 RL", _fmt_delta(_delta_since(history or snapshots, 30 * 86400))),
    ]
    lay = Layer(img.size)
    tw, th, gap, y0 = (W - 2 * M - 3 * 16) // 4, 108, 16, HEADER
    for i in range(len(stats)):
        x = M + (i % 4) * (tw + gap)
        y = y0 + (i // 4) * (th + gap)
        lay.card((x, y, x + tw, y + th), 18, fill=CARD)
    bar_y = y0 + 2 * (th + gap) + 4
    lay.card((M, bar_y, W - M, bar_y + 104), 18, fill=CARD)
    chart_y = bar_y + 124
    lay.card((M, chart_y, W - M, chart_y + 400), 20, fill=CARD)
    list_y = chart_y + 420
    cw, ch = (W - 2 * M - 16) // 2, 118
    for i in range(len(top)):
        x = M + (i % 2) * (cw + 16)
        y = list_y + 44 + (i // 2) * (ch + 14)
        lay.card((x, y, x + cw, y + ch), 18, fill=CARD_LIGHT, outline=diff_color(top[i].difficulty) + (160,), width=2)
    img = lay.composite_on(img)
    d = ImageDraw.Draw(img)
    for i, (k, v) in enumerate(stats):
        x = M + (i % 4) * (tw + gap)
        y = y0 + (i // 4) * (th + gap)
        text(d, x + 20, y + 16, k, 20, SUB)
        color = WHITE
        if v.startswith("+"):
            color = GREEN
        elif v.startswith("-") and v != "—":
            color = RED
        text(d, x + 20, y + 48, v, 38, color, kind="num")
    # 难度分布条
    counts = [sum(1 for r in records if r.difficulty == k) for k in range(5)]
    total = max(1, sum(counts))
    text(d, M + 20, bar_y + 12, "难度分布", 20, SUB)
    bx, bw = M + 20, W - 2 * M - 40
    cx = bx
    for k, c in enumerate(counts):
        if not c:
            continue
        seg = bw * c / total
        d.rounded_rectangle((cx, bar_y + 44, cx + max(seg - 3, 4), bar_y + 64), 6, fill=DIFF_COLORS[k])
        cx += seg
    lx = bx
    for k, c in enumerate(counts):
        lw = pill(d, lx, bar_y + 72, f"{DIFF_NAMES[k]} {c}", 16, DIFF_COLORS[k], pad=8)
        lx += lw + 10
    img = line_chart(
        img,
        (M, chart_y, W - M, chart_y + 400),
        history,
        secondary=snapshots,
        label="RL 变化（粉：数据站历史 · 青：bot 记录）",
        y_fmt=lambda v: f"{v:.2f}",
    )
    d = ImageDraw.Draw(img)
    text(d, M + 4, list_y + 6, "最佳成绩 Top 6", 26, WHITE, kind="bold")
    for i, r in enumerate(top):
        x = M + (i % 2) * (cw + 16)
        y = list_y + 44 + (i // 2) * (ch + 14)
        song = r.chart.song if r.chart else None
        tile = cover_tile(covers.get(song.cover) if song else None, 94, 14)
        img.paste(tile, (x + 12, y + 12), tile)
        tx = x + 122
        text(d, tx, y + 12, r.title, 24, WHITE, kind="bold", max_w=cw - 136)
        pw = pill(d, tx, y + 46, f"{diff_name(r.difficulty)} {r.level}", 16, diff_color(r.difficulty), pad=8)
        text(d, tx + pw + 8, y + 48, f"定数 {r.relative:.2f}", 19, SUB)
        text(d, tx, y + 78, fmt_acc(r.acc), 28, acc_color(r.acc), kind="num")
        text(d, x + cw - 16, y + 80, f"{r.value:.2f}", 28, CYAN, kind="num", align="right")
    footer(img)
    return to_jpeg(img)


def _fmt_delta(v: float | None) -> str:
    if v is None:
        return "—"
    if abs(v) < 0.00005:
        return "±0"
    return f"{v:+.4f}"


def render_trend(
    view: PlayerView,
    history: list[tuple[float, float]],
    ranks: list[tuple[float, float]],
    snapshots: list[tuple[float, float]],
    bg_cover: bytes | None,
) -> bytes:
    W, H = 1400, 1180
    img = background(W, H, bg_cover)
    lay = Layer(img.size)
    lay.card((M, 36, W - M, 214), 26, fill=(16, 11, 38, 175), outline=(255, 255, 255, 46), width=2)
    lay.card((M, 236, W - M, 236 + 560), 22, fill=CARD)
    lay.card((M, 816, W - M, 816 + 260), 22, fill=CARD)
    img = lay.composite_on(img)
    d = ImageDraw.Draw(img)
    text(d, M + 36, 58, "MUSE DASH · RL TREND", 24, CYAN, kind="bold")
    text(d, M + 36, 92, view.nickname, 50, WHITE, kind="bold", max_w=560)
    text(d, M + 36, 160, f"当前 RL {view.rl:.4f}" + (f" · 排名 #{view.rank:,}" if view.rank else ""), 26, PINK, kind="bold")
    series = history or snapshots
    blocks = [
        ("近 7 天", _fmt_delta(_delta_since(series, 7 * 86400))),
        ("近 30 天", _fmt_delta(_delta_since(series, 30 * 86400))),
        ("历史最高", f"{max(max((v for _, v in series), default=view.rl), view.rl):.4f}"),
        ("记录点", f"{len(history)} + {len(snapshots)}"),
    ]
    bx = W - M - 4 * 170
    for i, (k, v) in enumerate(blocks):
        x = bx + i * 170
        text(d, x, 78, k, 20, SUB)
        color = GREEN if v.startswith("+") else RED if (v.startswith("-") and v != "—") else WHITE
        text(d, x, 110, v, 32, color, kind="num")
    img = line_chart(
        img, (M, 236, W - M, 236 + 560), history, secondary=snapshots,
        label="RL 随时间变化（粉：数据站记录的历史 · 青：bot 每次「更新」保存的快照）",
        y_fmt=lambda v: f"{v:.2f}",
    )
    img = line_chart(
        img, (M, 816, W - M, 816 + 260), ranks, color=PURPLE, log_scale=True, invert=True,
        label="RL 全球排名（对数坐标，越高越好）", y_fmt=_rank_label, empty_text="暂无排名历史",
    )
    footer(img, "粉线为数据站历史 · 青线为 bot 快照")
    return to_jpeg(img)


def _rank_label(v: float) -> str:
    try:
        if not math.isfinite(v):
            return "#?"
        n = int(round(v))
    except (TypeError, ValueError, OverflowError):
        return "#?"
    if n >= 10000:
        return f"#{n / 10000:g}万"
    return f"#{n:,}"
