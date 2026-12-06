"""折线图组件（RL 随时间变化 / 排名变化）。2 倍超采样绘制，保证线条平滑。"""

from __future__ import annotations

import math
import time

from PIL import Image, ImageDraw, ImageFilter

from .common import CYAN, DIM, PINK, SUB, WHITE, text


def _finite(x: object) -> bool:
    try:
        return math.isfinite(x)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return False


def _nice_step(span: float, ticks: int) -> float:
    """刻度步长；跨度为 0 / 负数 / NaN / inf 时退回 1.0，保证调用方的 ceil / 循环不会炸。"""
    raw = span / max(1, ticks) if _finite(span) else 0.0
    if not raw > 0:
        return 1.0
    mag = 10 ** math.floor(math.log10(raw))
    step = 10 * mag
    for m in (1, 2, 2.5, 5, 10):
        if raw <= m * mag:
            step = m * mag
            break
    return step if _finite(step) and step > 0 else 1.0


def line_chart(
    img: Image.Image,
    box: tuple[int, int, int, int],
    series: list[tuple[float, float]],
    *,
    color=PINK,
    y_fmt=lambda v: f"{v:.2f}",
    log_scale: bool = False,
    invert: bool = False,
    label: str = "",
    secondary: list[tuple[float, float]] | None = None,
    secondary_color=CYAN,
    empty_text: str = "暂无历史数据",
) -> Image.Image:
    x0, y0, x1, y1 = box
    d = ImageDraw.Draw(img)
    left, right, top, bottom = x0 + 86, x1 - 24, y0 + (44 if label else 18), y1 - 44
    if label:
        text(d, x0 + 20, y0 + 10, label, 22, WHITE, kind="bold")
    pts = sorted((t, v) for t, v in series if _finite(t) and _finite(v))  # 去掉 NaN / ±inf
    sec = sorted((t, v) for t, v in (secondary or []) if _finite(t) and _finite(v))
    allp = pts + sec
    if not allp:
        text(d, (x0 + x1) / 2, (y0 + y1) / 2 - 14, empty_text, 26, DIM, align="center")
        return img

    def fy(v: float) -> float:
        return math.log10(max(v, 1.0)) if log_scale else v

    t_min = min(p[0] for p in allp)
    t_max = max(p[0] for p in allp)
    if t_max - t_min < 3600:
        t_min, t_max = t_min - 43200, t_max + 43200
    v_min = min(fy(p[1]) for p in allp)
    v_max = max(fy(p[1]) for p in allp)
    if v_max - v_min < 1e-6:
        v_min, v_max = v_min - 0.5, v_max + 0.5
    pad = (v_max - v_min) * 0.08
    v_min, v_max = v_min - pad, v_max + pad

    def px(t: float) -> float:
        return left + (t - t_min) / (t_max - t_min) * (right - left)

    def py(v: float) -> float:
        r = (fy(v) - v_min) / (v_max - v_min)
        if invert:
            r = 1 - r
        return bottom - r * (bottom - top)

    # 网格 + Y 轴刻度
    if log_scale:
        ticks = [10 ** e for e in range(int(math.floor(v_min)), int(math.ceil(v_max)) + 1)]
        ticks = [t for t in ticks if v_min <= math.log10(t) <= v_max] or [10 ** round((v_min + v_max) / 2)]
    else:
        step = _nice_step(v_max - v_min, 5)
        start = math.ceil(v_min / step) * step
        ticks = []
        v = start
        while v <= v_max + 1e-9 and len(ticks) < 12:
            ticks.append(v)
            v += step
    for tv in ticks:
        yy = py(tv)
        d.line((left, yy, right, yy), fill=(255, 255, 255, 30) if img.mode == "RGBA" else (60, 52, 92), width=1)
        text(d, left - 12, yy - 11, y_fmt(tv), 18, SUB, align="right")
    # X 轴刻度（日期）
    span_days = (t_max - t_min) / 86400
    fmt = "%m-%d" if span_days < 300 else "%Y-%m"
    for i in range(6):
        t = t_min + (t_max - t_min) * i / 5
        xx = px(t)
        d.line((xx, bottom, xx, bottom + 6), fill=DIM, width=1)
        try:
            day = time.strftime(fmt, time.localtime(t))
        except (OverflowError, OSError, ValueError):
            day = ""
        text(d, xx, bottom + 10, day, 17, DIM, align="center")
    d.line((left, bottom, right, bottom), fill=DIM, width=2)

    scale = 2
    w, h = img.size
    layer = Image.new("RGBA", (w * scale, h * scale), (0, 0, 0, 0))
    ld = ImageDraw.Draw(layer)

    def draw_series(points: list[tuple[float, float]], col, area: bool) -> None:
        if not points:
            return
        coords = [(px(t) * scale, py(v) * scale) for t, v in points]
        if area and len(coords) >= 2:
            poly = [(coords[0][0], bottom * scale)] + coords + [(coords[-1][0], bottom * scale)]
            ld.polygon(poly, fill=col + (46,))
        if len(coords) >= 2:
            ld.line(coords, fill=col + (255,), width=4 * scale, joint="curve")
        r = 5 * scale if len(coords) < 40 else 3 * scale
        for cx, cy in coords if len(coords) <= 120 else coords[-1:]:
            ld.ellipse((cx - r, cy - r, cx + r, cy + r), fill=col + (255,), outline=(255, 255, 255, 230), width=scale)

    draw_series(pts, color, True)
    draw_series(sec, secondary_color, False)
    small = layer.resize((w, h), Image.LANCZOS)
    glow = small.filter(ImageFilter.GaussianBlur(6))
    img = Image.alpha_composite(img, glow)
    img = Image.alpha_composite(img, small)
    d = ImageDraw.Draw(img)
    # 标注最新值和最高值
    main = pts or sec
    last_t, last_v = main[-1]
    lx, ly = px(last_t), py(last_v)
    tag = y_fmt(last_v)
    tw = text(ImageDraw.Draw(Image.new("RGBA", (1, 1))), 0, 0, tag, 22, WHITE, kind="num")
    bx = min(max(lx - tw / 2 - 10, left), right - tw - 20)
    by = ly - 46 if ly - 46 > top - 10 else ly + 14
    d.rounded_rectangle((bx, by, bx + tw + 20, by + 32), 10, fill=color)
    text(d, bx + 10, by + 4, tag, 22, WHITE, kind="num")
    if len(main) >= 3 and not invert:
        best_t, best_v = max(main, key=lambda p: p[1])
        if best_v > last_v + 1e-9:
            bx2, by2 = px(best_t), py(best_v)
            text(d, bx2, by2 - 34, "最高 " + y_fmt(best_v), 18, (255, 225, 140), align="center", kind="bold")
    return img
