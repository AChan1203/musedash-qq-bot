"""曲目详情卡 与 帮助菜单。"""

from __future__ import annotations

from PIL import ImageDraw

from ..rating import Record, platform_name
from ..songs import DIFF_COLORS, DIFF_NAMES, Chart, Song, diff_color, diff_name
from .common import (
    CARD, CARD_LIGHT, CYAN, DIM, GOLD, Layer, PINK, SUB, WHITE,
    acc_color, background, cover_tile, fmt_acc, footer, pill, text, to_jpeg,
)

M = 40


def render_song(song: Song, charts: list[Chart], cover: bytes | None, mine: dict[int, Record] | None = None, nickname: str = "") -> bytes:
    W = 1200
    rh = 96
    head = 470
    H = head + max(1, len(charts)) * (rh + 12) + 130
    img = background(W, H, cover, darkness=0.5)
    lay = Layer(img.size)
    lay.card((M, 36, W - M, head - 30), 28, fill=(16, 11, 38, 170), outline=(255, 255, 255, 46), width=2)
    for i, c in enumerate(charts):
        y = head + i * (rh + 12)
        lay.card((M, y, W - M, y + rh), 18, fill=CARD, outline=diff_color(c.difficulty) + (170,), width=2)
    img = lay.composite_on(img)
    tile = cover_tile(cover, 360, 26)
    img.paste(tile, (M + 30, 62), tile)
    d = ImageDraw.Draw(img)
    tx = M + 420
    mw = W - M - 30 - tx
    text(d, tx, 70, "MUSE DASH · SONG", 22, CYAN, kind="bold")
    text(d, tx, 104, song.title, 46, WHITE, kind="bold", max_w=mw)
    alt = bool(song.name and song.name != song.title)
    if alt:
        text(d, tx, 164, song.name, 24, SUB, max_w=mw)
    lines = [
        ("曲师", song.artist),
        ("曲包", song.album_cn),
        ("BPM", song.bpm or "—"),
        ("谱师", " / ".join(dict.fromkeys(song.designers)) or "—"),
        ("编号", song.uid),
    ]
    y = 206 if alt else 180
    for k, v in lines:
        text(d, tx, y, k, 22, DIM)
        text(d, tx + 80, y, v, 22, WHITE, max_w=mw - 80)
        y += 38
    if nickname:
        text(d, tx, y + 4, f"下方为 {nickname} 的成绩", 20, PINK, max_w=mw)
    for i, c in enumerate(charts):
        y = head + i * (rh + 12)
        color = diff_color(c.difficulty)
        pill(d, M + 20, y + 16, diff_name(c.difficulty), 20, color)
        text(d, M + 24, y + 54, f"Lv.{c.level}", 26, WHITE, kind="num")
        text(d, M + 170, y + 14, "定数", 18, DIM)
        text(d, M + 170, y + 40, f"{c.relative:.2f}" if c.rated else "—", 34, CYAN, kind="num")
        text(d, M + 330, y + 14, "绝对难度", 18, DIM)
        text(d, M + 330, y + 40, f"{c.absolute:.2f}" if c.rated else "—", 30, SUB, kind="num")
        rec = (mine or {}).get(c.difficulty)
        if rec is not None:
            text(d, M + 520, y + 14, "我的成绩", 18, DIM)
            text(d, M + 520, y + 40, fmt_acc(rec.acc), 34, acc_color(rec.acc), kind="num")
            text(d, M + 720, y + 22, f"{rec.score:,} 分", 20, SUB)
            where = f"#{rec.rank:,} {platform_name(rec.platform)}" if rec.rank else platform_name(rec.platform)
            text(d, M + 720, y + 54, where, 18, DIM)
            if rec.value > 0:
                text(d, W - M - 24, y + 22, f"{rec.value:.2f}", 34, GOLD, kind="num", align="right")
                text(d, W - M - 24, y + 64, "Rating", 16, DIM, align="right")
        elif mine is not None:
            text(d, M + 520, y + 36, "还没有上榜成绩（或不在前 2000 名）", 20, DIM)
    footer(img)
    return to_jpeg(img)


HELP_SECTIONS: list[tuple[str, list[tuple[str, str]]]] = [
    ("绑定账号", [
        ("绑定 <游戏昵称 / 玩家ID>", "按昵称或 32 位 ID 绑定（数据来自上榜成绩）"),
        ("手机绑定 <手机号>", "官方账号短信登录，读取云存档全部成绩（私聊/群聊）"),
        ("邮箱绑定 <邮箱>", "私聊使用，邮件验证码绑定"),
        ("验证 <6位验证码>", "提交收到的验证码"),
        ("关联码 / 关联 <码>", "私聊生成关联码，在群里发送即可同步绑定"),
        ("解绑", "解除当前会话的绑定"),
    ]),
    ("查分", [
        ("b30", "生成 Best 30 成绩图"),
        ("rl / 信息", "个人信息卡：RL、排名、统计、趋势"),
        ("趋势", "RL 随时间变化图 + 排名变化"),
        ("成绩 [页码] [难度/等级]", "全部成绩分页，如「成绩 2」「成绩 大触」「成绩 12」"),
        ("更新", "立即从数据站拉取最新成绩（冷却 60 秒）"),
        ("推分", "推荐最能提升 RL 的谱面"),
    ]),
    ("曲目与其他", [
        ("查歌 <曲名>", "曲目信息、各难度定数与自己的成绩"),
        ("随机 [等级]", "随机一首谱面，如「随机 11」"),
        ("查人 <昵称>", "搜索数据站收录的玩家"),
        ("b30 <昵称>", "也可以直接查别人"),
    ]),
]


def render_help(prefix_note: str, verify_note: str) -> bytes:
    W = 1200
    rows = sum(len(items) for _, items in HELP_SECTIONS)
    H = 300 + rows * 66 + len(HELP_SECTIONS) * 84 + 200
    img = background(W, H, None)
    lay = Layer(img.size)
    lay.card((M, 36, W - M, 250), 28, fill=(16, 11, 38, 175), outline=(255, 255, 255, 46), width=2)
    y = 280
    blocks = []
    for title, items in HELP_SECTIONS:
        h = 64 + len(items) * 66
        lay.card((M, y, W - M, y + h), 22, fill=CARD)
        blocks.append((y, title, items))
        y += h + 20
    lay.card((M, y, W - M, y + 120), 22, fill=CARD_LIGHT)
    img = lay.composite_on(img)
    d = ImageDraw.Draw(img)
    text(d, M + 40, 62, "MUSE DASH 查分 BOT", 26, CYAN, kind="bold")
    text(d, M + 40, 100, "指令菜单", 60, WHITE, kind="bold")
    text(d, M + 40, 180, prefix_note, 22, SUB, max_w=W - 2 * M - 80)
    for by, title, items in blocks:
        text(d, M + 30, by + 18, title, 28, PINK, kind="bold")
        yy = by + 64
        for cmd, desc in items:
            text(d, M + 40, yy + 6, cmd, 24, WHITE, kind="bold", max_w=400)
            text(d, M + 460, yy + 8, desc, 21, SUB, max_w=W - 2 * M - 480)
            yy += 66
    text(d, M + 30, y + 18, "说明", 24, GOLD, kind="bold")
    text(d, M + 30, y + 54, verify_note, 19, SUB, max_w=W - 2 * M - 60)
    text(d, M + 30, y + 84, "昵称绑定的数据来自 musedash.moe：只含各平台排行榜前 2000 名（不含 Switch）。", 19, DIM, max_w=W - 2 * M - 60)
    footer(img)
    return to_jpeg(img)
