"""绘图公共部分：多语言字体回退、曲绘背景、霓虹配色、圆角卡片。

Muse Dash 曲名混有中文 / 日文 / 韩文 / 各种符号，单一字体必然缺字，
这里按字符查询各字体的 cmap（fontTools），逐字回退：微软雅黑 → 游ゴシック → Meiryo → Malgun → Segoe Symbol。
FreeType 字体对象不是线程安全的，所以字体缓存按线程隔离。
"""

from __future__ import annotations

import io
import os
import threading
import time
from functools import lru_cache
from pathlib import Path
from typing import Iterable

from PIL import Image, ImageChops, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageOps

from ..config import ASSET_DIR

FONT_DIRS = [ASSET_DIR / "fonts", Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"]
REGULAR = ["msyh.ttc", "YuGothM.ttc", "meiryo.ttc", "malgun.ttf", "seguisym.ttf", "segoeui.ttf", "simsun.ttc", "arial.ttf"]
BOLD = ["msyhbd.ttc", "YuGothB.ttc", "meiryob.ttc", "malgunbd.ttf", "seguisym.ttf", "segoeuib.ttf", "simhei.ttf", "arialbd.ttf"]
NUMERIC = ["bahnschrift.ttf", "segoeuib.ttf", "arialbd.ttf"]

# ---- 配色（霓虹粉紫 + 青色，呼应 Muse Dash 的 UI）
BG = (13, 10, 30)
PINK = (255, 79, 163)
PURPLE = (155, 92, 255)
CYAN = (53, 224, 255)
GOLD = (255, 211, 77)
WHITE = (246, 243, 255)
SUB = (190, 182, 222)
DIM = (128, 120, 165)
CARD = (22, 17, 44, 200)
CARD_LIGHT = (40, 32, 76, 210)
GREEN = (80, 230, 150)
RED = (255, 98, 120)
FOOTER = "数据来源 musedash.moe · 曲绘与游戏素材 © PeroPeroGames · MuseDash 查分 Bot"


def _find(name: str) -> str | None:
    for d in FONT_DIRS:
        p = d / name
        if p.is_file():
            return str(p)
    return None


@lru_cache(maxsize=None)
def _cmap(path: str) -> frozenset[int]:
    try:
        from fontTools.ttLib import TTFont

        font = TTFont(path, fontNumber=0, lazy=True) if path.lower().endswith(".ttc") else TTFont(path, lazy=True)
        cmap = font.getBestCmap() or {}
        font.close()
        return frozenset(cmap.keys())
    except Exception:  # noqa: BLE001
        return frozenset()


class FontChain:
    def __init__(self, names: Iterable[str]) -> None:
        self.paths = [p for p in (_find(n) for n in names) if p]
        if not self.paths:
            raise RuntimeError("找不到可用字体（C:\\Windows\\Fonts）")
        self._cmaps = [_cmap(p) for p in self.paths]
        self._char_idx: dict[str, int] = {}
        self._local = threading.local()
        self._lock = threading.Lock()

    def font(self, idx: int, size: int) -> ImageFont.FreeTypeFont:
        cache = getattr(self._local, "cache", None)
        if cache is None:
            cache = self._local.cache = {}
        key = (idx, size)
        f = cache.get(key)
        if f is None:
            f = cache[key] = ImageFont.truetype(self.paths[idx], size)
        return f

    def index_of(self, ch: str) -> int:
        idx = self._char_idx.get(ch)
        if idx is not None:
            return idx
        cp = ord(ch)
        idx = 0
        if not ch.isspace():
            for i, cmap in enumerate(self._cmaps):
                if cp in cmap:
                    idx = i
                    break
        with self._lock:
            self._char_idx[ch] = idx
        return idx

    def runs(self, text: str) -> list[tuple[int, str]]:
        out: list[tuple[int, str]] = []
        for ch in text:
            idx = self.index_of(ch)
            if out and out[-1][0] == idx:
                out[-1] = (idx, out[-1][1] + ch)
            else:
                out.append((idx, ch))
        return out

    def width(self, text: str, size: int) -> float:
        return sum(self.font(i, size).getlength(run) for i, run in self.runs(text))

    def ascent(self, size: int) -> int:
        return self.font(0, size).getmetrics()[0]


_chains: dict[str, FontChain] = {}
_chains_lock = threading.Lock()


def chain(kind: str = "regular") -> FontChain:
    with _chains_lock:
        c = _chains.get(kind)
        if c is None:
            c = _chains[kind] = FontChain({"regular": REGULAR, "bold": BOLD, "num": NUMERIC + BOLD}[kind])
        return c


def fit(text: str, size: int, max_w: float, kind: str = "regular") -> str:
    c = chain(kind)
    if c.width(text, size) <= max_w:
        return text
    ell = "…"
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if c.width(text[:mid] + ell, size) <= max_w:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo].rstrip() + ell


def text(
    draw: ImageDraw.ImageDraw,
    x: float,
    y: float,
    s: str,
    size: int,
    fill: tuple[int, ...] = WHITE,
    *,
    kind: str = "regular",
    align: str = "left",
    max_w: float | None = None,
) -> float:
    """在 (x, y) 处绘制文字（y 为行顶）；align = left / center / right。返回文字宽度。"""
    c = chain(kind)
    if max_w is not None:
        s = fit(s, size, max_w, kind)
    w = c.width(s, size)
    if align == "center":
        x -= w / 2
    elif align == "right":
        x -= w
    base = y + c.ascent(size)
    for idx, run in c.runs(s):
        f = c.font(idx, size)
        draw.text((x, base), run, font=f, fill=fill, anchor="ls")
        x += f.getlength(run)
    return w


def width(s: str, size: int, kind: str = "regular") -> float:
    return chain(kind).width(s, size)


# --------------------------------------------------------------------------- 图像
# 解码炸弹防护（进程全局）：超过 4096² 像素告警，超过 2 倍直接拒绝；本 bot 最大的出图约 1600×2680
MAX_IMAGE_PIXELS = 4096 * 4096
if Image.MAX_IMAGE_PIXELS is None or Image.MAX_IMAGE_PIXELS > MAX_IMAGE_PIXELS:
    Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS


def open_image(raw: bytes | None, max_side: int = 1024) -> Image.Image | None:
    """解码为 RGBA。曲绘最终只会缩成小图 / 模糊底图，所以大图在解码时（JPEG draft）或解码后（reduce）先缩小。"""
    if not raw:
        return None
    try:
        img = Image.open(io.BytesIO(raw))
        if img.format == "JPEG":
            img.draft(img.mode, (max_side, max_side))
        img.load()
        img = img.convert("RGBA")
        factor = max(img.size) // max_side
        if factor >= 2:
            img = img.reduce(factor)
        return img
    except Exception:  # noqa: BLE001
        return None


def placeholder(size: int, seed: str = "") -> Image.Image:
    img = Image.new("RGBA", (size, size), (40, 30, 80, 255))
    grad = Image.linear_gradient("L").resize((size, size)).rotate(45, expand=False)
    color = Image.new("RGBA", (size, size), PINK + (255,))
    img = Image.composite(color, img, grad.point(lambda v: v * 0.55))
    d = ImageDraw.Draw(img)
    text(d, size / 2, size * 0.28, "♪", int(size * 0.42), WHITE, kind="bold", align="center")
    return img


def rounded_mask(size: tuple[int, int], radius: int) -> Image.Image:
    scale = 3
    big = Image.new("L", (size[0] * scale, size[1] * scale), 0)
    ImageDraw.Draw(big).rounded_rectangle((0, 0, big.width - 1, big.height - 1), radius * scale, fill=255)
    return big.resize(size, Image.LANCZOS)


def cover_tile(raw: bytes | None, size: int, radius: int = 12) -> Image.Image:
    img = open_image(raw)
    img = ImageOps.fit(img, (size, size), Image.LANCZOS) if img else placeholder(size)
    out = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    out.paste(img, (0, 0), rounded_mask((size, size), radius))
    return out


def background(w: int, h: int, cover: bytes | None, *, darkness: float = 0.42, blur: int = 36) -> Image.Image:
    """曲绘模糊铺底 + 霓虹渐变遮罩 + 斜线纹理。"""
    img = open_image(cover)
    if img is not None:
        # MD 曲绘是圆形、四角透明：只取圆内的中心区域，避免透明角变成黑块
        cw, ch = img.size
        side = int(min(cw, ch) * 0.68)
        left, top = (cw - side) // 2, (ch - side) // 2
        flat = Image.new("RGB", (side, side), BG)
        inner = img.crop((left, top, left + side, top + side))
        flat.paste(inner, (0, 0), inner)
        base = ImageOps.fit(flat, (max(64, w // 4), max(64, h // 4)), Image.LANCZOS)
        base = base.filter(ImageFilter.GaussianBlur(max(2, blur // 4))).resize((w, h), Image.BICUBIC)
        base = ImageEnhance.Brightness(base).enhance(darkness)
        base = ImageEnhance.Color(base).enhance(1.25).convert("RGBA")
    else:
        base = Image.new("RGBA", (w, h), BG + (255,))
    # 对角渐变（横向 + 纵向叠加，不用 rotate，避免旋转补出的黑角形成硬边）：左上粉紫 → 右下深蓝
    vgrad = Image.linear_gradient("L")
    hgrad = vgrad.transpose(Image.Transpose.ROTATE_90).transpose(Image.Transpose.FLIP_LEFT_RIGHT)
    grad = ImageChops.add(vgrad.point(lambda v: v // 2), hgrad.point(lambda v: v // 2)).resize((w, h), Image.BICUBIC)
    tint_a = Image.new("RGBA", (w, h), (120, 30, 140, 120))
    tint_b = Image.new("RGBA", (w, h), (8, 10, 40, 170))
    base = Image.alpha_composite(base, Image.composite(tint_b, tint_a, grad))
    # 光斑
    glow = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    gd.ellipse((-w * 0.15, -h * 0.25, w * 0.45, h * 0.35), fill=PINK + (70,))
    gd.ellipse((w * 0.6, h * 0.55, w * 1.2, h * 1.2), fill=CYAN + (45,))
    glow = glow.filter(ImageFilter.GaussianBlur(min(w, h) // 6))
    base = Image.alpha_composite(base, glow)
    # 细斜线纹理
    tex = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    td = ImageDraw.Draw(tex)
    for x0 in range(-h, w, 28):
        td.line((x0, h, x0 + h, 0), fill=(255, 255, 255, 9), width=2)
    return Image.alpha_composite(base, tex)


class Layer:
    """半透明元素先画到独立图层，再一次性合成，避免 RGBA 直接覆盖。"""

    def __init__(self, size: tuple[int, int]) -> None:
        self.img = Image.new("RGBA", size, (0, 0, 0, 0))
        self.draw = ImageDraw.Draw(self.img)

    def card(self, box: tuple[float, float, float, float], radius: int = 18, fill=CARD, outline=None, width: int = 2) -> None:
        self.draw.rounded_rectangle(box, radius, fill=fill, outline=outline, width=width)

    def composite_on(self, base: Image.Image) -> Image.Image:
        return Image.alpha_composite(base, self.img)


def glow_text(base: Image.Image, x: float, y: float, s: str, size: int, color, *, kind: str = "bold", align: str = "left", radius: int = 8) -> Image.Image:
    layer = Image.new("RGBA", base.size, (0, 0, 0, 0))
    text(ImageDraw.Draw(layer), x, y, s, size, color + (220,), kind=kind, align=align)
    layer = layer.filter(ImageFilter.GaussianBlur(radius))
    base = Image.alpha_composite(base, layer)
    text(ImageDraw.Draw(base), x, y, s, size, WHITE, kind=kind, align=align)
    return base


def pill(draw: ImageDraw.ImageDraw, x: float, y: float, label: str, size: int, color, *, text_color=WHITE, pad: int = 10, kind: str = "bold") -> float:
    w = width(label, size, kind) + pad * 2
    h = size + 10
    draw.rounded_rectangle((x, y, x + w, y + h), h // 2, fill=color)
    text(draw, x + pad, y + 4, label, size, text_color, kind=kind)
    return w


def footer(img: Image.Image, extra: str = "") -> None:
    d = ImageDraw.Draw(img)
    stamp = time.strftime("%Y-%m-%d %H:%M")
    line = f"{FOOTER} · 生成于 {stamp}" + (f" · {extra}" if extra else "")
    text(d, img.width / 2, img.height - 44, line, 18, DIM, align="center", max_w=img.width - 60)


def to_jpeg(img: Image.Image, quality: int = 88) -> bytes:
    buf = io.BytesIO()
    img.convert("RGB").save(buf, "JPEG", quality=quality, optimize=True, progressive=True)
    return buf.getvalue()


def fmt_time(ts: float | None, with_year: bool = True) -> str:
    if not ts:
        return "未知"
    return time.strftime("%Y-%m-%d %H:%M" if with_year else "%m-%d %H:%M", time.localtime(ts))


def fmt_acc(acc: float) -> str:
    return "100.00%" if acc >= 99.995 else f"{acc:.2f}%"


def acc_color(acc: float):
    if acc >= 99.995:
        return GOLD
    if acc >= 99:
        return CYAN
    if acc >= 97:
        return (150, 220, 255)
    return SUB
