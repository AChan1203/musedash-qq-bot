"""官方账号（PeroPero 账号中心）手机号验证码登录 + 读取 Muse Dash 云存档成绩。

接口来自游戏客户端（手机号登录面板 / 账号登录 / 云存档同步），请求格式只用无效参数探测过：

1. 发送验证码  GET  {user_base}api/v1/auth/phone_login_code?phone=...   （请求头 ClientId: musedash）
2. 验证码登录  POST {user_base}api/v1/auth/g_phone_login  {"phone","code"}  → 账号中心 token
3. 游戏登录    POST {game_base}user/account-login       {"token"}         → 游戏 auth + 玩家资料
4. 读取云存档  GET  {game_base}musedash/v2/save          Authorization     → 存档（JSON / base64 / Odin 二进制）

返回统一是 {"code","msg","data"}，code 为 0 表示成功。

安全约束：
- 手机号、验证码、token、auth 只在内存里用一次，不落盘、不写日志；
- 网络异常只记录异常类型名（aiohttp 的异常文本可能带有含手机号的 URL）；
- 存档只提取成绩（highest）和昵称，原始存档不保存；
- 解析失败时只记录存档的“结构”（键名 / 类型 / 长度），不记录任何值。
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
import math
import re
import struct
import unicodedata
import zlib
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import urljoin, urlsplit

import aiohttp

log = logging.getLogger("mdbot.official")

PHONE_RE = re.compile(r"(?:\+?86)?(1[3-9][0-9]{9})", re.ASCII)
CODE_RE = re.compile(r"[0-9]{4,8}", re.ASCII)
HEX32_RE = re.compile(r"[0-9a-f]{32}", re.ASCII)
HIGHEST_UID_RE = re.compile(r"(.+)_([0-9])", re.ASCII)
MAX_BODY = 16 * 1024 * 1024  # 云存档最大 16 MB
# 解析一份云存档的资源预算（防“解压炸弹”和 Odin 引用反复展开的“十亿笑声”）：
INFLATE_BUDGET = 4 * MAX_BODY  # 整份存档所有 gzip/zlib 解压输出的累计上限
NODE_BUDGET = 1_000_000  # Odin 树展开（含嵌套二进制）的节点总数上限
STEP_BUDGET = 10_000_000  # 所有 Odin 读取器累计读取的条目上限（同一段二进制被引用多次会被重复解析）
PARSE_BUDGET = 8 * MAX_BODY  # 交给 JSON / base64 / Odin 解码的数据累计上限（同一段数据被引用多次会被重复解码）
MAX_SCORES = 20_000  # 成绩条目上限（游戏全部谱面也只有几千张）
NICK_MAX = 32  # 来自服务器 / 存档的昵称清洗后最长字符数

DEFAULTS: dict[str, Any] = {
    # 官方接口未公开文档，默认关闭：需要在 config.json 里写 "official": {"enabled": true} 才会启用
    "enabled": False,
    "allow_group": False,  # 群聊里能否发起官方登录（手机号会出现在群消息里，默认只允许私聊）
    "user_base": "https://user.peropero.net/",
    "game_base": "https://prpr-muse-dash.peropero.net/",
    "client_id": "musedash",
    "user_agent": "MuseCatAI-QQBot/1.0",
    "headers": {},  # 额外请求头（如 Platform / Version）。config.json 的 official 段只接受数字 / 字符串 / 布尔值，需要时直接改这里
    "send_code_path": "api/v1/auth/phone_login_code",
    "send_code_params": {},
    "login_path": "api/v1/auth/g_phone_login",
    "game_login_path": "user/account-login",
    "game_login_extra": {},  # 额外的游戏登录字段（如 product）
    "save_paths": ["musedash/v2/save"],
    "save_params": {},
    "auth_prefixes": ["", "Bearer "],
    "timeout": 25.0,
    "code_ttl": 300.0,
    "send_interval": 60.0,
    "daily_per_user": 5,
    "daily_per_phone": 5,
    "daily_global": 200,
    "max_attempts": 5,
}

# 官方返回的英文错误 → 中文说明（只做提示，原文也会带上）
_MSG_HINTS = (
    ("phone is null", "手机号为空"),
    ("phone or code is null", "手机号或验证码为空"),
    ("params not valid", "参数无效"),
    ("unauthorized", "登录凭证无效或已过期"),
    ("expire", "验证码已过期"),
    ("too many", "请求太频繁"),
    ("frequent", "请求太频繁"),
    ("limit", "超出次数限制"),
    ("code", "验证码错误或已失效"),
    ("captcha", "需要人机验证"),
    ("not exist", "账号不存在"),
    ("not found", "账号不存在"),
)


class OfficialError(Exception):
    """可以直接回复给用户的错误（不含手机号 / 验证码 / token）。"""

    def __init__(self, message: str, *, retry_code: bool = False) -> None:
        super().__init__(message)
        self.retry_code = retry_code  # True：验证码错误，可以重新输入验证码


def normalize_phone(text: str) -> str | None:
    t = re.sub(r"[\s\-()（）]", "", text or "")
    m = PHONE_RE.fullmatch(t)
    return m.group(1) if m else None


def _scrub(text: str) -> str:
    """服务器返回的提示原文：去掉邮箱、像 token 的长串、长数字串 / 带分隔符的手机号（可能回显）、截断。"""
    # 先去掉控制 / 格式字符（如 U+202E 反转、U+200B 零宽）并合并空白：否则零宽字符能把手机号拆开躲过遮罩，
    # 最后清洗时又被拼回原样；手机号 / 长数字也要在邮箱之前遮掉，以免和紧挨着的邮箱被切成一段而漏掉一部分
    t = _clean_text(text, 2000)
    t = re.sub(r"(?<!\d)1[3-9]\d(?:[\s\-－.．()（）]{0,3}\d){8}(?!\d)", "***", t)
    t = re.sub(r"\d{5,}", "***", t)
    # 邮箱：整段非空白里中间带 @ 的就整段遮掉（逐段判断，长文本也是线性时间；\S+@\S+ 会回溯成平方级）
    t = re.sub(r"\S+", lambda m: "***" if "@" in m.group()[1:-1] else m.group(), t)
    t = re.sub(r"[A-Za-z0-9_\-.]{16,}", "***", t)
    t = t.replace("<", "＜").replace(">", "＞")
    return _clean_text(t, 80)


def _server_msg(body: Any) -> str:
    parts: list[str] = []
    if isinstance(body, dict):
        msg = body.get("msg") or body.get("message") or body.get("error")
        if isinstance(msg, str) and msg.strip():
            parts.append(msg.strip())
        data = body.get("data")
        if isinstance(data, dict):
            err = data.get("err") or data.get("error") or data.get("msg")
            if isinstance(err, str) and err.strip():
                parts.append(err.strip())
        # data 是字符串时不再原样回显：失败响应里的 data 可能是 token 之类的值
    raw = "；".join(dict.fromkeys(parts)) or "未知错误"
    low = raw.lower()
    hint = next((zh for key, zh in _MSG_HINTS if key in low), "")
    text = _scrub(raw)
    return f"{hint}（{text}）" if hint else text


def _ok_code(code: Any) -> bool:
    return code in (0, 200, "0", "200", None)


def _body_mentions(body: Any, needle: str) -> bool:
    """响应体序列化后（小写）是否包含 needle；结构异常（嵌套过深等）一律按“不包含”处理。"""
    if body is None:
        return False
    try:
        return needle in json.dumps(body, ensure_ascii=False).lower()
    except (TypeError, ValueError, RecursionError):
        return False


def _envelope(status: int, body: Any, what: str) -> Any:
    if isinstance(body, dict) and "code" in body:
        if status < 400 and _ok_code(body.get("code")) and body.get("code") is not None:
            data = body.get("data")
            # 有的接口不包 data，字段直接放在顶层：这时把整个响应交给调用方去找
            return body if data is None else data
        raise OfficialError(f"{what}失败：{_server_msg(body)}")
    if status >= 400:
        raise OfficialError(f"{what}失败：官方服务器返回 HTTP {status}" + (f"，{_server_msg(body)}" if body else ""))
    return body


def _find_key(obj: Any, names: tuple[str, ...], *, want: type | tuple[type, ...] = str, depth: int = 0) -> Any:
    """在嵌套 dict / list 里按优先级找第一个指定类型的字段（键名不区分大小写）。"""
    if depth > 5:
        return None
    if isinstance(obj, dict):
        lowered = {str(k).lower(): v for k, v in obj.items()}
        for n in names:
            v = lowered.get(n.lower())
            if isinstance(v, want) and not isinstance(v, bool) and v not in ("", None):
                return v
        for v in obj.values():
            if isinstance(v, (dict, list)):
                hit = _find_key(v, names, want=want, depth=depth + 1)
                if hit is not None:
                    return hit
    elif isinstance(obj, list):
        for v in obj[:50]:
            hit = _find_key(v, names, want=want, depth=depth + 1)
            if hit is not None:
                return hit
    return None


def shape(obj: Any, depth: int = 0) -> str:
    """只描述结构（键名、类型、长度），用于排查解析失败；绝不包含值。"""
    if depth > 3:
        return "…"
    if isinstance(obj, dict):
        items = list(obj.items())[:12]
        # 键名来自服务器 / 存档：repr 转义换行等控制字符，防止伪造日志行
        inner = ",".join(f"{str(k)[:24]!r}:{shape(v, depth + 1)}" for k, v in items)
        return "{" + inner + (",…" if len(obj) > 12 else "") + "}"
    if isinstance(obj, list):
        return f"list[{len(obj)}]" + (f"<{shape(obj[0], depth + 1)}>" if obj else "")
    if isinstance(obj, (bytes, bytearray)):
        return f"bytes({len(obj)})"
    if isinstance(obj, str):
        return f"str({len(obj)})"
    return type(obj).__name__


def _clean_text(text: Any, limit: int) -> str:
    """服务器 / 存档里的文字：去掉控制、格式（U+202E 反转、U+200B 零宽等）、代理项和私用区字符
    （Unicode 类别 C*），空白合并成一个空格，最长 limit 个字符。"""
    if not isinstance(text, str):
        text = "" if text is None else str(text)
    text = text[: max(limit, 1) * 32]  # 逐字符处理前先截短：超长文字（最大 16 MB）不能在这里耗时
    kept = "".join(
        " " if ch.isspace() else ch for ch in text if ch.isspace() or not unicodedata.category(ch).startswith("C")
    )
    return " ".join(kept.split())[:limit].strip()


def clean_nickname(text: Any) -> str:
    """昵称：来自官方登录响应或云存档，展示 / 入库前统一清洗。"""
    return _clean_text(text, NICK_MAX)


@dataclass(slots=True)
class OfficialResult:
    user_id: str = ""
    nickname: str = ""
    highest: list[dict[str, Any]] = field(default_factory=list)
    save_ok: bool = False
    save_note: str = ""
    save_format: str = ""


def _flag(value: Any) -> bool:
    """严格的开关解析：只有 true / 1 / "true" / "yes" / "on" 才算开启（bool("false") 是 True，不能直接用）。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value == 1
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return False


class OfficialClient:
    def __init__(self, conf: dict[str, Any] | None = None) -> None:
        merged = dict(DEFAULTS)
        for k, v in (conf or {}).items():
            if k in DEFAULTS and v is not None:
                merged[k] = v
        self.conf = merged
        self._session: aiohttp.ClientSession | None = None

    # ------------------------------------------------------------------ basics
    @property
    def enabled(self) -> bool:
        return _flag(self.conf.get("enabled"))

    @property
    def allow_group(self) -> bool:
        return _flag(self.conf.get("allow_group"))

    def num(self, key: str) -> float:
        try:
            v = float(self.conf.get(key, DEFAULTS[key]))
        except (TypeError, ValueError):
            v = float(DEFAULTS[key])
        return v if math.isfinite(v) and v > 0 else float(DEFAULTS[key])

    def _url(self, base_key: str, path: str) -> str:
        base = str(self.conf[base_key])
        if not base.endswith("/"):
            base += "/"
        url = urljoin(base, str(path).lstrip("/"))
        # 路径来自配置：拼出来的地址必须仍在配置的官方域名下（拒绝写成其他主机的绝对地址）
        b, u = urlsplit(base), urlsplit(url)
        if (u.scheme.lower(), u.netloc.lower()) != (b.scheme.lower(), b.netloc.lower()):
            raise OfficialError("官方接口地址配置有误（不在官方域名下），请联系管理员")
        return url

    async def _sess(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self.num("timeout")),
                headers={"User-Agent": str(self.conf.get("user_agent") or DEFAULTS["user_agent"])},
                # 不保存任何 Cookie：会话被所有用户共用，服务器下发的 Cookie 不能串到别人的请求里
                cookie_jar=aiohttp.DummyCookieJar(),
            )
        return self._session

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        h = {"ClientId": str(self.conf.get("client_id") or "musedash"), "Accept": "application/json"}
        hdrs = self.conf.get("headers")
        if isinstance(hdrs, dict):
            h.update({str(k): str(v) for k, v in hdrs.items()})
        if extra:
            h.update(extra)
        return h

    async def _request_full(
        self,
        method: str,
        url: str,
        *,
        what: str,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, Any, bytes, dict[str, str]]:
        sess = await self._sess()
        try:
            async with sess.request(
                method, url, params=params, json=json_body, headers=headers or self._headers(), allow_redirects=False
            ) as resp:
                status = resp.status
                hdrs = {str(k).lower(): str(v) for k, v in resp.headers.items()}
                # 按块读完整个响应（content.read(n) 只返回当前已到达的部分，可能把存档截断），
                # 一旦超过上限立即放弃，不再继续接收
                if resp.content_length is not None and resp.content_length > MAX_BODY:
                    raise OfficialError(f"{what}失败：官方返回的数据过大")
                buf = bytearray()
                async for chunk in resp.content.iter_chunked(65536):
                    buf += chunk
                    if len(buf) > MAX_BODY:
                        raise OfficialError(f"{what}失败：官方返回的数据过大")
                raw = bytes(buf)
        except asyncio.TimeoutError:
            log.warning("official %s timeout", what)
            raise OfficialError(f"{what}超时：官方服务器没有响应，请稍后再试") from None
        except aiohttp.ClientError as exc:
            log.warning("official %s network error: %s", what, type(exc).__name__)
            raise OfficialError(f"{what}失败：连接官方服务器出错，请稍后再试") from None
        body: Any = None
        try:
            body = json.loads(raw.decode("utf-8-sig"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            body = None
        log.info("official %s -> HTTP %d (%d bytes)", what, status, len(raw))
        return status, body, raw, hdrs

    async def _request(self, method: str, url: str, **kw: Any) -> tuple[int, Any, bytes]:
        status, body, raw, _ = await self._request_full(method, url, **kw)
        return status, body, raw

    # ------------------------------------------------------------------ steps
    async def send_code(self, phone: str) -> None:
        url = self._url("user_base", self.conf["send_code_path"])
        extra = self.conf.get("send_code_params") if isinstance(self.conf.get("send_code_params"), dict) else {}
        params = {**{str(k): str(v) for k, v in extra.items()}, "phone": phone}
        status, body, _ = await self._request("GET", url, params=params, what="发送验证码")
        try:
            _envelope(status, body, "发送验证码")
            return
        except OfficialError:
            # 只有“没收到手机号”这一种情况改用 POST JSON 再试一次（接口可能只读请求体）
            if not (isinstance(body, dict) and _body_mentions(body, "phone is null")):
                raise
        status, body, _ = await self._request("POST", url, json_body=params, what="发送验证码")
        _envelope(status, body, "发送验证码")

    async def login(self, phone: str, code: str) -> str:
        url = self._url("user_base", self.conf["login_path"])
        status, body, _ = await self._request("POST", url, json_body={"phone": phone, "code": code}, what="验证码登录")
        try:
            data = _envelope(status, body, "验证码登录")
        except OfficialError as exc:
            raise OfficialError(str(exc), retry_code=True) from None
        token = data if isinstance(data, str) and data.strip() else _find_key(
            data, ("access_token", "token", "auth_token", "accessToken", "authToken", "auth", "id_token")
        )
        if not isinstance(token, str) or not token.strip():
            log.warning("official login: no token field, shape=%s", shape(data))
            raise OfficialError("验证码正确，但官方没有返回登录凭证（接口格式可能变了），请把这条提示告诉管理员")
        return token.strip()

    async def game_login(self, token: str) -> tuple[str, str, str]:
        """返回 (游戏 auth, 玩家 ID, 昵称)。"""
        url = self._url("game_base", self.conf["game_login_path"])
        extra = self.conf.get("game_login_extra") if isinstance(self.conf.get("game_login_extra"), dict) else {}
        last: OfficialError | None = None
        for tok in (token, "Bearer " + token):
            status, body, _, hdrs = await self._request_full(
                "POST", url, json_body={**extra, "token": tok}, what="登录游戏服务器"
            )
            try:
                data = _envelope(status, body, "登录游戏服务器")
            except OfficialError as exc:
                last = exc
                if _body_mentions(body, "unauthorized"):
                    continue
                raise
            auth = data if isinstance(data, str) else _find_key(data, ("auth", "token", "access_token", "authorization"))
            profile = _find_key(data, ("profile", "user", "user_info", "userInfo"), want=dict) or {}
            uid = _find_key(profile, ("user_id", "userUid", "uid", "id"), want=(str, int)) or _find_key(
                data, ("user_id", "userUid", "uid", "id"), want=(str, int)
            )
            nick = _find_key(profile, ("nickname", "nick_name", "nickName", "name")) or _find_key(
                data, ("nickname", "nick_name", "nickName", "name")
            )
            if not isinstance(auth, str) or not auth.strip():
                # 凭证也可能放在响应头里
                auth = next((hdrs[h] for h in ("authorization", "auth", "x-auth", "x-auth-token", "token", "access-token")
                             if hdrs.get(h, "").strip()), "")
            if not isinstance(auth, str) or not auth.strip():
                log.warning("official game login: no auth field, body=%s headers=%s",
                            shape(body), ",".join(sorted(hdrs))[:400])
                raise OfficialError("官方账号登录成功，但游戏服务器没有返回登录凭证（接口格式可能变了）")
            # uid / 昵称来自服务器：去掉控制字符和代理项（单独的代理项会让后续的摘要 / 入库编码失败）
            return auth.strip(), _clean_text(uid or "", 128), clean_nickname(nick or "")
        raise last or OfficialError("登录游戏服务器失败")

    async def fetch_save(self, auth: str) -> tuple[Any, str]:
        """返回 (存档数据, 来源说明)。Authorization 先用原值，401 时再试 Bearer 前缀。"""
        paths = self.conf.get("save_paths") or DEFAULTS["save_paths"]
        prefixes = self.conf.get("auth_prefixes") or DEFAULTS["auth_prefixes"]
        if isinstance(prefixes, str):
            prefixes = [prefixes]  # 配置成单个字符串时按一个前缀处理，不能逐字符迭代
        elif not isinstance(prefixes, (list, tuple)):
            prefixes = DEFAULTS["auth_prefixes"]
        params = self.conf.get("save_params") if isinstance(self.conf.get("save_params"), dict) else {}
        last: OfficialError | None = None
        for path in paths if isinstance(paths, list) else [paths]:
            url = self._url("game_base", str(path))
            for prefix in prefixes:
                status, body, raw = await self._request(
                    "GET", url, params=params or None, headers=self._headers({"Authorization": str(prefix) + auth}),
                    what="读取云存档",
                )
                unauthorized = status == 401 or (isinstance(body, dict) and str(body.get("code")) == "401")
                if unauthorized:
                    last = OfficialError("读取云存档失败：游戏服务器不接受登录凭证")
                    continue
                if body is None:
                    if status >= 400:
                        last = OfficialError(f"读取云存档失败：HTTP {status}")
                        break
                    return raw, "binary"
                try:
                    return _envelope(status, body, "读取云存档"), "json"
                except OfficialError as exc:
                    last = exc
                    break
        raise last or OfficialError("读取云存档失败")

    async def login_and_fetch(self, phone: str, code: str) -> OfficialResult:
        token = await self.login(phone, code)
        auth, uid, nick = await self.game_login(token)
        del token
        res = OfficialResult(user_id=uid, nickname=nick)
        try:
            save, fmt = await self.fetch_save(auth)
        except OfficialError as exc:
            res.save_note = str(exc)
            return res
        finally:
            del auth
        too_big = False
        try:
            # 存档解析是纯 CPU 计算（最大 16 MB + 解压 / Odin 展开），放到线程里，避免卡住事件循环
            found = await asyncio.to_thread(extract_save, save)
        except _TooBig as exc:
            log.warning("official save rejected: %s", exc)
            found = SaveExtract()
            too_big = True
        except Exception as exc:  # noqa: BLE001 - 解析失败不影响绑定
            log.warning("official save parse crashed: %s", type(exc).__name__)
            found = SaveExtract()
        res.highest = found.highest
        res.save_ok = bool(found.highest)
        res.save_format = fmt + ("+" + "+".join(sorted(found.formats)) if found.formats else "")
        if not res.nickname and found.nickname:
            res.nickname = clean_nickname(found.nickname)
        if too_big:
            res.save_note = "云存档结构异常（过大），无法读取"
        elif not res.save_ok:
            res.save_note = "云存档里没有找到成绩记录（可能是新账号、没有上传过云存档，或者存档格式无法识别）"
            log.warning("official save without scores: format=%s shape=%s", res.save_format, shape(save))
        return res


# ====================================================================== 云存档解析
class _TooBig(ValueError):
    """存档超出解析资源预算（解压输出 / Odin 节点 / 读取步数 / 解码数据量）：整份存档放弃解析。
    它是 ValueError 的子类，所以每个宽泛的 except 前面都要先 `except _TooBig: raise`。"""


class _Budget:
    """一次 extract_save 共用的资源预算：嵌套的 base64 / gzip / zlib / Odin 都从同一份里扣。"""

    __slots__ = ("nodes", "inflate", "steps", "parse")

    def __init__(self) -> None:
        self.nodes = NODE_BUDGET
        self.inflate = INFLATE_BUDGET
        self.steps = STEP_BUDGET
        self.parse = PARSE_BUDGET

    def node(self, n: int = 1) -> None:
        self.nodes -= n
        if self.nodes < 0:
            raise _TooBig("save expands to too many nodes")

    def step(self, n: int = 1) -> None:
        self.steps -= n
        if self.steps < 0:
            raise _TooBig("save needs too many read steps")

    def inflated(self, n: int) -> None:
        self.inflate -= n
        if self.inflate < 0:
            raise _TooBig("save inflates beyond the cumulative limit")

    def parsed(self, n: int) -> None:
        self.parse -= n
        if self.parse < 0:
            raise _TooBig("save needs too much decoding")


@dataclass(slots=True)
class SaveExtract:
    highest: list[dict[str, Any]] = field(default_factory=list)
    nickname: str = ""
    formats: set[str] = field(default_factory=set)
    budget: _Budget = field(default_factory=_Budget)


_B64_RE = re.compile(r"[A-Za-z0-9+/=_\-\s]+", re.ASCII)


def _inflate(data: bytes, gz: bool, budget: _Budget) -> bytes | None:
    """有上限的 gzip / zlib 解压：单个数据块解压后不超过 MAX_BODY，整份存档的解压输出累计不超过
    INFLATE_BUDGET，超出抛 _TooBig；数据损坏 / 截断返回 None。
    gzip 与 gzip.decompress 一样支持多段拼接（段间可有 \\0 填充）；zlib 与 zlib.decompress 一样忽略流后的多余字节。"""
    wbits = 16 + zlib.MAX_WBITS if gz else zlib.MAX_WBITS
    parts: list[bytes] = []
    total = 0
    rest = data
    while True:
        d = zlib.decompressobj(wbits)
        try:
            piece = d.decompress(rest, MAX_BODY + 1 - total)  # max_length ≥ 1：0 表示不限
        except zlib.error:
            return None
        total += len(piece)
        budget.inflated(len(piece))
        if total > MAX_BODY or d.unconsumed_tail:
            raise _TooBig("compressed blob inflates beyond MAX_BODY")
        if not d.eof:
            return None  # 被截断
        parts.append(piece)
        if not gz:
            break
        rest = d.unused_data.lstrip(b"\x00")
        if not rest:
            break
        if rest[:2] != b"\x1f\x8b":
            return None  # 后面跟着的不是下一段 gzip：与 gzip.decompress 一样视为损坏
        budget.step()
    return b"".join(parts)


def _decode_blob(value: str | bytes, out: SaveExtract, depth: int) -> Any:
    """字符串 / 字节：依次尝试 JSON、base64、gzip / zlib、Odin 二进制。失败返回 None；
    超出资源预算（out.budget）时抛 _TooBig。"""
    out.budget.parsed(len(value))
    data: bytes
    if isinstance(value, str):
        s = value.strip()
        if s[:1] in ("{", "[") and len(s) >= 2:
            try:
                out.formats.add("json-string")
                return json.loads(s)
            except (ValueError, RecursionError):
                pass
        if len(s) < 16 or not _B64_RE.fullmatch(s):
            return None
        compact = re.sub(r"\s+", "", s)
        try:
            data = base64.b64decode(compact + "=" * (-len(compact) % 4), altchars=b"-_" if ("-" in compact or "_" in compact) else None, validate=False)
        except (binascii.Error, ValueError):
            return None
        out.formats.add("base64")
    else:
        data = bytes(value)
    if len(data) < 8 or depth > 6:
        return None
    if data[:2] == b"\x1f\x8b":
        inflated = _inflate(data, True, out.budget)
        if inflated is None:
            return None
        data = inflated
        out.formats.add("gzip")
        out.budget.parsed(len(data))
    elif data[:1] == b"\x78" and data[1:2] in (b"\x01", b"\x5e", b"\x9c", b"\xda"):
        inflated = _inflate(data, False, out.budget)
        if inflated is None:
            return None
        data = inflated
        out.formats.add("zlib")
        out.budget.parsed(len(data))
    head = data.lstrip()[:1]
    if head in (b"{", b"["):
        try:
            out.formats.add("json")
            return json.loads(data.decode("utf-8-sig"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            return None
    try:
        tree = odin_load(data, _budget=out.budget)
        out.formats.add("odin")
        return tree
    except _TooBig:
        raise
    except (ValueError, struct.error, IndexError, RecursionError):
        return None


def _jnorm(d: dict[str, Any]) -> Any:
    """Odin JSON 格式的一层包装：$rcontent / $k-$v 键值对 / $value / m_Value / m_Result / m_Fields。"""
    content = d.get("$rcontent")
    if isinstance(content, list):
        if content and all(isinstance(e, dict) and "$k" in e for e in content):
            return {str(e.get("$k")): e.get("$v") for e in content}
        return content
    plain = [k for k in d if not str(k).startswith("$")]
    if "$value" in d and not plain:
        return d["$value"]
    if len(plain) == 1 and plain[0] in _WRAP_FIELDS:
        return d[plain[0]]
    if "m_Fields" in d:
        inner = d["m_Fields"]
        while isinstance(inner, dict):
            nxt = _jnorm(inner)
            if nxt is inner:
                break
            inner = nxt
        if isinstance(inner, dict):
            inner = dict(inner)
            if "m_Uid" in d:
                inner.setdefault("_dataObjectUid", d["m_Uid"])
            return inner
    return d


def _plain(v: Any, depth: int = 0, budget: _Budget | None = None) -> Any:
    """递归拆掉所有包装，得到普通的 dict / list / 标量（对已经是普通结构的数据没有影响）。
    budget：每复制一个值扣一步（嵌套的 highest 会让同一子树被逐层复制）。"""
    if budget is not None:
        budget.step()
    if depth > 40:
        return None
    while isinstance(v, dict):
        nxt = _jnorm(v)
        if nxt is v:
            break
        v = nxt
    if isinstance(v, dict):
        return {k: _plain(x, depth + 1, budget) for k, x in v.items() if not (str(k).startswith("$") and k != "$items")}
    if isinstance(v, list):
        return [_plain(x, depth + 1, budget) for x in v]
    return v


def _looks_like_score_list(v: list[Any]) -> bool:
    sample = [x for x in v[:20] if isinstance(x, dict)]
    return bool(sample) and all("uid" in x and ("score" in x or "accuracy" in x) for x in sample)


def _unwrap(v: Any) -> Any:
    """只拆掉 v 自身外面的包装（不递归进子元素）；给“像不像成绩列表”的快速预判用。"""
    while isinstance(v, dict):
        nxt = _jnorm(v)
        if nxt is v:
            break
        v = nxt
    return v


def extract_save(save: Any) -> SaveExtract:
    """在任意结构的存档里找 highest（每张谱的最好成绩）和昵称。
    超出资源预算（解压 / Odin 节点 / 读取步数 / 解码数据量）时抛 _TooBig。"""
    out = SaveExtract()
    stack: list[tuple[Any, int]] = [(save, 0)]
    blobs = 0
    seen_lists: set[int] = set()
    while stack:
        v, depth = stack.pop()
        if depth > 24:
            continue
        while isinstance(v, dict):
            nxt = _jnorm(v)
            if nxt is v:
                break
            v = nxt
        if isinstance(v, dict):
            for k, x in v.items():
                key = str(k).lower()
                if key == "highest":
                    x = _plain(x, budget=out.budget)
                if key == "highest" and isinstance(x, list) and id(x) not in seen_lists:
                    seen_lists.add(id(x))
                    out.highest.extend(e for e in x if isinstance(e, dict))
                    del out.highest[MAX_SCORES:]
                    continue
                if key in ("nickname", "nick_name", "username") and isinstance(x, str) and x.strip() and not out.nickname:
                    out.nickname = x.strip()
                stack.append((x, depth + 1))
        elif isinstance(v, list):
            # 先只看前 20 个元素（只拆外层包装）判断像不像成绩列表，像才对整个列表做递归的 _plain：
            # 否则每一层嵌套列表都会被完整复制一遍，深层嵌套时开销成倍增长
            if (
                id(v) not in seen_lists
                and not out.highest
                and _looks_like_score_list([_unwrap(x) for x in v[:20]])
            ):
                pv = _plain(v, budget=out.budget)
                if _looks_like_score_list(pv):
                    seen_lists.add(id(v))
                    out.highest.extend(e for e in pv if isinstance(e, dict))
                    del out.highest[MAX_SCORES:]
                    continue
            stack.extend((x, depth + 1) for x in v[:20000])
        elif isinstance(v, (str, bytes, bytearray)) and len(v) >= 32 and blobs < 256:
            blobs += 1
            decoded = _decode_blob(v, out, depth)
            if decoded is not None:
                stack.append((decoded, depth + 1))
    return out


def _acc_of(e: dict[str, Any]) -> float | None:
    s = e.get("accuracyStr")
    if isinstance(s, str) and s.strip().endswith("%"):
        try:
            v = float(s.strip().rstrip("%"))
            if math.isfinite(v) and 0 <= v <= 100:
                return v
        except ValueError:
            pass
    a = e.get("accuracy", e.get("acc"))
    if isinstance(a, bool):
        return None
    try:
        v = float(a)
    except (TypeError, ValueError, OverflowError):  # OverflowError：JSON 里超过 308 位的整数
        return None
    if not math.isfinite(v) or v < 0:
        return None
    if v <= 1.0000001:
        v *= 100.0
    return min(v, 100.0)


def to_plays(entries: list[dict[str, Any]], chart_exists: Callable[[str, int], bool] | None = None) -> tuple[list[dict[str, Any]], int]:
    """highest → 与 musedash.moe 相同结构的 plays（difficulty 为 0–4）。返回 (plays, 难度编号起点)。

    存档里的 uid 形如 "<曲目 uid>_<难度>"。难度从 0 还是从 1 开始无法事先确定：
    出现 0 就按 0 起；否则同时用两种起点去曲库里对照，命中多的为准（相同时按 1 起）。
    """
    rows: list[tuple[str, int, float, int]] = []
    for n, e in enumerate(entries):
        if n >= MAX_SCORES:
            break
        if not isinstance(e, dict):
            continue
        uid_raw = e.get("uid")
        if not isinstance(uid_raw, str) or len(uid_raw) > 64:
            continue
        m = HIGHEST_UID_RE.fullmatch(uid_raw.strip())
        if not m:
            continue
        acc = _acc_of(e)
        if acc is None:
            continue
        try:
            score = int(float(e.get("score") or 0))
        except (TypeError, ValueError, OverflowError):
            score = 0
        rows.append((m.group(1), int(m.group(2)), acc, min(max(0, score), 10**8)))
    if not rows:
        return [], 1
    if any(d == 0 for _, d, _, _ in rows):
        base = 0
    elif chart_exists is not None:
        hits1 = sum(1 for u, d, _, _ in rows if 0 <= d - 1 <= 4 and chart_exists(u, d - 1))
        hits0 = sum(1 for u, d, _, _ in rows if 0 <= d <= 4 and chart_exists(u, d))
        base = 0 if hits0 > hits1 else 1
    else:
        base = 1
    best: dict[tuple[str, int], dict[str, Any]] = {}
    for u, d, acc, score in rows:
        idx = d - base
        if not 0 <= idx <= 4:
            continue
        p = {"uid": u, "difficulty": idx, "acc": round(acc, 4), "score": score, "platform": "cloud"}
        old = best.get((u, idx))
        if old is None or (acc, score) > (old["acc"], old["score"]):
            best[(u, idx)] = p
    return list(best.values()), base


# ====================================================================== OdinSerializer 二进制
# 条目类型（BinaryEntryType）：奇数为带名字的版本，偶数为不带名字的版本
_NAMED = {0x01, 0x03, 0x09, 0x0B, 0x0D, 0x0F, 0x11, 0x13, 0x15, 0x17, 0x19, 0x1B, 0x1D, 0x1F, 0x21, 0x23, 0x25,
          0x27, 0x29, 0x2B, 0x2D, 0x32}
_UNNAMED = {x + 1 for x in _NAMED}
_PRIM = {0x0F: ("<b", 1), 0x11: ("<B", 1), 0x13: ("<h", 2), 0x15: ("<H", 2), 0x17: ("<i", 4), 0x19: ("<I", 4),
         0x1B: ("<q", 8), 0x1D: ("<Q", 8), 0x1F: ("<f", 4), 0x21: ("<d", 8)}
_END_NODE, _START_ARRAY, _END_ARRAY, _PRIM_ARRAY, _END_STREAM = 0x05, 0x06, 0x07, 0x08, 0x31


class _Ref:
    __slots__ = ("rid",)

    def __init__(self, rid: int) -> None:
        self.rid = rid


class _Node:
    __slots__ = ("t", "f", "a", "p", "i")

    def __init__(self, t: str) -> None:
        self.t = t
        self.f: dict[str, Any] = {}
        self.a: list[Any] | None = None
        self.p: Any = None
        self.i: list[Any] = []


class _OdinReader:
    def __init__(self, buf: bytes, budget: _Budget | None = None) -> None:
        self.b = buf
        self.i = 0
        self.types: dict[int, str] = {}
        self.refs: dict[int, _Node] = {}
        self.steps = 0
        self.budget = budget if budget is not None else _Budget()

    def _take(self, n: int) -> bytes:
        if n < 0 or self.i + n > len(self.b):
            raise ValueError("eof")
        out = self.b[self.i: self.i + n]
        self.i += n
        return out

    def _u8(self) -> int:
        if self.i >= len(self.b):
            raise ValueError("eof")
        v = self.b[self.i]
        self.i += 1
        return v

    def _num(self, fmt: str, n: int) -> Any:
        return struct.unpack(fmt, self._take(n))[0]

    def _str(self) -> str:
        flag = self._u8()
        n = self._num("<i", 4)
        if n < 0 or n > 4_000_000:
            raise ValueError("bad string length")
        if flag == 0:
            return self._take(n).decode("latin-1")
        if flag == 1:
            return self._take(2 * n).decode("utf-16-le", "replace")
        raise ValueError("bad string flag")

    def _type(self) -> str:
        t = self._u8()
        if t == 0x2F:
            tid = self._num("<i", 4)
            name = self._str()
            self.types[tid] = name
            return name
        if t == 0x30:
            return self.types.get(self._num("<i", 4), "")
        if t == 0x2E:
            return ""
        raise ValueError("bad type entry")

    def _tick(self) -> None:
        self.steps += 1
        if self.steps > 5_000_000:
            raise ValueError("too many entries")
        self.budget.step()  # 整份存档（含嵌套二进制被反复解析）的总步数

    def entry(self, depth: int) -> tuple[bool, str | None, Any]:
        """读一个条目：返回 (是否为结束标记, 名字, 值)。"""
        if depth > 64:  # 数组 / 节点嵌套过深：真实存档远到不了这么深，防止递归耗尽栈
            raise ValueError("too deep")
        self._tick()
        et = self._u8()
        if et in (_END_NODE, _END_ARRAY, _END_STREAM):
            return True, None, et
        if et == _START_ARRAY:
            self._num("<q", 8)
            return False, None, self.array(depth + 1)
        if et == _PRIM_ARRAY:
            return False, None, self.prim_array()
        if et in _NAMED:
            base, name = et, self._str()
        elif et in _UNNAMED:
            base, name = et - 1, None
        else:
            raise ValueError(f"bad entry type {et}")
        if base in (0x01, 0x03):
            if depth > 400:
                raise ValueError("too deep")
            tname = self._type()
            rid = self._num("<i", 4) if base == 0x01 else None
            self.budget.node()
            node = _Node(tname)
            if rid is not None:
                self.refs[rid] = node
            self.node_body(node, depth + 1)
            return False, name, node
        if base == 0x09:
            return False, name, _Ref(self._num("<i", 4))
        if base == 0x0B:
            self._num("<i", 4)
            return False, name, None
        if base == 0x0D:
            self._take(16)
            return False, name, None
        if base == 0x32:
            self._str()
            return False, name, None
        if base in _PRIM:
            fmt, n = _PRIM[base]
            return False, name, self._num(fmt, n)
        if base == 0x23:  # decimal：只保留近似值
            lo, mid, hi, flags = struct.unpack("<iiii", self._take(16))
            scale = (flags >> 16) & 0xFF
            val = ((hi & 0xFFFFFFFF) << 64 | (mid & 0xFFFFFFFF) << 32 | (lo & 0xFFFFFFFF)) / (10 ** scale)
            return False, name, -val if flags < 0 else val
        if base == 0x25:
            return False, name, chr(self._num("<H", 2))
        if base == 0x27:
            return False, name, self._str()
        if base == 0x29:
            return False, name, self._take(16).hex()
        if base == 0x2B:
            return False, name, self._u8() != 0
        if base == 0x2D:
            return False, name, None
        raise ValueError(f"unsupported entry {et}")

    def prim_array(self) -> Any:
        count = self._num("<i", 4)
        size = self._num("<i", 4)
        if count < 0 or size <= 0 or count * size > MAX_BODY:
            raise ValueError("bad primitive array")
        raw = self._take(count * size)
        if size == 1:
            return raw
        fmt = {2: "h", 4: "i", 8: "q"}.get(size)
        if fmt:
            self.budget.node(count)  # 展开成 Python 整数列表：按元素个数扣节点
        return list(struct.unpack("<" + fmt * count, raw)) if fmt else raw

    def node_body(self, node: _Node, depth: int) -> None:
        while self.i < len(self.b):
            if self.b[self.i] == _END_NODE:
                self.i += 1
                return
            if self.b[self.i] == _END_STREAM:
                return
            end, name, val = self.entry(depth)
            if end:
                if val == _END_STREAM:
                    return
                continue  # 多余的 EndOfArray：容错跳过
            if isinstance(val, list) and name is None and node.a is None:
                node.a = val
            elif isinstance(val, (bytes, bytearray)) and name is None and node.p is None:
                node.p = val
            elif name is None:
                node.i.append(val)
            else:
                node.f[name] = val

    def array(self, depth: int) -> list[Any]:
        out: list[Any] = []
        while self.i < len(self.b):
            end, _name, val = self.entry(depth)
            if end:
                if val in (_END_ARRAY, _END_NODE, _END_STREAM):
                    break
                continue
            out.append(val)
        return out

    def load(self) -> list[Any]:
        items: list[Any] = []
        while self.i < len(self.b):
            end, name, val = self.entry(0)
            if end:
                if val == _END_STREAM:
                    break
                continue
            items.append({name: val} if name else val)
        return items


_WRAP_FIELDS = ("m_Value", "m_Result", "value", "m_value")


def _norm(v: Any, refs: dict[int, _Node], depth: int, active: set[int], budget: _Budget) -> Any:
    # 每展开一个值扣一个节点：引用不做缓存，同一子树被反复引用（“十亿笑声”）时会很快耗尽预算
    budget.node()
    if depth > 200:
        return None
    if isinstance(v, _Ref):
        target = refs.get(v.rid)
        if target is None or v.rid in active:
            return None
        active.add(v.rid)
        try:
            return _norm(target, refs, depth + 1, active, budget)
        finally:
            active.discard(v.rid)
    if isinstance(v, (bytes, bytearray)):
        if len(v) >= 8 and v[:1] and v[0] in (_NAMED | _UNNAMED):
            try:
                return odin_load(bytes(v), _depth=depth + 1, _budget=budget)
            except _TooBig:
                raise
            except (ValueError, struct.error, IndexError, RecursionError):
                pass
        return bytes(v)
    if isinstance(v, list):
        return [_norm(x, refs, depth + 1, active, budget) for x in v]
    if isinstance(v, dict):
        return {k: _norm(x, refs, depth + 1, active, budget) for k, x in v.items()}
    if not isinstance(v, _Node):
        return v
    f = v.f
    if v.a is not None:
        arr = v.a
        if arr and all(isinstance(e, _Node) and "$k" in e.f for e in arr):
            out: dict[str, Any] = {}
            for e in arr:
                key = _norm(e.f.get("$k"), refs, depth + 1, active, budget)
                out[str(key)] = _norm(e.f.get("$v"), refs, depth + 1, active, budget)
            return out
        if not f or set(f) <= {"comparer"}:
            return [_norm(x, refs, depth + 1, active, budget) for x in arr]
    if v.p is not None and not f:
        return _norm(v.p, refs, depth + 1, active, budget)
    if len(f) == 1:
        (only_key, only_val), = f.items()
        if only_key in _WRAP_FIELDS:
            return _norm(only_val, refs, depth + 1, active, budget)
    if "m_Fields" in f:
        inner = _norm(f["m_Fields"], refs, depth + 1, active, budget)
        if isinstance(inner, dict):
            inner = dict(inner)
            uid = _norm(f.get("m_Uid"), refs, depth + 1, active, budget)
            if uid is not None:
                inner.setdefault("_dataObjectUid", uid)
            return inner
    out2 = {k: _norm(x, refs, depth + 1, active, budget) for k, x in f.items()}
    if v.a is not None:
        out2["$items"] = [_norm(x, refs, depth + 1, active, budget) for x in v.a]
    elif v.i:
        out2["$items"] = [_norm(x, refs, depth + 1, active, budget) for x in v.i]
    return out2


def odin_load(data: bytes, *, _depth: int = 0, _budget: _Budget | None = None) -> Any:
    """把 OdinSerializer 二进制解成普通的 dict / list（拆掉 Constance / Value / Data 这些包装）。

    _budget：一份存档共用的资源预算，嵌套的 Odin 二进制也从同一份里扣；超出时抛 _TooBig。"""
    if _depth > 8:
        raise ValueError("nested too deep")
    if not data or data[0] not in (_NAMED | _UNNAMED | {_START_ARRAY, _PRIM_ARRAY}):
        raise ValueError("not odin")
    budget = _budget if _budget is not None else _Budget()
    r = _OdinReader(data, budget)
    items = r.load()
    if not items:
        raise ValueError("empty")
    tree = [_norm(x, r.refs, _depth, set(), budget) for x in items]
    return tree[0] if len(tree) == 1 else tree
