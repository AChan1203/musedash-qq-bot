"""指令解析与业务逻辑。

与 QQ 协议无关：输入 (Ctx, 文本)，输出 Reply 列表。app.py 负责收发消息，
run.py --test 直接调用这里做离线测试。
"""

from __future__ import annotations

import asyncio
import hmac
import logging
import math
import re
import statistics
import time
import unicodedata
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import partial
from typing import Any, Callable, Iterable

from . import __version__, rating
from .api_moe import PLAYER_ID_RE, MoeClient, MoeError
from .config import ASSET_DIR, Settings, add_admin
from .render import (
    ROWS_PER_PAGE, PlayerView, render_b30, render_help, render_profile, render_records,
    render_song, render_suggest, render_trend,
)
from .render.common import fmt_time
from .sender import Reply
from .songs import DIFF_ALIASES, DIFF_NAMES, Song, SongDB
from .official import CODE_RE, HEX32_RE, OfficialClient, OfficialError, normalize_phone, to_plays
from .store import Store, day_start, mask_phone
from .verify import Verifier, VerifyError, looks_like_phone

log = logging.getLogger("mdbot.commands")

MENTION_RE = re.compile(r"<@!?[A-Za-z0-9_\-]+>")
LINK_CODE_RE = re.compile(r"^[A-Z0-9]{6,12}$")
MAX_INPUT = 200
CANDIDATE_LIMIT = 8  # 候选玩家最多列出（并拉取成绩统计）的个数

ALIASES: dict[str, str] = {}


def _reg(name: str, *words: str) -> None:
    for w in words:
        ALIASES[w.lower()] = name


_reg("help", "help", "帮助", "菜单", "指令", "功能", "使用说明", "?", "？")
_reg("bind", "bind", "绑定", "绑定账号", "bd", "绑定信息", "我的绑定", "绑定状态", "查看绑定", "当前绑定")
_reg("unbind", "unbind", "解绑", "解除绑定", "取消绑定")
_reg("phone", "手机绑定", "phone", "手机", "电话绑定", "短信绑定", "手机号绑定", "手机号", "官方绑定", "官方登录",
     "官方账号", "官方账号绑定", "云存档", "云存档绑定", "同步云存档")
_reg("email", "邮箱绑定", "email", "邮箱", "mail", "邮件绑定")
_reg("verify", "验证", "verify", "code", "验证码")
_reg("update", "update", "更新", "刷新", "refresh", "更新成绩")
_reg("b30", "b30", "best30", "b", "best", "查分", "b30图")
_reg("info", "rl", "info", "信息", "我的", "me", "个人信息", "profile", "个人")
_reg("trend", "趋势", "history", "trend", "rl变化", "走势", "变化", "曲线", "rl趋势")
_reg("records", "成绩", "list", "全部成绩", "records", "scores", "all", "全部", "成绩列表")
_reg("song", "song", "查歌", "歌曲", "曲目", "查曲", "谱面")
_reg("suggest", "推分", "suggest", "推荐", "推分建议", "推分推荐")
_reg("random", "随机", "random", "随机一首", "rand", "随机谱面")
_reg("search", "查人", "search", "搜索", "找人", "搜人")
_reg("linkcode", "关联码", "linkcode", "获取关联码")
_reg("link", "关联", "link")
_reg("admin", "admin", "管理")
_SORTED_ALIASES = sorted(ALIASES, key=len, reverse=True)

SENSITIVE = {"phone", "email", "verify", "admin", "link", "linkcode"}
METHOD_LABELS = {
    "name": "游戏昵称绑定", "id": "玩家 ID 绑定", "official": "官方账号绑定",
    "sms": "手机号验证绑定", "email": "邮箱验证绑定", "link": "关联码同步",
}
AWAIT_PHONE_TTL = 300  # 发了不带号码的「手机绑定」后，这么久之内直接回复手机号也算数


def clean_text(text: str) -> str:
    t = MENTION_RE.sub(" ", text or "")
    t = unicodedata.normalize("NFKC", t)
    t = "".join(ch for ch in t if ch == "\n" or ch == " " or unicodedata.category(ch)[0] != "C")
    return re.sub(r"\s+", " ", t).strip()[:MAX_INPUT]


def _match(t: str) -> tuple[str | None, str]:
    first, _, rest = t.partition(" ")
    cmd = ALIASES.get(first.lower())
    if cmd:
        return cmd, rest.strip()
    low = t.lower()
    for alias in _SORTED_ALIASES:
        if low.startswith(alias):
            nxt = t[len(alias): len(alias) + 1]
            if alias.isascii() and alias[-1:].isalnum() and nxt.isascii() and nxt.isalnum():
                continue  # "bindings" 不是 "bind" + "ings"
            return ALIASES[alias], t[len(alias):].strip()
    return None, t


def parse(text: str) -> tuple[str | None, str]:
    """返回 (指令名, 参数)。指令名为 None 表示无法识别。"""
    t = clean_text(text)
    if t[:1] in ("/", "#"):
        t = t[1:].lstrip()
    low = t.lower()
    if low in ("", "md", "musedash"):
        return "help", ""
    for p in ("musedash", "md"):
        if low.startswith(p):
            rest = t[len(p):]
            if rest[:1] == " ":
                t = rest.strip()
                break
            if rest and _match(rest)[0]:
                t = rest
                break
    if not t:
        return "help", ""
    return _match(t)


_LOG_EMAIL_RE = re.compile(r"\S+@\S+")
# 5 位以上的数字串，允许中间夹空格 / 短横线 / 点（如 138 0013 8000、+86-138-0013-8000）
_LOG_NUM_RE = re.compile(r"\+?\d(?:[\s\-.]?\d){4,}")


def redact(cmd: str | None, args: str) -> str:
    """日志脱敏：未识别的输入（可能是直接粘贴的手机号/验证码）与敏感指令只记录长度，
    其余参数遮掉邮箱和 5 位以上的数字串。"""
    if cmd is None or cmd in SENSITIVE:
        return f"{cmd or 'unknown'} <{len(args)} chars>"
    if not args:
        return str(cmd)
    return f"{cmd} {_LOG_NUM_RE.sub('<num>', _LOG_EMAIL_RE.sub('<email>', args[:40]))}"


def echo(text: str, limit: int = 30) -> str:
    """回显用户输入时截断，并把尖括号换成全角，避免被解析成 QQ 富文本标签（如 <qqbot-at-everyone/>）。"""
    return text[:limit].replace("<", "＜").replace(">", "＞")


def safe_nick(value: Any, limit: int = 64) -> str:
    """外部来源（数据站 / 官方接口 / 云存档）的昵称：去掉控制符、方向控制符、零宽字符、
    孤立代理等（Unicode C 类），合并空白并截断，防止伪造多行回复或写库时编码出错。"""
    raw = re.sub(r"\s+", " ", str(value or ""))  # 换行 / 制表符等先变成空格
    text = "".join(ch for ch in raw if unicodedata.category(ch)[0] != "C")
    return re.sub(r"\s+", " ", text).strip()[:limit]


class UserError(Exception):
    """直接回复给用户的提示。"""


@dataclass(slots=True)
class Ctx:
    scene: str  # "group" | "c2c" | "test"
    openid: str
    group: str = ""

    @property
    def private(self) -> bool:
        return self.scene in ("c2c", "test")


@dataclass(slots=True)
class PlayerState:
    pid: str
    nickname: str
    data: dict[str, Any]
    records: list[rating.Record]
    rl: float
    fetched_at: float
    from_cache: bool
    moe_pid: str = ""  # 用来查数据站（历史曲线 / 排名）的玩家 ID；官方绑定且没有关联数据站账号时为空


@dataclass(slots=True)
class OfficialPending:
    """官方手机号登录的待验证状态：只放在内存里，过期即丢弃；手机号只用来调用官方登录接口。"""

    phone: str
    mask: str
    expires: float
    attempts: int = 0
    busy: bool = False


class Service:
    def __init__(
        self,
        settings: Settings,
        store: Store,
        moe: MoeClient,
        verifier: Verifier | None = None,
        official: OfficialClient | None = None,
    ) -> None:
        self.s = settings
        self.store = store
        self.moe = moe
        self.verifier = verifier
        # 官方账号登录：默认关闭（config.json 里 official.enabled=true 开启）；只在用户发起时才会联网
        self.official = official if official is not None else OfficialClient(getattr(settings, "official", None) or {})
        self._official_pending: dict[str, OfficialPending] = {}
        self._await_phone: dict[str, float] = {}
        self._official_lock = asyncio.Lock()
        self._official_inflight: set[str] = set()  # 正在发送验证码的 用户摘要 / 手机号摘要
        self._db: SongDB | None = None
        self._db_at = 0.0
        self._db_lock = asyncio.Lock()
        self._render_pool = ThreadPoolExecutor(
            max_workers=max(1, int(settings.render_concurrency)), thread_name_prefix="render"
        )
        self._hist_cache: dict[tuple[str, int], tuple[float, list[dict[str, float]]]] = {}
        self._update_last: dict[str, float] = {}
        self._link_tries: dict[str, list[float]] = {}
        self._claim_tries: dict[str, list[float]] = {}
        self._help_cache: tuple[float, tuple[bool, ...], bytes] | None = None
        self.counters: Counter[str] = Counter()
        self.started_at = time.time()
        self.admin_writer: Callable[[str], None] = add_admin  # 测试时替换，避免改动正式配置

    # ------------------------------------------------------------------ helpers
    async def songdb(self, force: bool = False) -> SongDB:
        async with self._db_lock:
            stale = time.time() - self._db_at > 6 * 3600
            if self._db is None or force or stale:
                try:
                    albums, diff = await asyncio.gather(self.moe.albums(), self.moe.diffdiff())
                    alias_path = ASSET_DIR / "aliases.json"
                    aliases = SongDB.load_aliases(alias_path) if alias_path.is_file() else None
                    self._db = await asyncio.to_thread(SongDB.build, albums, diff, aliases)
                    self._db_at = time.time()
                    log.info("song db ready: %d charts", len(self._db))
                except Exception as exc:  # 上游数据异常（含 OverflowError 等）时保留旧曲库
                    if self._db is None:
                        if isinstance(exc, MoeError):
                            raise
                        log.exception("song db build failed")
                        raise MoeError("曲库数据异常，请稍后再试") from exc
                    log.warning("song db refresh failed (%s), keeping old data", type(exc).__name__)
                    self._db_at = time.time() - 5 * 3600  # 1 小时后再试
            return self._db

    @staticmethod
    def _moe_missing(data: dict[str, Any]) -> bool:
        """musedash.moe 对没收录的玩家 ID 返回 user_id="404"、昵称 "User not Found" 和一条空成绩。"""
        user = data.get("user") if isinstance(data.get("user"), dict) else {}
        return str(user.get("user_id") or "") == "404" or str(user.get("nickname") or "") == "User not Found"

    @staticmethod
    def _merge_official(data: dict[str, Any], off: tuple[dict[str, Any], float]) -> dict[str, Any]:
        """把官方云存档成绩并进数据站数据（build_records 会对同一张谱取更好的成绩）。"""
        payload, ts = off
        plays = [p for p in (payload.get("plays") or []) if isinstance(p, dict)]
        merged = dict(data)
        merged["plays"] = [p for p in (data.get("plays") or []) if isinstance(p, dict)] + plays
        user = dict(data.get("user") or {}) if isinstance(data.get("user"), dict) else {}
        if not user.get("nickname") and payload.get("nickname"):
            user["nickname"] = str(payload["nickname"])[:64]
        merged["user"] = user
        merged["_official"] = {"fetched_at": ts, "count": len(plays), "moe": bool(data.get("plays"))}
        return merged

    @staticmethod
    def _moe_link(pid: str, off: tuple[dict[str, Any], float] | None) -> str:
        """这个玩家对应的数据站 ID：本身就是 32 位 ID 时用自己；官方绑定（pero-…）时用登录时
        记下的只读关联（只影响这份官方数据自己的展示，不会往数据站玩家名下写任何东西）。"""
        if PLAYER_ID_RE.fullmatch(pid):
            return pid
        if off is not None:
            link = str((off[0] or {}).get("moe_link") or "")
            if PLAYER_ID_RE.fullmatch(link):
                return link
        return ""

    async def load_player(self, pid: str, *, force: bool = False, source: str = "query") -> PlayerState:
        off = self.store.get_official(pid)
        moe_pid = self._moe_link(pid, off)
        if off is None:
            data, fetched_at, from_cache = await self.moe.player(pid, force=force)
        else:
            # 官方绑定：云存档快照 + 数据站（数据站没收录这个账号时只用云存档）
            data, fetched_at, from_cache = {}, off[1], True
            if moe_pid:
                try:
                    data, fetched_at, from_cache = await self.moe.player(moe_pid, force=force)
                except MoeError as exc:
                    log.info("moe has no data for official player %s: %s", pid[:8], type(exc).__name__)
                if self._moe_missing(data):  # 数据站对没收录的 ID 也返回 200 + 占位数据
                    data, fetched_at, from_cache = {}, off[1], True
            data = self._merge_official(data, off)
        db = await self.songdb()
        recs = rating.build_records(data, db)
        rl = rating.compute_rl(recs)
        nick = safe_nick((data.get("user") or {}).get("nickname")) or pid[:8]
        st = PlayerState(pid, nick, data, recs, rl, fetched_at, from_cache, moe_pid)
        if not from_cache:
            self.store.update_binding_nickname(pid, nick)
            self.store.add_snapshot(pid, rl, rating.b30_average(recs), len(recs), source)
        return st

    async def history(self, st: PlayerState) -> list[dict[str, float]]:
        mp = st.moe_pid if st.moe_pid else st.pid
        if not PLAYER_ID_RE.fullmatch(mp):
            return []
        try:
            number = int(st.data.get("diffHistoryNumber") or 0)
        except (TypeError, ValueError, OverflowError):  # int(float("inf")) 抛 OverflowError
            number = 0
        if number <= 0:
            return []
        key = (mp, number)
        hit = self._hist_cache.get(key)
        if hit and time.time() - hit[0] < 3600:
            return hit[1]
        try:
            hist = await self.moe.diff_history(mp, number)
        except MoeError as exc:
            log.warning("diff history failed for %s: %s", mp[:8], exc)
            return []
        if len(self._hist_cache) > 256:
            self._hist_cache.clear()
        self._hist_cache[key] = (time.time(), hist)
        return hist

    def snaps(self, pid: str) -> list[tuple[float, float]]:
        return [(float(s["ts"]), float(s["rl"])) for s in self.store.snapshots(pid, limit=2000)]

    def view(self, st: PlayerState, hist: list[dict[str, float]], delta: float | None = None) -> PlayerView:
        rank = None
        if hist and hist[-1].get("rank"):
            rank = int(hist[-1]["rank"])
        return PlayerView(
            nickname=st.nickname,
            player_id=st.pid,
            rl=st.rl,
            b30_avg=rating.b30_average(st.records),
            total=len(st.records),
            eligible=sum(1 for r in st.records if r.eligible),
            ap=sum(1 for r in st.records if r.is_ap),
            rank=rank,
            fetched_at=st.fetched_at,
            delta=delta,
            from_cache=st.from_cache,
        )

    async def covers(self, songs: Iterable[Song | None]) -> dict[str, bytes]:
        names = list(dict.fromkeys(s.cover for s in songs if s is not None and s.cover))
        if not names:
            return {}
        try:
            return await asyncio.wait_for(self.moe.covers(names), timeout=45)
        except (asyncio.TimeoutError, MoeError) as exc:
            log.warning("cover download incomplete (%s), using disk cache", type(exc).__name__)
            out: dict[str, bytes] = {}
            for n in names:
                raw = self.moe.cover_cached(n)
                if raw:
                    out[n] = raw
            return out

    async def render(self, fn: Callable[..., bytes], *args: Any, **kwargs: Any) -> Reply:
        # 专用线程池：请求超时被取消后，已开始的渲染继续占用池内线程，新渲染只能排队，
        # 不会像 to_thread + 信号量那样在后台无限叠加；尚未开始的任务会随取消一起出队。
        loop = asyncio.get_running_loop()
        data = await loop.run_in_executor(self._render_pool, partial(fn, *args, **kwargs))
        self.counters["images"] += 1
        return Reply.image_of(data)

    def is_admin(self, ctx: Ctx) -> bool:
        return ctx.private and ctx.openid in self.s.admins

    def _unbound_hint(self, ctx: Ctx) -> str:
        at = "" if ctx.private else "@我 "
        lines = ["你还没有绑定 Muse Dash 账号，两种方式任选："]
        if self.official.enabled:
            how = f"{at}发送" if self._official_here(ctx) else "私聊我发送"
            lines.append(f"· {how}「手机绑定 手机号」：官方账号短信验证码登录，读取云存档里的全部成绩（最全）")
        lines.append(f"· {at}发送「绑定 游戏昵称」：使用数据站收录的成绩，例如：绑定 Atriiy")
        if ctx.scene == "group":
            lines.append("已经在私聊绑定过？私聊我发送「关联码」，再在本群发送「关联 关联码」即可同步。")
        elif not self.official.enabled and self.verifier and (
            self.verifier.available("sms") or self.verifier.available("email")
        ):
            lines.append("以前用手机号/邮箱验证过？发送「手机绑定 手机号」可以找回绑定。")
        return "\n".join(lines)

    async def resolve_player(self, query: str, *, strict: bool) -> tuple[str, str]:
        """昵称/ID → (player_id, 昵称)。无法唯一确定时抛出带候选列表的 UserError。"""
        q = query.strip()
        if not q:
            raise UserError("请提供游戏昵称或 32 位玩家 ID")
        if len(q) > 40:
            raise UserError("昵称太长了（最多 40 个字符）")
        low = q.lower()
        if PLAYER_ID_RE.match(low):
            return low, ""
        results = await self.moe.search(q)
        if not results:
            msg = (f"数据站没有收录「{echo(q, 40)}」。\n只有在任一谱面的 Steam/移动端排行榜前 2000 名中出现过的玩家才会被收录；"
                   "昵称需与游戏内完全一致，也可以直接使用 32 位玩家 ID。")
            if self.official.enabled:
                msg += "\n没进过前 2000 名也没关系：发送「手机绑定 手机号」用官方账号绑定，直接读取云存档里的成绩。"
            raise UserError(msg)
        exact = [r for r in results if r[0] == q] or [r for r in results if r[0].lower() == low]
        if len(exact) == 1:
            return exact[0][1], exact[0][0]
        if not strict and not exact and len(results) == 1:
            return results[0][1], results[0][0]
        cands = exact or results
        head = f"有 {len(cands)} 个玩家叫「{echo(q, 40)}」" if exact else f"没有完全同名的玩家，找到 {len(cands)} 个相近的"
        lines = [head + "，请改用对应的 32 位玩家 ID 重新发送："]
        lines += await self._describe_candidates(cands[:CANDIDATE_LIMIT])
        if len(cands) > CANDIDATE_LIMIT:
            lines.append(f"……还有 {len(cands) - CANDIDATE_LIMIT} 个，请输入更完整的昵称")
        lines.append("可以根据收录谱面数和 RL 分辨哪个是你自己的账号。")
        raise UserError("\n".join(lines))

    async def _describe_candidates(self, cands: list[tuple[str, str]]) -> list[str]:
        """给候选玩家附上收录谱面数 / RL / 平台，帮用户认出自己的账号。
        统计拉取失败或超时（共 25 秒）时只列昵称和 ID，不影响候选列表本身。"""
        stats: list[tuple[int, float, str] | None] = [None] * len(cands)
        if cands:
            try:
                db = await self.songdb()

                async def one(pid: str) -> tuple[int, float, str]:
                    data, _, _ = await self.moe.player(pid)
                    recs = rating.build_records(data, db)
                    return len(recs), rating.compute_rl(recs), self._platform_summary(recs)

                res = await asyncio.wait_for(
                    asyncio.gather(*(one(pid) for _, pid in cands), return_exceptions=True), timeout=25
                )
                stats = [r if isinstance(r, tuple) else None for r in res]
            except (asyncio.TimeoutError, MoeError) as exc:
                log.info("candidate stats unavailable: %s", type(exc).__name__)
        # 收录谱面多（其次 RL 高）的排前面：同名账号里通常就是玩家常用的那个
        order = sorted(range(len(cands)), key=lambda i: (-stats[i][0], -stats[i][1]) if stats[i] else (1, 0.0))
        lines: list[str] = []
        for n, i in enumerate(order, 1):
            nick, pid = cands[i]
            s = stats[i]
            if s:
                desc = f"收录 {s[0]} 张谱 · RL {s[1]:.2f}" + (f" · {s[2]}" if s[2] else "")
            else:
                desc = "（成绩统计获取失败）"
            lines.append(f"{n}. {echo(nick, 40)}  {desc}\n   {pid}")
        return lines

    @staticmethod
    def _platform_summary(records: list[rating.Record]) -> str:
        c: Counter[str] = Counter()
        for r in records:
            for p in (r.platforms or [r.platform]):
                if p:
                    c[p] += 1
        return " / ".join(f"{rating.platform_name(p)} {n}" for p, n in c.most_common())

    def _coverage_lines(self, st: PlayerState) -> list[str]:
        """收录谱面不足 30 张时的详细说明：数据站只抓排行榜前 2000 名，B30/RL 会偏低。"""
        n = len(st.records)
        if n >= 30:
            return []
        if st.data.get("_official"):
            return [f"注意：官方云存档和数据站里一共只有 {n} 张谱的成绩，B30 没有填满，RL 会偏低。"]
        plat = self._platform_summary(st.records)
        return [
            f"注意：数据站只收录到这个账号 {n} 张谱的成绩" + (f"（{plat}）" if plat else "") + "，B30 没有填满，RL 会明显偏低。",
            "原因：musedash.moe 只抓取各谱面 Steam / 移动端排行榜的前 2000 名，没进前 2000 的成绩和 Switch 上的成绩都拿不到。",
            "如果你实际打过的谱远多于此，多半就是这个原因；也请确认这个昵称确实是你的账号"
            "（发送「查人 昵称」可以列出同名玩家，看收录谱面数和 RL 核对）。",
        ]

    def _coverage_short(self, st: PlayerState) -> str:
        n = len(st.records)
        if n >= 30:
            return ""
        if st.data.get("_official"):
            return f"注：官方云存档和数据站里一共只有 {n} 张谱的成绩，B30 未满 30 张，RL 会偏低。"
        return (f"注：数据站只收录到 {n} 张谱的成绩（只抓取各谱面排行榜前 2000 名，不含 Switch），"
                "B30 未满 30 张，RL 会偏低。")

    def _take_refresh(self, ctx: Ctx, pid: str) -> bool:
        """绑定时顺带强制刷新一次玩家数据；与「更新」共用冷却，防止反复绑定刷数据站。"""
        return self._take_cooldown(ctx, pid) <= 0

    def _take_cooldown(self, ctx: Ctx, pid: str) -> float:
        """同时按玩家和按用户冷却（防止一个人轮换大量玩家 ID 强制刷新数据站）。
        返回还需等待的秒数；<= 0 表示已占用本次刷新。"""
        now = time.time()
        cd = float(self.s.update_cooldown_seconds)
        ukey = "u:" + ctx.openid
        last = max(self._update_last.get(pid, 0.0), self._update_last.get(ukey, 0.0))
        if now - last < cd:
            return cd - (now - last)
        if len(self._update_last) > 2000:
            self._update_last = {k: v for k, v in self._update_last.items() if now - v < cd}
        self._update_last[pid] = now
        self._update_last[ukey] = now
        return 0.0

    def _release_cooldown(self, ctx: Ctx, pid: str) -> None:
        """刷新失败（数据站不可用等）时退回冷却，用户可以马上重试。"""
        self._update_last.pop(pid, None)
        self._update_last.pop("u:" + ctx.openid, None)

    async def target(self, ctx: Ctx, args: str) -> tuple[str, bool]:
        """查询目标：有参数查别人，没参数查自己的绑定。返回 (player_id, 是否本人)。"""
        q = args.strip()
        if q:
            if looks_like_phone(q):
                raise UserError(self._phone_warning(ctx))
            pid, _ = await self.resolve_player(q, strict=False)
            b = self.store.get_binding(ctx.openid)
            return pid, bool(b and b["player_id"] == pid)
        b = self.store.get_binding(ctx.openid)
        if not b:
            raise UserError(self._unbound_hint(ctx))
        return str(b["player_id"]), True

    def _phone_warning(self, ctx: Ctx) -> str:
        if self.official.enabled:
            if ctx.private:
                return "看起来你发的是手机号。要用官方账号（短信验证码）绑定，请发送「手机绑定 手机号」"
            if self._official_here(ctx):
                return ("看起来你发的是手机号。要用官方账号绑定，请 @我 发送「手机绑定 手机号」（群聊也可以）。\n"
                        "群里其他人能看到手机号，介意的话请撤回刚才的消息，改为私聊我绑定。")
            return "为保护隐私，手机号绑定只能在私聊中进行。请撤回刚才的消息，然后私聊我发送「手机绑定 手机号」"
        if ctx.private:
            return "看起来你发的是手机号。要用手机号验证绑定，请发送「手机绑定 手机号」"
        return "为保护隐私，手机号绑定只能在私聊中进行。请撤回刚才的消息，然后私聊我发送「手机绑定 手机号」"

    # ------------------------------------------------------------------ dispatch
    def _route_bare(self, ctx: Ctx, text: str) -> tuple[str | None, str]:
        """没有指令词、只发了一串数字时：有待验证的官方绑定就当作「验证」，
        刚发过不带号码的「手机绑定」就当作「手机绑定 手机号」。"""
        digits = re.sub(r"[\s\-]", "", clean_text(text))
        if digits.startswith("+86"):
            digits = digits[3:]
        if not (digits.isascii() and digits.isdigit()):
            return None, text
        key = self._official_key(ctx)
        if key in self._official_pending and CODE_RE.fullmatch(digits):
            return "verify", digits
        if (self.official.enabled and len(digits) == 11 and looks_like_phone(digits)
                and self._await_phone.get(key, 0.0) > time.time()):
            return "phone", digits
        return None, text

    async def handle(self, ctx: Ctx, text: str) -> tuple[str, list[Reply]]:
        cmd, args = parse(text)
        if cmd is None:
            cmd, args = self._route_bare(ctx, text)
        if cmd is None:
            self.counters["unknown"] += 1
            if looks_like_phone(args):
                return "unknown", [Reply.text_of(self._phone_warning(ctx))]
            return "unknown", [Reply.text_of("没听懂这个指令～发送「帮助」查看全部指令")]
        self.counters["cmd:" + cmd] += 1
        fn = getattr(self, "cmd_" + cmd)
        try:
            replies = await fn(ctx, args)
        except UserError as exc:
            replies = [Reply.text_of(str(exc))]
        except VerifyError as exc:
            replies = [Reply.text_of(str(exc))]
        except OfficialError as exc:
            self.counters["official_errors"] += 1
            replies = [Reply.text_of(str(exc))]
        except MoeError as exc:
            self.counters["moe_errors"] += 1
            replies = [Reply.text_of(f"{exc}")]
        return cmd, replies

    # ------------------------------------------------------------------ commands
    async def cmd_help(self, ctx: Ctx, args: str) -> list[Reply]:
        flags = (
            bool(self.verifier and self.verifier.available("sms")),
            bool(self.verifier and self.verifier.available("email")),
            bool(self.official.enabled),
            bool(getattr(self.official, "allow_group", True)),
        )
        hit = self._help_cache
        if hit and hit[1] == flags and time.time() - hit[0] < 3600:
            return [Reply.image_of(hit[2])]
        if flags[2] and flags[3]:
            note = "手机绑定：官方账号短信登录，读取云存档全部成绩；群里发号码别人看得到，介意请私聊。"
        elif flags[2]:
            note = "手机绑定：官方账号短信登录，读取云存档全部成绩；仅限私聊，绑定后可用「关联码」同步到群。"
        elif flags[0] or flags[1]:
            chans = "、".join(n for n, ok in (("短信", flags[0]), ("邮件", flags[1])) if ok)
            note = f"验证码绑定已开通（{chans}），只能在私聊中使用；验证过的号码可以在换号/换群后找回绑定。"
        else:
            note = "手机/邮箱验证码绑定需要管理员先配置短信或邮件服务；未开通时请用「绑定 游戏昵称」。"
        prefix = "群聊里 @我 后发送指令，私聊直接发送。指令前可加 / 或 md，例如「/b30」「md rl」。"
        reply = await self.render(render_help, prefix, note)
        self._help_cache = (time.time(), flags, reply.data or b"")
        return [reply]

    def _bind_menu(self, ctx: Ctx) -> str:
        """「绑定」不带参数：显示当前绑定状态和所有绑定方式。"""
        at = "" if ctx.private else "@我 "
        b = self.store.get_binding(ctx.openid)
        lines: list[str] = []
        if b:
            lines.append(f"当前绑定：{b['nickname']}（{METHOD_LABELS.get(str(b.get('method')), str(b.get('method')))}）")
            if b.get("phone_mask"):
                lines.append(f"关联手机号：{b['phone_mask']}")
            off = self.store.get_official(str(b["player_id"]))
            if off:
                n = len((off[0] or {}).get("plays") or [])
                lines.append(f"官方云存档：{n} 张谱的成绩，同步于 {fmt_time(off[1])}")
            lines.append("换绑 / 重新同步：")
        else:
            lines.append("你还没有绑定 Muse Dash 账号，两种方式任选：")
        if self.official.enabled:
            how = at if self._official_here(ctx) else "私聊我发送"
            lines.append(f"① {how}「手机绑定 手机号」：官方账号短信验证码登录，读取云存档里的全部成绩（最全，推荐）")
            lines.append(f"② {at}「绑定 游戏昵称」或「绑定 32位玩家ID」：使用数据站 musedash.moe 的成绩"
                         "（只收录各谱面排行榜前 2000 名）")
        else:
            lines.append(f"· {at}「绑定 游戏昵称」或「绑定 32位玩家ID」，例如：绑定 Atriiy")
        if ctx.private:
            lines.append("在群里也想用：私聊发送「关联码」，再在群里 @我 发送「关联 关联码」，不用重新验证。")
        else:
            lines.append("已经在私聊绑定过？私聊我发送「关联码」，再在本群 @我 发送「关联 关联码」即可同步。")
        if b:
            lines.append(f"解除绑定：{at}「解绑」")
        return "\n".join(lines)

    async def cmd_bind(self, ctx: Ctx, args: str) -> list[Reply]:
        q = args.strip()
        if not q:
            return [Reply.text_of(self._bind_menu(ctx))]
        if looks_like_phone(q):
            raise UserError(self._phone_warning(ctx))
        pid, _ = await self.resolve_player(q, strict=True)
        refreshed = self._take_refresh(ctx, pid)
        st = await self.load_player(pid, force=refreshed, source="bind")
        old = self.store.get_binding(ctx.openid)
        verified = self.verifier.take_verified(ctx.openid) if (self.verifier and ctx.private) else None
        method = "id" if PLAYER_ID_RE.match(q.lower()) else "name"
        if verified:
            self.store.set_binding(
                ctx.openid, scene=ctx.scene, player_id=pid, nickname=st.nickname, method=verified.channel,
                phone_hash=verified.target_hash, phone_mask=verified.target_mask,
            )
            self.store.sync_phone_group(verified.target_hash, player_id=pid, nickname=st.nickname)
        else:
            # 群聊里经关联码同步来的绑定（带着别人的手机号哈希）改绑到别的账号时脱离该组；
            # 只有私聊中的绑定（手机号/邮箱验证者本人）才能带动同组的其它绑定，群聊绑定不能反向改写。
            detach = bool(not ctx.private and old and old.get("phone_hash") and old.get("player_id") != pid)
            self.store.set_binding(
                ctx.openid, scene=ctx.scene, player_id=pid, nickname=st.nickname, method=method,
                **({"phone_hash": "", "phone_mask": ""} if detach else {}),
            )
            if ctx.private and old and old.get("phone_hash"):
                self.store.sync_phone_group(old["phone_hash"], player_id=pid, nickname=st.nickname)
        lines = [
            f"绑定成功：{st.nickname}",
            f"RL {st.rl:.4f} · 收录 {len(st.records)} 张谱 · AP {sum(1 for r in st.records if r.is_ap)}",
        ]
        if verified:
            lines.append(f"已关联{'手机号' if verified.channel == 'sms' else '邮箱'} {verified.target_mask}")
        if old and old.get("player_id") != pid:
            lines.append(f"（已替换原来的绑定：{old.get('nickname')}）")
        cover = self._coverage_lines(st)
        if cover:
            lines += cover
        else:
            lines.append("说明：成绩来自 musedash.moe，只包含进入各谱面排行榜前 2000 名的成绩（不含 Switch）。")
        moe_ts = _moe_time(st.data.get("lastUpdate"))
        if moe_ts:
            lines.append(f"数据站最近一次抓取：{fmt_time(moe_ts)}")
        if refreshed and st.from_cache:
            lines.append("（数据站暂时无法访问，以上是 bot 缓存的数据，稍后可发送「更新」重试）")
        lines.append("发送「b30」查看成绩图，「帮助」查看全部指令")
        if ctx.scene == "group":
            lines.append("提示：群聊中的绑定只对本群有效。")
        return [Reply.text_of("\n".join(lines))]

    async def cmd_unbind(self, ctx: Ctx, args: str) -> list[Reply]:
        b = self.store.get_binding(ctx.openid)
        if not b:
            raise UserError("当前没有绑定任何账号")
        self.store.delete_binding(ctx.openid)
        pid = str(b["player_id"])
        lines = [f"已解除绑定（{b['nickname']}）。"]
        # 没有任何绑定再用到这个玩家时，顺手删掉从官方云存档读来的成绩
        if self.store.count_bindings_for(pid) == 0 and self.store.delete_official(pid):
            lines.append("从官方云存档读取的成绩也已一并删除。")
        elif self.store.get_official(pid):
            lines.append("其它会话（私聊/群聊）还绑定着这个账号，云存档成绩暂时保留。")
        lines.append("bot 保存的 RL 历史快照会保留，重新绑定后继续使用。")
        return [Reply.text_of("\n".join(lines))]

    async def cmd_b30(self, ctx: Ctx, args: str) -> list[Reply]:
        pid, _ = await self.target(ctx, args)
        st = await self.load_player(pid)
        top = rating.best_n(st.records, 30)
        hist = await self.history(st)
        covers = await self.covers(r.chart.song for r in top if r.chart)
        out = [await self.render(render_b30, self.view(st, hist), top, covers)]
        note = self._coverage_short(st)
        if note:
            out.append(Reply.text_of(note))
        return out

    async def cmd_info(self, ctx: Ctx, args: str) -> list[Reply]:
        pid, _ = await self.target(ctx, args)
        st = await self.load_player(pid)
        hist = await self.history(st)
        covers = await self.covers(r.chart.song for r in st.records[:6] if r.chart)
        series = [(h["ts"], h["rl"]) for h in hist]
        out = [await self.render(render_profile, self.view(st, hist), st.records, covers, series, self.snaps(pid))]
        note = self._coverage_short(st)
        if note:
            out.append(Reply.text_of(note))
        return out

    async def cmd_trend(self, ctx: Ctx, args: str) -> list[Reply]:
        pid, _ = await self.target(ctx, args)
        st = await self.load_player(pid)
        hist = await self.history(st)
        top = st.records[0].chart.song if st.records and st.records[0].chart else None
        covers = await self.covers([top])
        bg = covers.get(top.cover) if top else None
        rl_series = [(h["ts"], h["rl"]) for h in hist]
        rank_series = [(h["ts"], float(h["rank"])) for h in hist if h.get("rank")]
        reply = await self.render(render_trend, self.view(st, hist), rl_series, rank_series, self.snaps(pid), bg)
        return [reply]

    async def cmd_records(self, ctx: Ctx, args: str) -> list[Reply]:
        page, diff, level, ap_only = 1, None, None, False
        rest: list[str] = []
        tokens = args.split()
        i = 0
        while i < len(tokens):
            tok = tokens[i]
            low = tok.lower()
            i += 1
            if low in DIFF_ALIASES:
                diff = DIFF_ALIASES[low]
                continue
            if low in ("ap", "仅ap", "全ap", "100%"):
                ap_only = True
                continue
            if low in ("lv", "lv.", "等级", "level") and i < len(tokens) and re.fullmatch(r"\d{1,2}", tokens[i]):
                level = str(int(tokens[i]))
                i += 1
                continue
            m = re.fullmatch(r"(?:lv\.?|level|等级)(\d{1,2})|(\d{1,2})级", low)
            if m:
                level = str(int(m.group(1) or m.group(2)))
                continue
            m = re.fullmatch(r"(?:p|第)?(\d{1,3})页?", low)
            if m:
                page = max(1, int(m.group(1)))
                continue
            rest.append(tok)
        pid, _ = await self.target(ctx, " ".join(rest))
        st = await self.load_player(pid)
        index = {id(r): n for n, r in enumerate(st.records, 1)}
        rows = [
            r for r in st.records
            if (diff is None or r.difficulty == diff) and (level is None or r.level == level) and (not ap_only or r.is_ap)
        ]
        pages = max(1, math.ceil(len(rows) / ROWS_PER_PAGE))
        page = min(page, pages)
        chunk = rows[(page - 1) * ROWS_PER_PAGE: page * ROWS_PER_PAGE]
        desc = [DIFF_NAMES[diff]] if diff is not None else []
        if level is not None:
            desc.append(f"Lv.{level}")
        if ap_only:
            desc.append("仅 AP")
        hist = await self.history(st)
        covers = await self.covers(r.chart.song for r in chunk if r.chart)
        reply = await self.render(
            render_records, self.view(st, hist), [(index[id(r)], r) for r in chunk], covers,
            page=page, pages=pages, total=len(rows), filter_desc=" · ".join(desc) or "全部难度",
        )
        out = [reply]
        if pages > 1 and page < pages:
            out.append(Reply.text_of(f"第 {page}/{pages} 页，发送「成绩 {page + 1}」查看下一页"))
        return out

    async def cmd_update(self, ctx: Ctx, args: str) -> list[Reply]:
        pid, _ = await self.target(ctx, args)
        wait = self._take_cooldown(ctx, pid)
        if wait > 0:
            raise UserError(f"刚刚更新过，请 {int(wait) + 1} 秒后再试")
        try:
            return await self._do_update(ctx, pid)
        except Exception:
            self._release_cooldown(ctx, pid)
            raise

    async def _do_update(self, ctx: Ctx, pid: str) -> list[Reply]:
        db = await self.songdb()
        off = self.store.get_official(pid)
        mp = self._moe_link(pid, off)
        old = self.store.cached_player(mp) if mp else None
        old_data = old[0] if old else None
        if off is not None:
            old_data = self._merge_official(old_data or {}, off)
        old_recs = rating.build_records(old_data, db) if old_data is not None else None
        prev = self.store.snapshots(pid, limit=1)
        prev_rl = float(prev[-1]["rl"]) if prev else (rating.compute_rl(old_recs) if old_recs else None)
        st = await self.load_player(pid, force=True, source="update")
        if st.from_cache and off is None:
            raise UserError("数据站暂时无法访问，没能拉取到最新数据，请稍后再试")
        delta = st.rl - prev_rl if prev_rl is not None else None
        changes: list[tuple[rating.Record, rating.Record | None]] = []
        if old_recs is not None:
            before = {(r.uid, r.difficulty): r for r in old_recs}
            for r in st.records:
                o = before.get((r.uid, r.difficulty))
                if o is None or r.acc > o.acc + 1e-9:
                    changes.append((r, o))
        rl_line = f"RL {st.rl:.4f}"
        if delta is not None:
            rl_line += f"（{delta:+.4f}）" if abs(delta) >= 0.00005 else "（无变化）"
        lines = [f"{st.nickname} 的数据已更新", rl_line + f" · 收录 {len(st.records)} 张谱"]
        if changes:
            lines.append(f"新增/提升了 {len(changes)} 条成绩：")
            for r, o in changes[:8]:
                tag = f"{DIFF_NAMES[r.difficulty]}{r.level}"
                if o is None:
                    lines.append(f"· [新] {r.title} {tag} {r.acc:.2f}%")
                else:
                    lines.append(f"· {r.title} {tag} {o.acc:.2f}% → {r.acc:.2f}%")
            if len(changes) > 8:
                lines.append(f"……共 {len(changes)} 条")
        elif old_recs is not None:
            lines.append("成绩没有变化。")
        moe_ts = _moe_time(st.data.get("lastUpdate"))
        if moe_ts:
            lines.append(f"数据站最近一次抓取：{fmt_time(moe_ts)}")
        if off is not None:
            lines.append(f"官方云存档成绩同步于 {fmt_time(off[1])}；在游戏里上传云存档后，重新「手机绑定」即可同步最新成绩。")
        else:
            lines.append("提示：数据站会定时抓取排行榜，刚打出的成绩要等它下一次抓取后才查得到；没进排行榜前 2000 名的成绩不会被收录。")
        note = self._coverage_short(st)
        if note:
            lines.append(note)
        lines.append("发送「b30」查看最新成绩图")
        return [Reply.text_of("\n".join(lines))]

    async def cmd_suggest(self, ctx: Ctx, args: str) -> list[Reply]:
        pid, _ = await self.target(ctx, args)
        st = await self.load_player(pid)
        db = await self.songdb()
        items = rating.suggestions(st.records, db, limit=8)
        top = rating.best_n(st.records, 30)
        accs = [r.rl_acc for r in top if r.rl_acc is not None]
        typical = statistics.median(accs) if accs else 95.0
        hist = await self.history(st)
        covers = await self.covers(s.chart.song for s in items)
        return [await self.render(render_suggest, self.view(st, hist), items, covers, typical)]

    async def cmd_song(self, ctx: Ctx, args: str) -> list[Reply]:
        q = args.strip()
        if not q:
            raise UserError("用法：查歌 曲名（支持中文名、原名、别名和部分匹配）")
        db = await self.songdb()
        hits = db.search(q, limit=6)
        if not hits:
            raise UserError(f"没有找到曲目「{echo(q)}」")
        return await self._song_card(ctx, db, hits[0], others=hits[1:])

    async def _song_card(self, ctx: Ctx, db: SongDB, song: Song, *, others: list[Song] | None = None, note: str = "") -> list[Reply]:
        mine: dict[int, rating.Record] | None = None
        nick = ""
        b = self.store.get_binding(ctx.openid)
        if b:
            try:
                st = await self.load_player(str(b["player_id"]))
                mine = {r.difficulty: r for r in st.records if r.uid == song.uid}
                nick = st.nickname
            except MoeError:
                mine = None
        covers = await self.covers([song])
        out = [await self.render(render_song, song, db.song_charts(song.uid), covers.get(song.cover), mine, nick)]
        texts = [note] if note else []
        if others:
            texts.append("其他匹配：" + " / ".join(s.title for s in others[:5]))
        if texts:
            out.append(Reply.text_of("\n".join(texts)))
        return out

    async def cmd_random(self, ctx: Ctx, args: str) -> list[Reply]:
        db = await self.songdb()
        a = args.strip().lower()
        chart = None
        if not a:
            chart = db.random_chart()
        else:
            m = re.fullmatch(r"(?:lv\.?|等级)?\s*(\d{1,2}(?:\.\d{1,2})?)\s*[-~～到]\s*(\d{1,2}(?:\.\d{1,2})?)", a)
            if m:
                lo, hi = sorted((float(m.group(1)), float(m.group(2))))
                chart = db.random_chart(lo=lo, hi=hi + 0.0001)
            else:
                m = re.fullmatch(r"(?:lv\.?|等级)?\s*(\d{1,2})\s*级?", a)
                if m:
                    chart = db.random_chart(level=str(int(m.group(1))))
                elif a in DIFF_ALIASES:
                    d = DIFF_ALIASES[a]
                    pool = [c for c in db.rated_charts() if c.difficulty == d]
                    chart = pool[int(time.time() * 1000) % len(pool)] if pool else None
                else:
                    raise UserError("用法：随机、随机 11、随机 11.5-12（定数范围）或 随机 大触")
        if chart is None:
            raise UserError("没有符合条件的谱面")
        note = f"随机到：{chart.song.title} [{DIFF_NAMES[chart.difficulty]} {chart.level}]"
        if chart.rated:
            note += f" 定数 {chart.relative:.2f}"
        return await self._song_card(ctx, db, chart.song, note=note)

    async def cmd_search(self, ctx: Ctx, args: str) -> list[Reply]:
        q = args.strip()
        if not q:
            raise UserError("用法：查人 游戏昵称")
        if looks_like_phone(q):
            raise UserError(self._phone_warning(ctx))
        res = await self.moe.search(q[:40])
        if not res:
            raise UserError(f"数据站没有收录「{echo(q)}」")
        shown = res[:CANDIDATE_LIMIT]
        lines = [f"找到 {len(res)} 个玩家" + (f"，只显示前 {len(shown)} 个" if len(res) > len(shown) else "") + "："]
        lines += await self._describe_candidates(shown)
        lines.append("发送「b30 玩家ID」直接查看成绩，「绑定 玩家ID」绑定对应的账号")
        return [Reply.text_of("\n".join(lines))]

    async def cmd_linkcode(self, ctx: Ctx, args: str) -> list[Reply]:
        if not ctx.private:
            raise UserError("关联码只能在私聊中获取：请私聊我发送「关联码」")
        b = self.store.get_binding(ctx.openid)
        if not b:
            raise UserError("请先在私聊中绑定账号（「手机绑定 手机号」或「绑定 游戏昵称」），再获取关联码")
        code = self.store.create_link_code(ctx.openid)
        return [Reply.text_of(
            f"关联码：{code}\n10 分钟内有效，只能使用一次。\n"
            f"在群里 @我 发送「关联 {code}」，即可把当前绑定（{b['nickname']}）同步到那个群。\n请不要把关联码发给别人。"
        )]

    async def cmd_link(self, ctx: Ctx, args: str) -> list[Reply]:
        if ctx.private:
            raise UserError("「关联」用于把私聊里的绑定同步到群聊：请在群里 @我 发送「关联 关联码」。\n"
                            "私聊中请直接「手机绑定 手机号」（官方账号）或「绑定 游戏昵称」；发送「绑定」可查看当前绑定。")
        code = re.sub(r"\s+", "", args).upper()
        if not LINK_CODE_RE.match(code):
            raise UserError("用法：关联 关联码\n关联码请私聊我发送「关联码」获取")
        now = time.time()
        tries = [t for t in self._link_tries.get(ctx.openid, []) if now - t < 600]
        if len(tries) >= 10:
            raise UserError("尝试次数太多了，请 10 分钟后再试")
        tries.append(now)
        self._link_tries[ctx.openid] = tries
        if len(self._link_tries) > 5000:
            self._link_tries = {k: v for k, v in self._link_tries.items() if v and now - v[-1] < 600}
        src = self.store.consume_link_code(code)
        if not src:
            raise UserError("关联码无效或已过期（有效期 10 分钟，只能使用一次）")
        b = self.store.get_binding(src)
        if not b:
            raise UserError("关联码对应的账号已经解除绑定")
        self.store.set_binding(
            ctx.openid, scene=ctx.scene, player_id=str(b["player_id"]), nickname=str(b["nickname"]), method="link",
            phone_hash=b.get("phone_hash") or None, phone_mask=b.get("phone_mask") or None,
        )
        return [Reply.text_of(f"关联成功！当前会话已绑定：{b['nickname']}\n发送「b30」查看成绩图")]

    async def _verify_request(self, ctx: Ctx, args: str, channel: str) -> list[Reply]:
        what = "手机号" if channel == "sms" else "邮箱"
        cmd = "手机绑定" if channel == "sms" else "邮箱绑定"
        if not ctx.private:
            msg = f"为保护隐私，{what}绑定只能在私聊中进行。"
            msg += f"请撤回刚才的消息，然后私聊我发送「{cmd} {what}」。" if args.strip() else f"请私聊我发送「{cmd} {what}」。"
            return [Reply.text_of(msg)]
        if not self.verifier or not self.verifier.available(channel):
            service = "短信" if channel == "sms" else "邮件"
            return [Reply.text_of(
                f"{what}验证码服务还没有开通（需要管理员配置{service}发送服务）。\n现在可以先用「绑定 游戏昵称」直接绑定。\n"
                f"说明：这里的{what}验证只用于在 bot 内确认身份、找回绑定，不会登录游戏账号，"
                "成绩数据始终来自 musedash.moe（只收录各谱面排行榜前 2000 名）。"
            )]
        parts = args.split(maxsplit=1)
        if not parts:
            example = "13800000000" if channel == "sms" else "name@example.com"
            return [Reply.text_of(
                f"用法：{cmd} {what} [游戏昵称或ID]\n"
                f"· 带上昵称：验证后直接绑定该账号，例如「{cmd} {example} Atriiy」\n"
                f"· 不带昵称：已绑定则为当前绑定关联{what}；否则找回该{what}以前关联的账号\n"
                f"说明：{what}验证只用于在 bot 内确认身份、找回绑定，不会登录游戏账号，也不会读取游戏内的存档。"
            )]
        target_raw = parts[0]
        player_q = parts[1].strip() if len(parts) > 1 else ""
        pid = nick = ""
        if player_q:
            pid, nick = await self.resolve_player(player_q, strict=True)
            if not nick:
                nick = (await self.load_player(pid, source="bind")).nickname
        mask = await self.verifier.request(ctx.openid, channel, target_raw, player_id=pid, nickname=nick)
        minutes = max(1, int(self.s.verify_code_ttl // 60))
        lines = [f"验证码已发送到 {mask}，{minutes} 分钟内有效。", "请发送「验证 验证码」完成验证，例如：验证 123456"]
        lines.append(f"验证通过后将绑定：{nick}" if nick else "验证通过后会自动找回或关联绑定。")
        return [Reply.text_of("\n".join(lines))]

    async def cmd_phone(self, ctx: Ctx, args: str) -> list[Reply]:
        if self.official.enabled:
            if not self._official_here(ctx):
                self._await_phone.pop(self._official_key(ctx), None)
                return [Reply.text_of(
                    "为保护隐私，本 bot 的手机号绑定只能在私聊中进行：请私聊我发送「手机绑定 手机号」。\n"
                    "私聊绑定后发送「关联码」，再回到本群 @我 发送「关联 关联码」即可在群里使用。"
                )]
            return await self._official_request(ctx, args)
        return await self._verify_request(ctx, args, "sms")

    def _official_here(self, ctx: Ctx) -> bool:
        """当前会话能否用官方手机号登录：私聊总是可以；群聊由配置 official.allow_group 决定。"""
        return bool(self.official.enabled) and (ctx.private or bool(getattr(self.official, "allow_group", False)))

    # ------------------------------------------------------------------ 官方账号（手机号验证码登录，私聊 / 群聊）
    @staticmethod
    def _official_key(ctx: Ctx) -> str:
        return f"{ctx.scene}|{ctx.group}|{ctx.openid}"

    def _official_cleanup(self, now: float) -> None:
        if len(self._official_pending) > 100 or any(p.expires <= now for p in self._official_pending.values()):
            self._official_pending = {k: p for k, p in self._official_pending.items() if p.expires > now}
        if len(self._await_phone) > 100 or any(t <= now for t in self._await_phone.values()):
            self._await_phone = {k: t for k, t in self._await_phone.items() if t > now}

    def official_status(self) -> dict[str, Any]:
        now = time.time()
        out: dict[str, Any] = {
            "enabled": bool(self.official.enabled),
            "pending": sum(1 for p in self._official_pending.values() if p.expires > now),
            "sent_today": self.store.verify_count(since=day_start(now), channel="official"),
            "daily_global": int(self.official.num("daily_global")),
            "login_ok": int(self.counters["official_login_ok"]),
            "login_fail": int(self.counters["official_login_fail"]),
        }
        out.update(self.store.count_official())
        return out

    async def _official_request(self, ctx: Ctx, args: str) -> list[Reply]:
        raw = args.strip()
        if not raw:
            now = time.time()
            self._official_cleanup(now)
            self._await_phone[self._official_key(ctx)] = now + AWAIT_PHONE_TTL
            b = self.store.get_binding(ctx.openid)
            at = "" if ctx.private else "@我 "
            lines = [
                "用法：手机绑定 手机号（你的 PeroPero 官方账号绑定的手机号）",
                f"现在{at}直接回复手机号也可以（5 分钟内有效）。",
            ]
            if b and b.get("phone_mask"):
                lines.append(f"上次绑定用的是 {b['phone_mask']}；重新同步云存档也是走这个流程。")
            lines += [
                "流程：官方给这个手机号发短信验证码 → 你把验证码发给我 → 我用验证码登录官方账号，"
                "读取云存档里的全部成绩并绑定（不受数据站前 2000 名的限制）。",
                ("· 私聊、群聊都能用；群聊里其他群员能看到手机号和验证码，介意请私聊。"
                 if getattr(self.official, "allow_group", True)
                 else "· 只能在私聊中使用；绑定后发送「关联码」，可以同步到群里使用。"),
                "· 验证码只用来登录这一次，登录凭证用完即丢；只保存成绩和打码后的手机号（用于找回绑定），"
                "不保存完整手机号、验证码和登录凭证。",
                "· 需要先在游戏里用手机号登录过官方账号并上传过云存档。",
            ]
            return [Reply.text_of("\n".join(lines))]
        phone = normalize_phone(raw) or normalize_phone(raw.split()[0])
        if not phone:
            raise UserError("手机号格式不对：请发送「手机绑定 11 位手机号」（目前只支持中国大陆手机号）")
        conf = self.official
        who = self.store.who(ctx.openid)
        rhash = self.store.digest("official-phone:" + phone)
        # 额度检查 + 占位放在锁里（同步、很快）；真正的网络发送在锁外，避免一个慢请求把所有人的发码都卡住。
        # 正在发送中的请求先计入额度（_official_inflight），发送完成后再写入数据库事件。
        async with self._official_lock:
            now = time.time()
            if who in self._official_inflight or rhash in self._official_inflight:
                raise UserError("上一条验证码还在发送中，请稍等几秒")
            last = self.store.verify_last(who)
            wait = conf.num("send_interval") - (now - last) if last else 0.0
            if wait > 0:
                raise UserError(f"发送太频繁了，请 {int(wait) + 1} 秒后再试")
            since = day_start(now)
            if self.store.verify_count(since=since, who=who, channel="official") >= int(conf.num("daily_per_user")):
                raise UserError("你今天获取验证码的次数已达上限，明天再试吧")
            if self.store.verify_count(since=since, target_hash=rhash) >= int(conf.num("daily_per_phone")):
                raise UserError("这个手机号今天获取验证码的次数已达上限，明天再试吧")
            inflight = len(self._official_inflight) // 2
            if self.store.verify_count(since=since, channel="official") + inflight >= int(conf.num("daily_global")):
                raise UserError("今天的验证码发送总量已达上限，请明天再试")
            self._official_inflight.update((who, rhash))
        ok = False
        try:
            await conf.send_code(phone)
            ok = True
        finally:
            self._official_inflight.discard(who)
            self._official_inflight.discard(rhash)
            self.store.add_verify_event(who, rhash, "official", ok)
            self.counters["official_send_ok" if ok else "official_send_fail"] += 1
        now = time.time()
        ttl = conf.num("code_ttl")
        self._official_cleanup(now)
        mask = mask_phone(phone)
        self._official_pending[self._official_key(ctx)] = OfficialPending(phone=phone, mask=mask, expires=now + ttl)
        self._await_phone.pop(self._official_key(ctx), None)
        at = "" if ctx.private else "@我 "
        lines = [
            f"已请官方向 {mask} 发送短信验证码，{max(1, int(ttl // 60))} 分钟内有效。",
            f"收到后{at}直接把验证码发给我就行（或发送「验证 验证码」），例如：验证 123456",
            "提醒：验证码等同于官方账号的登录密码，我只用它登录一次读取云存档，不会保存，也请不要发给别人。",
            "如果这个手机号没注册过 PeroPero 账号，官方可能会自动建一个空账号；游戏里也可能需要重新登录一次。",
        ]
        if not ctx.private:
            lines.append("这里是群聊：其他群员能看到手机号和验证码，建议绑定后撤回。绑定只对本群生效。")
        return [Reply.text_of("\n".join(lines))]

    async def _official_verify(self, ctx: Ctx, args: str, key: str, pend: OfficialPending) -> list[Reply]:
        code = re.sub(r"[^0-9]", "", unicodedata.normalize("NFKC", args))  # 「验证码是 123 456」也认
        if not CODE_RE.fullmatch(code):
            raise UserError("用法：验证 验证码（短信里的数字），例如：验证 123456")
        if pend.busy:
            raise UserError("正在登录官方账号，请稍等…")
        limit = int(self.official.num("max_attempts"))
        pend.attempts += 1
        if pend.attempts > limit:
            self._official_pending.pop(key, None)
            raise UserError("验证码错误次数太多，这次验证已作废。请重新发送「手机绑定 手机号」获取新的验证码")
        pend.busy = True
        try:
            res = await self.official.login_and_fetch(pend.phone, code)
        except OfficialError as exc:
            self.counters["official_login_fail"] += 1
            if exc.retry_code and pend.attempts < limit:
                raise UserError(f"{exc}\n请核对后重新发送「验证 验证码」（还可以再试 {limit - pend.attempts} 次）") from None
            self._official_pending.pop(key, None)
            raise
        finally:
            pend.busy = False
        self._official_pending.pop(key, None)
        self.counters["official_login_ok"] += 1
        return await self._official_bind(ctx, pend, res)

    async def _official_bind(self, ctx: Ctx, pend: OfficialPending, res: Any) -> list[Reply]:
        db = await self.songdb()
        # 云存档可能很大：转换放到线程里，避免卡住事件循环
        plays, base = await asyncio.to_thread(
            to_plays, res.highest, chart_exists=lambda u, d: db.chart(u, d) is not None
        )
        uid = str(res.user_id or "").strip().lower()
        off_nick = safe_nick(res.nickname)
        old = self.store.get_binding(ctx.openid)
        old_pid = str(old["player_id"]) if old else ""
        moe_link = ""
        if HEX32_RE.fullmatch(uid):
            pid = uid
        elif res.user_id:
            # 官方 ID 与数据站格式不同：成绩一律存到这个官方账号自己的 ID 下。
            # 绝不按昵称写进某个数据站玩家名下——昵称可以随便改，「绑定」也不验证身份，否则可以污染别人的成绩。
            pid = "pero-" + self.store.digest("pero-user:" + str(res.user_id))[:24]
            if (old and HEX32_RE.fullmatch(old_pid) and off_nick
                    and safe_nick(old.get("nickname")).lower() == off_nick.lower()):
                moe_link = old_pid  # 与当前绑定的数据站玩家同名：只读关联，合并显示（不修改那个玩家的任何数据）
        else:
            raise UserError("官方账号登录成功，但官方没有返回玩家 ID，暂时无法绑定（接口可能有变化），请联系管理员")
        if not plays and moe_link:
            pid = moe_link  # 云存档里没有成绩：保持当前的数据站绑定，不写入任何数据
        if plays:
            payload: dict[str, Any] = {"nickname": off_nick, "plays": plays, "diff_base": base, "format": res.save_format}
            if moe_link:
                payload["moe_link"] = moe_link
            self.store.set_official(pid, payload)
        st: PlayerState | None = None
        try:
            st = await self.load_player(pid, force=self._take_refresh(ctx, pid), source="official")
        except MoeError as exc:  # 云存档没有成绩、数据站也没收录
            log.info("official bind without data for %s: %s", pid[:8], type(exc).__name__)
        nick = off_nick or (st.nickname if st else "") or pid[:8]
        phone_hash = self.store.digest(f"sms:{pend.phone}")  # 与旧短信验证同一身份摘要，可互相找回绑定
        self.store.set_binding(
            ctx.openid, scene=ctx.scene, player_id=pid, nickname=nick, method="official",
            phone_hash=phone_hash, phone_mask=pend.mask,
        )
        self.store.sync_phone_group(phone_hash, player_id=pid, nickname=nick)
        if old_pid and old_pid != pid and self.store.count_bindings_for(old_pid) == 0:
            self.store.delete_official(old_pid)  # 换绑后没人再用的旧官方存档，与「解绑」一致地清理掉
        if st is not None and st.from_cache and plays:
            self.store.add_snapshot(pid, st.rl, rating.b30_average(st.records), len(st.records), "official")
        lines = [f"官方账号验证成功！已绑定：{nick}（手机号 {pend.mask}）"]
        if old and old_pid != pid:
            lines.append(f"（已替换原来的绑定：{safe_nick(old.get('nickname'), 40)}）")
        if plays:
            lines.append(f"从官方云存档读到 {len(plays)} 张谱的成绩。")
            if moe_link:
                lines.append("已与数据站上的同名玩家合并显示（官方成绩单独保存，不会写进数据站玩家名下）。")
        else:
            lines.append(res.save_note or "云存档里没有读到成绩。")
            lines.append("暂时只能显示数据站（musedash.moe）收录的成绩。")
        if st is not None:
            lines.append(f"当前 RL {st.rl:.2f} · 共 {len(st.records)} 张谱")
            lines.append("发送「b30」查看成绩图，「rl」查看 RL 详情。")
        lines.append("云存档成绩不会自动更新：在游戏里上传云存档后，重新「手机绑定」即可同步。"
                     "（云存档不记录角色/精灵，这部分成绩一律按可计入 RL 处理。）")
        if not ctx.private:
            lines.append("这个绑定只对本群有效；验证码已经用掉失效，建议撤回刚才含手机号的消息。")
        else:
            lines.append("在群里也想用：发送「关联码」，再到群里 @我 发送「关联 关联码」，不用再收验证码。")
        return [Reply.text_of("\n".join(lines))]

    async def cmd_email(self, ctx: Ctx, args: str) -> list[Reply]:
        return await self._verify_request(ctx, args, "email")

    async def cmd_verify(self, ctx: Ctx, args: str) -> list[Reply]:
        key = self._official_key(ctx)
        pend = self._official_pending.get(key)
        if pend is not None:
            if pend.expires > time.time():
                return await self._official_verify(ctx, args, key, pend)
            self._official_pending.pop(key, None)
            raise UserError("验证码已过期，请重新发送「手机绑定 手机号」获取新的验证码")
        if not ctx.private:
            if self.official.enabled:
                return [Reply.text_of("没有待验证的手机绑定（或已过期）。请先 @我 发送「手机绑定 手机号」获取验证码。")]
            return [Reply.text_of("验证码只能在私聊中提交，请撤回刚才的消息并私聊我。")]
        if not self.verifier or not (self.verifier.available("sms") or self.verifier.available("email")):
            if self.official.enabled:
                raise UserError("没有待验证的手机绑定（或已过期）。请先发送「手机绑定 手机号」获取验证码。")
            raise UserError("验证码服务未开通")
        code = re.sub(r"\s+", "", args)
        if not re.fullmatch(r"\d{4,8}", code):
            raise UserError("用法：验证 验证码（6 位数字）")
        p = self.verifier.confirm(ctx.openid, code)
        what = "手机号" if p.channel == "sms" else "邮箱"
        cmd = "手机绑定" if p.channel == "sms" else "邮箱绑定"
        if p.player_id:
            self.store.set_binding(
                ctx.openid, scene=ctx.scene, player_id=p.player_id, nickname=p.nickname, method=p.channel,
                phone_hash=p.target_hash, phone_mask=p.target_mask,
            )
            self.store.sync_phone_group(p.target_hash, player_id=p.player_id, nickname=p.nickname)
            msg = f"验证成功！已绑定 {p.nickname}，并关联{what} {p.target_mask}。"
        else:
            b = self.store.get_binding(ctx.openid)
            found = self.store.find_binding_by_phone(p.target_hash) if not b else None
            if b:
                self.store.set_phone(ctx.openid, p.target_hash, p.target_mask)
                msg = (f"验证成功！已为当前绑定（{b['nickname']}）关联{what} {p.target_mask}。\n"
                       f"以后换号或在别处使用时，私聊发送「{cmd} {what}」并验证即可找回绑定。")
            elif found:
                self.store.set_binding(
                    ctx.openid, scene=ctx.scene, player_id=str(found["player_id"]), nickname=str(found["nickname"]),
                    method=p.channel, phone_hash=p.target_hash, phone_mask=p.target_mask,
                )
                msg = f"验证成功！已找回绑定：{found['nickname']}"
            else:
                self.verifier.remember_verified(ctx.openid, p)
                msg = (f"验证成功！这个{what}还没有关联过游戏账号。\n"
                       f"请在 10 分钟内发送「绑定 游戏昵称」，绑定时会自动关联该{what}。")
        return [Reply.text_of(msg)]

    async def cmd_admin(self, ctx: Ctx, args: str) -> list[Reply]:
        sub, _, rest = args.strip().partition(" ")
        sub = sub.lower()
        if sub == "claim":
            if not ctx.private:
                raise UserError("请在私聊中使用")
            now = time.time()
            tries = [t for t in self._claim_tries.get(ctx.openid, []) if now - t < 3600]
            if len(tries) >= 5:
                raise UserError("尝试次数过多，请 1 小时后再试")
            tries.append(now)
            self._claim_tries[ctx.openid] = tries
            if len(self._claim_tries) > 5000:
                self._claim_tries = {k: v for k, v in self._claim_tries.items() if v and now - v[-1] < 3600}
            token = rest.strip()
            expected = self.s.admin_claim_token
            if not expected or not token or not hmac.compare_digest(token.encode(), expected.encode()):
                await asyncio.sleep(1.0)
                raise UserError("认领码无效")
            self.s.admin_claim_token = ""  # 先作废再写盘（之间没有 await），并发的第二个正确认领会落空
            try:
                await asyncio.to_thread(self.admin_writer, ctx.openid)
            except Exception:
                self.s.admin_claim_token = expected
                raise
            if ctx.openid not in self.s.admins:
                self.s.admins.append(ctx.openid)
            log.warning("admin claimed by %s", self.store.who(ctx.openid))
            return [Reply.text_of("认领成功，你已成为管理员（认领码已作废）。发送「admin status」查看运行状态。")]
        if not self.is_admin(ctx):
            return [Reply.text_of("没听懂这个指令～发送「帮助」查看全部指令")]
        if sub in ("", "status", "状态"):
            up = int(time.time() - self.started_at)
            vs = self.verifier.status() if self.verifier else {}
            lines = [
                f"MuseDash Bot v{__version__}",
                f"运行 {up // 3600} 小时 {up % 3600 // 60} 分",
                f"绑定 {self.store.count_bindings()} · 快照 {self.store.count_snapshots()}",
                f"曲库 {len(self._db) if self._db else 0} 首 · {len(self._db.charts) if self._db else 0} 张谱 · 渲染 {self.counters['images']} 张",
                f"数据站请求 {self.moe.stats.get('requests', 0)} · 失败 {self.moe.stats.get('errors', 0)}",
                f"短信 {'已开通' if vs.get('sms') else '未开通'} · 邮件 {'已开通' if vs.get('email') else '未开通'} · 今日验证码 {vs.get('sent_today', 0)}",
            ]
            top = sorted(((k[4:], v) for k, v in self.counters.items() if k.startswith("cmd:")), key=lambda kv: -kv[1])[:6]
            if top:
                lines.append("常用：" + "，".join(f"{k} {v}" for k, v in top))
            return [Reply.text_of("\n".join(lines))]
        if sub in ("refresh", "刷新"):
            db = await self.songdb(force=True)
            self._help_cache = None
            return [Reply.text_of(f"曲库已刷新：{len(db)} 首 · {len(db.charts)} 张谱")]
        return [Reply.text_of("admin status | admin refresh")]


def _moe_time(value: Any) -> float | None:
    try:
        v = float(value)
    except (TypeError, ValueError):
        if isinstance(value, str):
            try:
                from datetime import datetime

                return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
            except ValueError:
                return None
        return None
    if v > 1e12:
        v /= 1000.0
    return v if v > 1e9 else None
