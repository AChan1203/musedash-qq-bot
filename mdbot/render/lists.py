"""全部成绩（分页列表）与推分建议。"""

from __future__ import annotations

from PIL import ImageDraw

from ..rating import Record, Suggestion, acc_judge, platform_name
from ..songs import DIFF_COLORS, DIFF_NAMES, diff_color, diff_name
from .b30 import M, PlayerView
from .common import (
    CARD, CYAN, DIM, GOLD, GREEN, Layer, PINK, SUB, WHITE,
    acc_color, background, cover_tile, fmt_acc, fmt_time, footer, pill, text, to_jpeg,
)

ROWS_PER_PAGE = 50


def render_records(
    view: PlayerView,
    rows: list[tuple[int, Record]],
    covers: dict[str, bytes],
    *,
    page: int,
    pages: int,
    total: int,
    filter_desc: str,
) -> bytes:
    W = 1600
    cols, cw, rh, gap = 2, (1600 - 2 * M - 16) // 2, 84, 10
    per_col = (len(rows) + 1) // 2 if rows else 1
    head = 230
    H = head + per_col * (rh + gap) + 100
    first = rows[0][1] if rows else None
    bg = covers.get(first.chart.song.cover) if first and first.chart else None
    img = background(W, H, bg)
    lay = Layer(img.size)
    lay.card((M, 32, W - M, head - 26), 26, fill=(16, 11, 38, 175), outline=(255, 255, 255, 46), width=2)
    positions = []
    for i, (_, r) in enumerate(rows):
        col, row = (0, i) if i < per_col else (1, i - per_col)
        x, y = M + col * (cw + 16), head + row * (rh + gap)
        positions.append((x, y))
        lay.card((x, y, x + cw, y + rh), 16, fill=CARD, outline=(GOLD + (200,)) if r.is_ap else None, width=2)
        lay.draw.rounded_rectangle((x + 2, y + 14, x + 7, y + rh - 14), 3, fill=diff_color(r.difficulty) + (255,))
    img = lay.composite_on(img)
    d = ImageDraw.Draw(img)
    text(d, M + 36, 54, "MUSE DASH · 全部成绩", 24, CYAN, kind="bold")
    text(d, M + 36, 86, view.nickname, 52, WHITE, kind="bold", max_w=760)
    text(d, M + 36, 154, f"RL {view.rl:.4f} · 共 {total} 条 · 第 {page}/{pages} 页 · {filter_desc}", 24, SUB)
    text(d, W - M - 36, 62, "按 Rating 排序", 22, DIM, align="right")
    text(d, W - M - 36, 96, f"数据更新于 {fmt_time(view.fetched_at)}", 22, DIM, align="right")
    text(d, W - M - 36, 130, "「成绩 页码」翻页 ·「成绩 大触」「成绩 12」筛选", 20, DIM, align="right")
    if not rows:
        text(d, W / 2, head + 20, "没有符合条件的成绩", 32, SUB, align="center")
    for (idx, r), (x, y) in zip(rows, positions):
        song = r.chart.song if r.chart else None
        tile = cover_tile(covers.get(song.cover) if song else None, 64, 10)
        img.paste(tile, (x + 16, y + 10), tile)
        text(d, x + 96, y + 10, f"#{idx}", 18, DIM, kind="num")
        tx = x + 150
        right_w = 300
        text(d, tx, y + 8, r.title, 24, WHITE, kind="bold", max_w=cw - 150 - right_w - 10)
        pw = pill(d, x + 96, y + 44, f"{diff_name(r.difficulty)} {r.level}", 16, diff_color(r.difficulty), pad=8)
        text(d, x + 96 + pw + 10, y + 46, f"定数 {r.relative:.2f}" if r.chart and r.chart.rated else "定数 —", 19, SUB)
        text(d, x + 96 + pw + 130, y + 46, f"{r.score:,}", 19, DIM)
        ax = x + cw - 140
        text(d, ax, y + 12, fmt_acc(r.acc), 30, acc_color(r.acc), kind="num", align="right")
        where = f"#{r.rank:,} {platform_name(r.platform)}" if r.rank else platform_name(r.platform)
        text(d, ax, y + 50, where, 17, DIM, align="right")
        if r.value > 0:
            text(d, x + cw - 18, y + 12, f"{r.value:.2f}", 30, CYAN, kind="num", align="right")
            text(d, x + cw - 18, y + 50, "Rating", 16, DIM, align="right")
        else:
            text(d, x + cw - 18, y + 16, "—", 28, DIM, kind="num", align="right")
            text(d, x + cw - 18, y + 50, "不计入" if not r.eligible else "未定级", 16, DIM, align="right")
    footer(img, "使用自动类角色/精灵的成绩不计入 RL")
    return to_jpeg(img)


def render_suggest(view: PlayerView, items: list[Suggestion], covers: dict[str, bytes], typical_acc: float) -> bytes:
    W = 1200
    rh, gap, head = 112, 12, 250
    H = head + max(1, len(items)) * (rh + gap) + 110
    bg = covers.get(items[0].chart.song.cover) if items else None
    img = background(W, H, bg)
    lay = Layer(img.size)
    lay.card((M, 32, W - M, head - 26), 26, fill=(16, 11, 38, 175), outline=(255, 255, 255, 46), width=2)
    for i, s in enumerate(items):
        y = head + i * (rh + gap)
        lay.card((M, y, W - M, y + rh), 18, fill=CARD, outline=diff_color(s.chart.difficulty) + (150,), width=2)
    img = lay.composite_on(img)
    d = ImageDraw.Draw(img)
    text(d, M + 36, 54, "MUSE DASH · 推分建议", 24, CYAN, kind="bold")
    text(d, M + 36, 86, view.nickname, 50, WHITE, kind="bold", max_w=W - 2 * M - 72)
    text(d, M + 36, 152, f"当前 RL {view.rl:.4f} · 新谱按你 B30 的中位准确率 {typical_acc:.2f}% 估算", 22, SUB)
    text(d, M + 36, 184, "「提升」= 把已有成绩打得更好 ·「新谱」= 还没计入 RL 的谱面", 20, DIM)
    if not items:
        text(d, W / 2, head + 30, "暂时没有找到能明显提升 RL 的谱面，已经很强了！", 28, SUB, align="center")
    for i, s in enumerate(items):
        y = head + i * (rh + gap)
        song = s.chart.song
        tile = cover_tile(covers.get(song.cover), 88, 14)
        img.paste(tile, (M + 14, y + 12), tile)
        tx = M + 120
        kind_color = PINK if s.kind == "improve" else GREEN
        kw = pill(d, tx, y + 12, "提升" if s.kind == "improve" else "新谱", 16, kind_color, pad=8)
        text(d, tx + kw + 10, y + 10, song.title, 26, WHITE, kind="bold", max_w=W - 2 * M - 120 - kw - 260)
        pw = pill(d, tx, y + 52, f"{diff_name(s.chart.difficulty)} {s.chart.level}", 16, diff_color(s.chart.difficulty), pad=8)
        text(d, tx + pw + 10, y + 54, f"定数 {s.chart.relative:.2f}", 19, SUB)
        cur = fmt_acc(s.cur_acc) if s.cur_acc is not None else "未计入"
        text(d, tx, y + 82, f"{cur} → {fmt_acc(s.target_acc)}（单曲 {acc_judge(s.target_acc) * s.chart.relative:.2f}）", 19, SUB)
        gain = f"+{s.gain:.4f}" if s.gain >= 0.0001 else "<0.0001"
        text(d, W - M - 20, y + 22, gain, 36, GOLD, kind="num", align="right")
        text(d, W - M - 20, y + 70, "预计 RL 提升", 18, DIM, align="right")
    footer(img)
    return to_jpeg(img)
