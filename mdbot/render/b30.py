"""B30 成绩图（1600 宽，3 × 10 卡片）。"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from PIL import Image, ImageDraw

from ..rating import Record, platform_name
from ..songs import DIFF_COLORS, DIFF_NAMES, diff_color, diff_name
from .common import (
    CARD, CYAN, DIM, GOLD, GREEN, Layer, PINK, RED, SUB, WHITE,
    acc_color, background, cover_tile, fmt_acc, fmt_time, footer, glow_text, pill, text, to_jpeg,
)


@dataclass(slots=True)
class PlayerView:
    nickname: str
    player_id: str
    rl: float
    b30_avg: float
    total: int
    eligible: int
    ap: int
    rank: int | None = None
    fetched_at: float | None = None
    delta: float | None = None
    from_cache: bool = False
    extra: dict = field(default_factory=dict)


W, M, COLS, CW, CH, GAP, HEADER = 1600, 40, 3, 496, 156, 16, 372


def header(img: Image.Image, view: PlayerView, top_cover: bytes | None, *, title: str, width: int) -> Image.Image:
    """通用页眉：昵称 + RL 大字 + 统计 + 右侧 No.1 曲绘。"""
    lay = Layer(img.size)
    lay.card((M, 36, width - M, HEADER - 34), 28, fill=(16, 11, 38, 175), outline=(255, 255, 255, 46), width=2)
    img = lay.composite_on(img)
    d = ImageDraw.Draw(img)
    text(d, M + 40, 62, title, 26, CYAN, kind="bold")
    text(d, M + 40, 98, view.nickname or "未知玩家", 60, WHITE, kind="bold", max_w=width - 2 * M - 360)
    text(d, M + 42, 186, "RL", 28, PINK, kind="bold")
    img = glow_text(img, M + 92, 170, f"{view.rl:.4f}", 78, PINK, kind="num", radius=10)
    d = ImageDraw.Draw(img)
    sx = M + 440
    col_w = width - M - 40 - 236 - 24 - sx
    rank = f"#{view.rank:,}" if view.rank else "—"
    text(d, sx, 176, f"B30 均值  {view.b30_avg:.4f}", 26, WHITE, kind="bold", max_w=col_w)
    text(d, sx, 214, f"RL 排名  {rank}", 24, SUB, max_w=col_w)
    text(d, sx, 248, f"收录 {view.total} 谱 · AP {view.ap}", 24, SUB, max_w=col_w)
    if view.delta is not None and abs(view.delta) >= 0.00005:
        color = GREEN if view.delta > 0 else RED
        text(d, sx, 284, f"较上次更新 {view.delta:+.4f}", 22, color, kind="bold", max_w=col_w)
    info = f"数据更新于 {fmt_time(view.fetched_at)}" + (" (缓存)" if view.from_cache else "")
    text(d, M + 40, 276, info, 20, DIM)
    if top_cover is not None:
        tile = cover_tile(top_cover, 236, 22)
        x = width - M - 40 - 236
        img.paste(tile, (x, 66), tile)
        d = ImageDraw.Draw(img)
        pill(d, x + 10, 76, "No.1", 20, PINK)
    return img


def render_b30(view: PlayerView, records: list[Record], covers: dict[str, bytes], *, title: str = "MUSE DASH · BEST 30") -> bytes:
    n = len(records)
    rows = max(1, math.ceil(n / COLS))
    height = HEADER + rows * CH + (rows - 1) * GAP + 110
    top_cover = covers.get(records[0].chart.song.cover) if records and records[0].chart else None
    img = background(W, height, top_cover)
    img = header(img, view, top_cover, title=title, width=W)

    lay = Layer(img.size)
    boxes = []
    for i, r in enumerate(records):
        col, row = i % COLS, i // COLS
        x, y = M + col * (CW + GAP), HEADER + row * (CH + GAP)
        boxes.append((x, y))
        color = diff_color(r.difficulty)
        lay.card((x, y, x + CW, y + CH), 20, fill=CARD,
                 outline=(GOLD + (235,)) if r.is_ap else (color + (170,)), width=3 if r.is_ap else 2)
        lay.draw.rounded_rectangle((x + 2, y + 18, x + 8, y + CH - 18), 3, fill=color + (255,))
    img = lay.composite_on(img)
    d = ImageDraw.Draw(img)
    if not records:
        text(d, W / 2, HEADER + 40, "还没有可计入 RL 的成绩", 34, SUB, align="center")
    for i, (r, (x, y)) in enumerate(zip(records, boxes)):
        song = r.chart.song if r.chart else None
        tile = cover_tile(covers.get(song.cover) if song else None, 124, 16)
        img.paste(tile, (x + 16, y + 16), tile)
        color = diff_color(r.difficulty)
        d.rounded_rectangle((x + 10, y + 10, x + 66, y + 40), 12, fill=(20, 14, 40))
        text(d, x + 38, y + 13, f"#{i + 1}", 20, GOLD if i < 3 else WHITE, kind="num", align="center")
        tx = x + 156
        tw = CW - 156 - 16 - (52 if r.is_ap else 0)
        text(d, tx, y + 14, r.title, 26, WHITE, kind="bold", max_w=tw)
        if r.is_ap:
            pill(d, x + CW - 62, y + 16, "AP", 18, GOLD, text_color=(40, 28, 0), pad=9)
        pw = pill(d, tx, y + 54, f"{diff_name(r.difficulty)} {r.level}", 18, color)
        text(d, tx + pw + 10, y + 57, f"定数 {r.relative:.2f}", 21, SUB)
        text(d, tx, y + 88, fmt_acc(r.acc), 36, acc_color(r.acc), kind="num")
        text(d, x + CW - 16, y + 90, f"{r.value:.2f}", 32, CYAN, kind="num", align="right")
        text(d, x + CW - 16 - 78, y + 98, "Rating", 16, DIM, align="right")
        text(d, tx, y + 128, f"{r.score:,} 分", 18, SUB)
        where = f"#{r.rank:,} {platform_name(r.platform)}" if r.rank else platform_name(r.platform)
        text(d, x + CW - 16, y + 128, where, 18, DIM, align="right")
    footer(img)
    return to_jpeg(img)
