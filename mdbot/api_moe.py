"""musedash.moe 数据源（只读、公开数据）。

- API：https://api.musedash.moe （玩家搜索 / 玩家成绩 / RL 历史 / 曲目 / 难度定数）
- 曲绘：musedash.moe 前端打包后的 /assets/*.webp，映射表从前端 index-*.js 中解析

安全约束：
- 所有 URL 都由固定的 base + 白名单校验过的路径拼出来，不跟随重定向（防 SSRF）；
- 每类请求都有大小上限，曲绘落盘前用 PIL 校验确实是图片；
- 曲绘文件名只允许 [A-Za-z0-9_-.]，且不能以 . 开头（防路径穿越）。
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import math
import os
import re
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

import aiohttp

from .config import CACHE_DIR, Settings
from .songs import ABSOLUTE_LIMIT, RELATIVE_LIMIT, finite_number

log = logging.getLogger("mdbot.moe")

UA = "musedash-bot/1.0 (QQ score bot; read-only)"
# 用 \Z 而不是 $：$ 会放过末尾的 "\n"
PLAYER_ID_RE = re.compile(r"^[0-9a-f]{32}\Z")
COVER_NAME_RE = re.compile(r"^[A-Za-z0-9_\-][A-Za-z0-9_\-.]{0,79}\Z")
ASSET_PATH_RE = re.compile(r"^/assets/[A-Za-z0-9_\-][A-Za-z0-9_\-.]{0,120}\.(?:webp|png|jpg|jpeg)\Z")
# Windows 保留设备名（不分大小写；带扩展名同样是设备，如 NUL.webp）
_WIN_RESERVED = frozenset({"CON", "PRN", "AUX", "NUL"} | {f"{p}{i}" for p in ("COM", "LPT") for i in range(10)})
_INDEX_JS_RE = re.compile(r"/assets/index-[A-Za-z0-9_\-]{4,40}\.js")
_COVER_MAP_RE = re.compile(r"\"\./covers/([^\"]+?)\.(?:webp|png|jpg)\"\s*:\s*[`\"'](/assets/[^`\"'\s]+)[`\"']")

ALBUMS_TTL = 12 * 3600
DIFFDIFF_TTL = 12 * 3600
COVER_MAP_TTL = 24 * 3600


class MoeError(Exception):
    """可以直接展示给用户的数据源错误。"""


class MoeTooLarge(MoeError):
    """响应超过 max_bytes（例如过短的昵称在搜索接口匹配到海量玩家）。"""


class _Retry(Exception):
    pass


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def valid_cover_name(name: Any) -> bool:
    """曲绘名白名单：字符集 / 长度 / 不是 Windows 保留设备名。"""
    if not isinstance(name, str) or not COVER_NAME_RE.match(name):
        return False
    return name.split(".", 1)[0].upper() not in _WIN_RESERVED


# ---------------------------------------------------------------------- JSON
_JSON_INT_MAX_CHARS = 64
JSON_THREAD_THRESHOLD = 256 * 1024  # 超过这个大小的响应在线程里解析
HISTORY_MAX_POINTS = 2000  # 趋势图最多取多少个历史点
HISTORY_SCAN_CAP = 10_000  # diffHistory 响应最多扫描多少条


def _reject_constant(name: str) -> Any:
    raise ValueError(f"JSON 中出现非法常量 {name}")


def _finite_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):  # 1e999 之类会溢出成 inf
        raise ValueError("JSON 数值溢出")
    return value


def _bounded_int(text: str) -> int:
    if len(text) > _JSON_INT_MAX_CHARS:
        raise ValueError("JSON 整数过长")
    return int(text)


def parse_json(raw: bytes | str) -> Any:
    """网络响应 / 磁盘缓存的唯一 JSON 解析入口。

    拒绝 NaN / Infinity / -Infinity、会溢出成 inf 的浮点数和超长整数；
    嵌套过深（RecursionError）同样算解析失败。任何失败都统一抛 ValueError。
    """
    try:
        return json.loads(raw, parse_constant=_reject_constant, parse_float=_finite_float, parse_int=_bounded_int)
    except (ValueError, RecursionError) as exc:
        raise ValueError(f"JSON 解析失败：{type(exc).__name__}") from exc


def _load_valid(raw: bytes | str, validate: Callable[[Any], None] | None) -> Any:
    """解析并（可选）校验；校验器抛出的任何异常都转成 ValueError。"""
    data = parse_json(raw)
    if validate is not None:
        try:
            validate(data)
        except Exception as exc:  # noqa: BLE001 - 畸形数据让校验器出任何错都算校验失败
            raise ValueError(f"数据校验失败：{exc}" if isinstance(exc, ValueError) else f"数据校验失败：{type(exc).__name__}") from exc
    return data


def validate_albums(data: Any) -> None:
    """albums：{专辑键: {"title", "music": {uid: {"uid", "name", "difficulty": [等级标签×5], ...}}}}。"""
    if not isinstance(data, dict) or not data:
        raise ValueError("albums 顶层应为非空对象")
    songs = 0
    for album in data.values():
        if not isinstance(album, dict):
            raise ValueError("albums 专辑条目应为对象")
        music = album.get("music")
        if music is None:
            continue
        if not isinstance(music, dict):
            raise ValueError("albums.music 应为对象")
        for item in music.values():
            if not isinstance(item, dict):
                raise ValueError("albums 曲目条目应为对象")
            levels = item.get("difficulty")
            if levels is not None:
                if not isinstance(levels, list) or len(levels) > 16:
                    raise ValueError("albums 难度列表格式异常")
                for level in levels:
                    if level is None or isinstance(level, str):
                        continue
                    if not finite_number(level):
                        raise ValueError("albums 等级不是有限数或字符串")
            designers = item.get("levelDesigner")
            if designers is not None and not isinstance(designers, (list, str)):
                raise ValueError("albums 谱师字段格式异常")
            songs += 1
    if songs == 0:
        raise ValueError("albums 中没有任何曲目")


def validate_diffdiff(data: Any) -> None:
    """diffdiff：[[uid, 难度下标 0-4, 等级标签, 绝对难度, 相对难度(定数)], ...]，数值必须有限且在合理范围。"""
    if not isinstance(data, list) or not data:
        raise ValueError("diffdiff 顶层应为非空数组")
    for row in data:
        if not isinstance(row, list) or len(row) < 5:
            raise ValueError("diffdiff 行格式异常")
        uid, index, level, absolute, relative = row[:5]
        if isinstance(uid, bool) or not isinstance(uid, (str, int)):
            raise ValueError("diffdiff 曲目 ID 异常")
        if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index <= 4:
            raise ValueError("diffdiff 难度下标越界")
        if not isinstance(level, str) and not finite_number(level):
            raise ValueError("diffdiff 等级标签异常")
        if absolute is None and relative is None:
            continue  # 允许「尚未评定」的空值，SongDB.build 会跳过
        if not (finite_number(absolute) and finite_number(relative)):
            raise ValueError("diffdiff 难度数值不是有限数")
        if abs(absolute) > ABSOLUTE_LIMIT or abs(relative) > RELATIVE_LIMIT:
            raise ValueError("diffdiff 难度数值超出合理范围")


# ---------------------------------------------------------------------- covers
COVER_MAX_SIDE = 2048  # 边长硬上限：更大的直接拒收（musedash.moe 现有曲绘最大 2048²）
COVER_CACHE_SIDE = 512  # 超过此边长的曲绘先缩到 512 以内再落盘
MAX_IMAGE_PIXELS = 4096 * 4096
_COVER_FORMATS = {"webp": "WEBP", "png": "PNG", "jpg": "JPEG"}


def _cap_pixels(image_module: Any) -> None:
    cap = image_module.MAX_IMAGE_PIXELS
    if cap is None or cap > MAX_IMAGE_PIXELS:
        image_module.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS


def _validate_image(raw: bytes) -> bool:
    try:
        from PIL import Image

        _cap_pixels(Image)
        with Image.open(io.BytesIO(raw)) as img:
            if img.format not in {"WEBP", "PNG", "JPEG"}:
                return False
            w, h = img.size
            if w < 8 or h < 8 or w > COVER_MAX_SIDE or h > COVER_MAX_SIDE:
                return False
            img.verify()
        return True
    except Exception:  # noqa: BLE001 - 任何解码失败都视为无效图片
        return False


def _prepare_cover(raw: bytes, ext: str) -> bytes | None:
    """校验曲绘；边长超过 COVER_CACHE_SIDE 的缩小后按扩展名对应格式重新编码。

    返回要落盘 / 返回给渲染的字节；无效图片返回 None。文件名仍是 ``{name}.{ext}``，
    且重新编码后内容格式与扩展名一致。
    """
    fmt = _COVER_FORMATS.get(ext)
    if fmt is None or not _validate_image(raw):
        return None
    try:
        from PIL import Image

        with Image.open(io.BytesIO(raw)) as img:
            if max(img.size) <= COVER_CACHE_SIDE:
                return raw
            img.thumbnail((COVER_CACHE_SIDE, COVER_CACHE_SIDE), Image.Resampling.LANCZOS)
            if fmt == "JPEG":
                out = img.convert("RGB")
            else:
                out = img if img.mode in ("RGB", "RGBA") else img.convert("RGBA")
            buf = io.BytesIO()
            if fmt == "WEBP":
                out.save(buf, "WEBP", quality=90, method=4)
            elif fmt == "JPEG":
                out.save(buf, "JPEG", quality=90)
            else:
                out.save(buf, "PNG")
            return buf.getvalue()
    except Exception:  # noqa: BLE001 - 解码 / 缩放 / 编码失败都视为无效图片
        return None


class MoeClient:
    def __init__(self, settings: Settings, store: Any = None, cache_dir: Path | None = None) -> None:
        self.settings = settings
        self.store = store
        self.base = settings.moe_api_base.rstrip("/")
        self.site = settings.moe_site_base.rstrip("/")
        self.cache_dir = Path(cache_dir or CACHE_DIR)
        self.cover_dir = self.cache_dir / "covers"
        self.cover_dir.mkdir(parents=True, exist_ok=True)
        self._session: aiohttp.ClientSession | None = None
        self._mem: dict[str, tuple[float, Any]] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._cover_map: dict[str, str] = {}
        self._cover_map_ts = 0.0
        self._cover_map_refetch_at = 0.0
        self._cover_fail: dict[str, float] = {}
        self._cover_sem = asyncio.Semaphore(6)
        self.stats = {"requests": 0, "errors": 0, "cover_downloads": 0}

    # ------------------------------------------------------------------ http
    def _lock(self, key: str) -> asyncio.Lock:
        lock = self._locks.get(key)
        if lock is None:
            if len(self._locks) > 2000:
                self._locks = {k: v for k, v in self._locks.items() if v.locked()}
            lock = self._locks[key] = asyncio.Lock()
        return lock

    async def _sess(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            timeout = aiohttp.ClientTimeout(total=self.settings.http_timeout, connect=12)
            self._session = aiohttp.ClientSession(
                timeout=timeout,
                headers={"User-Agent": UA, "Accept": "application/json, text/html, */*"},
                connector=aiohttp.TCPConnector(limit=8, ttl_dns_cache=300),
            )
        return self._session

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()

    async def _fetch(self, url: str, *, max_bytes: int, timeout: float | None = None, retries: int = 2) -> bytes:
        last: BaseException | None = None
        for attempt in range(retries + 1):
            self.stats["requests"] += 1
            try:
                sess = await self._sess()
                kwargs: dict[str, Any] = {"allow_redirects": False}
                if timeout:
                    kwargs["timeout"] = aiohttp.ClientTimeout(total=timeout, connect=12)
                async with sess.get(url, **kwargs) as resp:
                    if resp.status in (429, 500, 502, 503, 504, 520, 522, 524):
                        raise _Retry(f"HTTP {resp.status}")
                    if resp.status != 200:
                        raise MoeError(f"数据站返回 HTTP {resp.status}")
                    if resp.content_length is not None and resp.content_length > max_bytes:
                        raise MoeTooLarge("数据站返回的数据过大")
                    buf = bytearray()
                    async for chunk in resp.content.iter_chunked(65536):
                        buf += chunk
                        if len(buf) > max_bytes:
                            raise MoeTooLarge("数据站返回的数据过大")
                    return bytes(buf)
            except MoeError:
                self.stats["errors"] += 1
                raise
            except (_Retry, aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
                last = exc
                self.stats["errors"] += 1
                if attempt < retries:
                    await asyncio.sleep(1.5 * (attempt + 1))
        name = type(last).__name__ if last else "未知错误"
        if isinstance(last, asyncio.TimeoutError):
            raise MoeError("数据站响应超时，请稍后再试")
        raise MoeError(f"数据站暂时无法访问（{name}），请稍后再试")

    async def _json(self, url: str, *, max_bytes: int, timeout: float | None = None) -> Any:
        raw = await self._fetch(url, max_bytes=max_bytes, timeout=timeout)
        try:
            # 大响应（玩家数据可达十几 MB）放到线程里解析，避免一次解析卡住整个事件循环
            if len(raw) > JSON_THREAD_THRESHOLD:
                return await asyncio.to_thread(parse_json, raw)
            return parse_json(raw)
        except ValueError as exc:
            raise MoeError("数据站返回了无法解析的数据") from exc

    # ------------------------------------------------------------------ players
    async def search(self, name: str) -> list[tuple[str, str]]:
        name = (name or "").strip()[:40]
        # 只由点组成的名字（. / ..）会被 URL 规范化成上级路径，请求到别的接口上去
        if not name or not name.strip("."):
            return []
        try:
            data = await self._json(f"{self.base}/search/{quote(name, safe='')}", max_bytes=2_000_000)
        except MoeTooLarge as exc:
            raise MoeError("匹配到的玩家太多了，请输入更完整的昵称，或直接使用 32 位玩家 ID") from exc
        out: list[tuple[str, str]] = []
        if isinstance(data, list):
            for item in data[:60]:
                if isinstance(item, list) and len(item) >= 2 and PLAYER_ID_RE.match(str(item[1])):
                    out.append((str(item[0])[:64], str(item[1])))
        return out

    async def player(self, pid: str, *, force: bool = False) -> tuple[dict[str, Any], float, bool]:
        """返回 (玩家数据, 获取时间, 是否来自本地缓存)。"""
        if not PLAYER_ID_RE.match(pid or ""):
            raise MoeError("玩家 ID 格式不正确（应为 32 位十六进制）")
        ttl = self.settings.player_cache_seconds

        def cached() -> tuple[dict[str, Any], float] | None:
            return self.store.cached_player(pid) if self.store is not None else None

        if not force:
            hit = cached()
            if hit and time.time() - hit[1] < ttl:
                return hit[0], hit[1], True
        async with self._lock("player:" + pid):
            if not force:
                hit = cached()
                if hit and time.time() - hit[1] < ttl:
                    return hit[0], hit[1], True
            try:
                data = await self._json(
                    f"{self.base}/player/{pid}", max_bytes=24_000_000, timeout=max(self.settings.http_timeout, 45.0)
                )
            except MoeError:
                hit = cached()
                if hit:
                    log.warning("player %s fetch failed, using stale cache", pid[:8])
                    return hit[0], hit[1], True
                raise
            if not isinstance(data, dict) or not isinstance(data.get("plays"), list):
                raise MoeError("数据站返回的玩家数据格式异常")
            user = data.get("user")
            if not isinstance(user, dict) or not user.get("user_id"):
                raise MoeError("数据站没有收录这个玩家（需要至少有一张谱进入某平台前 2000 名）")
            now = time.time()
            if self.store is not None:
                self.store.cache_player(pid, data, now)
            return data, now, False

    async def diff_history(self, pid: str, number: int, limit: int = 800) -> list[dict[str, float]]:
        if not PLAYER_ID_RE.match(pid or ""):
            return []
        try:
            number = max(0, min(int(number or 0), 1_000_000))
        except (TypeError, ValueError, OverflowError):
            return []
        if number <= 0:
            return []
        limit = max(1, min(int(limit), HISTORY_MAX_POINTS))
        length = min(limit, number)
        start = number - length
        data = await self._json(
            f"{self.base}/player/diffHistory/{pid}?start={start}&length={length}", max_bytes=6_000_000
        )
        out: list[dict[str, float]] = []
        if isinstance(data, list):
            # 只扫描有限条（取尾部 = 最新的点）：数据站多给了也不会把几十万个点塞进趋势图
            for entry in data[-HISTORY_SCAN_CAP:]:
                if not isinstance(entry, dict):
                    continue
                try:
                    ts = float(entry["time"]) / 1000.0
                    rl = float(entry["diff"])
                    rank = int(entry.get("rank") or 0)
                except (KeyError, TypeError, ValueError, OverflowError):
                    continue
                # 非有限 / 离谱的点直接丢掉（时间限定在 1970–2100，RL 限定在 ±1e6）
                if not (math.isfinite(ts) and math.isfinite(rl)) or not 0 <= ts <= 4_102_444_800 or abs(rl) > 1e6:
                    continue
                if not 0 <= rank <= 1_000_000_000:
                    rank = 0
                out.append({"ts": ts, "rl": rl, "rank": rank})
        out.sort(key=lambda e: e["ts"])
        return out[-length:]

    # ------------------------------------------------------------------ static data
    async def _cached_json(
        self, key: str, url: str, ttl: float, max_bytes: int, validate: Callable[[Any], None] | None = None
    ) -> Any:
        """带内存 + 磁盘缓存的静态数据。``validate`` 在落盘前、以及读取已有缓存文件时都会执行；
        校验失败的新数据不落盘，回退到上一份有效数据，没有则抛 MoeError。"""
        now = time.time()
        mem = self._mem.get(key)
        if mem and now - mem[0] < ttl:
            return mem[1]
        async with self._lock("static:" + key):
            mem = self._mem.get(key)
            if mem and time.time() - mem[0] < ttl:
                return mem[1]
            path = self.cache_dir / f"{key}.json"
            try:
                st = path.stat()
                if now - st.st_mtime < ttl:
                    data = _load_valid(path.read_text(encoding="utf-8"), validate)
                    self._mem[key] = (st.st_mtime, data)
                    return data
            except (OSError, ValueError):
                pass  # 缓存文件不存在 / 损坏 / 校验不过：当作没有，重新拉取
            try:
                raw = await self._fetch(url, max_bytes=max_bytes, timeout=60)
                data = _load_valid(raw, validate)
                try:
                    _atomic_write(path, raw)
                except OSError as exc:
                    log.warning("%s cache write failed: %s", key, exc)
                self._mem[key] = (time.time(), data)
                return data
            except (MoeError, ValueError) as exc:
                if mem:
                    log.warning("%s refresh failed (%s); keeping previous data", key, exc)
                    self._mem[key] = (time.time() - ttl + 900, mem[1])
                    return mem[1]
                try:
                    data = _load_valid(path.read_text(encoding="utf-8"), validate)
                    log.warning("%s refresh failed (%s); using stale disk cache", key, exc)
                    self._mem[key] = (time.time() - ttl + 900, data)
                    return data
                except (OSError, ValueError):
                    raise MoeError(f"无法获取曲目数据（{key}），请稍后再试") from exc

    async def albums(self) -> dict[str, Any]:
        data = await self._cached_json("albums", f"{self.base}/albums", ALBUMS_TTL, 16_000_000, validate_albums)
        if not isinstance(data, dict):
            raise MoeError("曲目数据格式异常")
        return data

    async def diffdiff(self) -> list[list[Any]]:
        data = await self._cached_json("diffdiff", f"{self.base}/diffdiff", DIFFDIFF_TTL, 8_000_000, validate_diffdiff)
        if not isinstance(data, list):
            raise MoeError("难度数据格式异常")
        return data

    def static_age(self, key: str) -> float | None:
        mem = self._mem.get(key)
        return time.time() - mem[0] if mem else None

    # ------------------------------------------------------------------ covers
    async def _load_cover_map(self, force: bool = False) -> dict[str, str]:
        now = time.time()
        if self._cover_map and not force and now - self._cover_map_ts < COVER_MAP_TTL:
            return self._cover_map
        async with self._lock("cover-map"):
            now = time.time()
            if self._cover_map and not force and now - self._cover_map_ts < COVER_MAP_TTL:
                return self._cover_map
            path = self.cache_dir / "cover_map.json"
            if not force and not self._cover_map:
                try:
                    st = path.stat()
                    data = parse_json(path.read_text(encoding="utf-8"))
                    mapping = {k: v for k, v in data.items() if valid_cover_name(k) and ASSET_PATH_RE.match(str(v))}
                    if mapping:
                        self._cover_map, self._cover_map_ts = mapping, st.st_mtime
                        if now - st.st_mtime < COVER_MAP_TTL:
                            return mapping
                except (OSError, ValueError, AttributeError):
                    pass
            try:
                html = (await self._fetch(self.site + "/", max_bytes=3_000_000, timeout=40)).decode("utf-8", "replace")
                m = _INDEX_JS_RE.search(html)
                if not m:
                    raise MoeError("未找到前端脚本")
                js = (await self._fetch(self.site + m.group(0), max_bytes=16_000_000, timeout=60)).decode("utf-8", "replace")
                mapping = {}
                for name, asset in _COVER_MAP_RE.findall(js):
                    if valid_cover_name(name) and ASSET_PATH_RE.match(asset):
                        mapping[name] = asset
                if len(mapping) < 50:
                    raise MoeError(f"曲绘映射解析结果过少（{len(mapping)}）")
                try:
                    _atomic_write(path, json.dumps(mapping, ensure_ascii=False).encode("utf-8"))
                except OSError as exc:
                    log.warning("cover map cache write failed: %s", exc)
                self._cover_map, self._cover_map_ts = mapping, time.time()
                log.info("cover map loaded: %d entries", len(mapping))
            except MoeError as exc:
                log.warning("cover map refresh failed: %s", exc)
                # 保留旧映射，30 分钟后再试
                self._cover_map_ts = time.time() - COVER_MAP_TTL + 1800
            return self._cover_map

    def cover_cached(self, name: str) -> bytes | None:
        if not name or not valid_cover_name(name):
            return None
        for ext in ("webp", "png", "jpg"):
            p = self.cover_dir / f"{name}.{ext}"
            if p.is_file():
                try:
                    return p.read_bytes()
                except OSError:
                    return None
        return None

    async def cover(self, name: str) -> bytes | None:
        if not name or not valid_cover_name(name):
            return None
        hit = self.cover_cached(name)
        if hit is not None:
            return hit
        now = time.time()
        if now - self._cover_fail.get(name, 0.0) < 3600:
            return None
        try:
            mapping = await self._load_cover_map()
            asset = mapping.get(name)
            if not asset and now - self._cover_map_refetch_at > 3600:
                self._cover_map_refetch_at = now
                mapping = await self._load_cover_map(force=True)
                asset = mapping.get(name)
            if not asset:
                self._cover_fail[name] = now
                return None
            async with self._cover_sem, self._lock("cover:" + name):
                hit = self.cover_cached(name)
                if hit is not None:
                    return hit
                raw = await self._fetch(self.site + asset, max_bytes=3_000_000, timeout=30, retries=1)
                ext = asset.rsplit(".", 1)[1].lower().replace("jpeg", "jpg")
                # 解码 + 缩放是 CPU 活，放到线程里，避免卡住事件循环（心跳等）
                data = await asyncio.to_thread(_prepare_cover, raw, ext)
                if data is None:
                    self._cover_fail[name] = now
                    return None
                try:
                    _atomic_write(self.cover_dir / f"{name}.{ext}", data)
                except OSError as exc:
                    # 写盘失败不能打断预热；记一次失败，1 小时内不再重复下载
                    log.warning("cover %s write failed: %s", name, exc)
                    self._cover_fail[name] = now
                    return data
                self.stats["cover_downloads"] += 1
                return data
        except MoeError as exc:
            log.debug("cover %s failed: %s", name, exc)
            self._cover_fail[name] = now
            return None

    async def covers(self, names: list[str]) -> dict[str, bytes]:
        uniq = [n for n in dict.fromkeys(names) if n]
        results = await asyncio.gather(*(self.cover(n) for n in uniq), return_exceptions=True)
        return {n: r for n, r in zip(uniq, results) if isinstance(r, (bytes, bytearray))}

    async def warm_covers(self, names: list[str], delay: float = 0.6) -> int:
        """后台慢速预热曲绘缓存（礼貌限速）。"""
        done = 0
        for name in names:
            if self.cover_cached(name) is not None:
                continue
            if await self.cover(name):
                done += 1
            await asyncio.sleep(delay)
        return done
