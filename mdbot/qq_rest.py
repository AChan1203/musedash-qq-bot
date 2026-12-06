"""QQ 开放平台 REST 客户端。

覆盖本项目用到的全部接口（字段与限制依据 QQ 机器人官方文档 v2）：

* ``POST https://bots.qq.com/app/getAppAccessToken`` —— 换 ``access_token``
* ``GET  /users/@me``                                —— 机器人自身信息（自检用）
* ``POST /v2/{groups|users}/{openid}/messages``      —— 发消息（``msg_type`` 0/7）
* ``POST /v2/{groups|users}/{openid}/files``         —— 上传富媒体换 ``file_info``
* ``POST /v2/{groups|users}/{openid}/upload_prepare``      —— 大文件分片：预上传
* ``POST /v2/{groups|users}/{openid}/upload_part_finish``  —— 大文件分片：分片完成

图片上传有两条路，``upload_mode`` 控制：

* ``auto``（默认）：先试二进制直传（base64，≤5MB），失败再走官方推荐的分片上传；
* ``file_data``：只走二进制直传；
* ``chunked``：只走分片上传（预上传 → PUT 各分片 → 分片完成 → 合并）。

图片都是本地 PIL 生成的 PNG（一般几十~几百 KB），所以绝大多数情况下直传一次
就够；分片路径是为了在直传被拒时仍然能把图发出去。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import aiohttp

TOKEN_URL = "https://bots.qq.com/app/getAppAccessToken"
TOKEN_REFRESH_MARGIN = 60.0
HTTP_OK = {200, 201, 202, 204}
DIRECT_UPLOAD_LIMIT = 5 * 1024 * 1024  # 二进制直传官方上限 5MB
MD5_10M_WINDOW = 10002432
MEDIA_PREPARE_PATH = "/v2/media-images/prepare"
MEDIA_COMPLETE_PATH = "/v2/media-images/complete"
MEDIA_IMAGE_LIMIT = 10 * 1024 * 1024  # 素材图片单张上限 10MB

_log = logging.getLogger("qqbot.rest")
MAX_UPLOAD_PARTS = 1000  # 预上传返回的分片数上限（图片只有几百 KB，正常只有 1 片）


def _as_int(value: Any, default: int, lo: int, hi: int) -> int:
    """把接口返回的数字字段安全地转成 int 并限幅；缺失 / 为 0（同原来的 ``x or 默认值``）、类型不对、NaN/inf 时用默认值。"""
    if not value:
        return default
    try:
        n = int(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return max(lo, min(hi, n))


class QQApiError(RuntimeError):
    """QQ 接口返回了非 2xx 响应。"""

    def __init__(self, status: int, payload: Any, *, url: str = "") -> None:
        self.status = status
        self.payload = payload
        self.url = url
        if isinstance(payload, dict):
            self.code = payload.get("code")
            message = payload.get("message") or payload.get("msg") or ""
        else:
            self.code = None
            message = str(payload)[:200]
        super().__init__(f"HTTP {status} code={self.code} {message}".strip())

    @property
    def retryable(self) -> bool:
        return self.status >= 500 or self.status == 429


@dataclass(frozen=True, slots=True)
class Target:
    """消息投递目标：群聊或单聊。"""

    kind: str  # "group" | "c2c"
    openid: str

    @property
    def messages_path(self) -> str:
        return f"/v2/groups/{self.openid}/messages" if self.kind == "group" else f"/v2/users/{self.openid}/messages"

    @property
    def files_path(self) -> str:
        return f"/v2/groups/{self.openid}/files" if self.kind == "group" else f"/v2/users/{self.openid}/files"

    @property
    def prepare_path(self) -> str:
        base = f"/v2/groups/{self.openid}" if self.kind == "group" else f"/v2/users/{self.openid}"
        return f"{base}/upload_prepare"

    @property
    def part_finish_path(self) -> str:
        base = f"/v2/groups/{self.openid}" if self.kind == "group" else f"/v2/users/{self.openid}"
        return f"{base}/upload_part_finish"

    def __str__(self) -> str:  # pragma: no cover - 日志用
        label = "群" if self.kind == "group" else "单聊"
        return f"{label}:{self.openid[:8]}…" if len(self.openid) > 8 else f"{label}:{self.openid}"


class TokenManager:
    """``access_token`` 的获取与自动续期。"""

    def __init__(self, appid: str, secret: str, *, timeout: float = 20.0) -> None:
        self.appid = appid
        self.secret = secret
        self.timeout = timeout
        self._token: str | None = None
        self._expire_at: float = 0.0
        self._lock = asyncio.Lock()

    async def get(self, *, force: bool = False) -> str:
        now = time.time()
        if not force and self._token and now < self._expire_at - TOKEN_REFRESH_MARGIN:
            return self._token
        async with self._lock:
            now = time.time()
            if not force and self._token and now < self._expire_at - TOKEN_REFRESH_MARGIN:
                return self._token
            token, expires_in = await self._fetch()
            self._token = token
            self._expire_at = time.time() + expires_in
            _log.info("已获取 access_token（有效期 %ss）", int(expires_in))
            return token

    async def _fetch(self) -> tuple[str, float]:
        body = {"appId": self.appid, "clientSecret": self.secret}
        async with aiohttp.ClientSession() as session:
            # 不跟随重定向：凭据只发给 TOKEN_URL 本身，任何 3xx 都当错误
            async with session.post(
                TOKEN_URL, json=body, timeout=aiohttp.ClientTimeout(total=self.timeout), allow_redirects=False
            ) as response:
                if 300 <= response.status < 400:
                    raise QQApiError(response.status, "意外的重定向", url=TOKEN_URL)
                text = await response.text()
                if response.status not in HTTP_OK:
                    raise QQApiError(response.status, _safe_json(text), url=TOKEN_URL)
        data = _safe_json(text)
        if not isinstance(data, dict):
            raise QQApiError(0, f"token 响应无法解析: {text[:200]}", url=TOKEN_URL)
        token = str(data.get("access_token") or "")
        if not token:
            raise QQApiError(0, data, url=TOKEN_URL)
        try:
            expires_in = float(data.get("expires_in") or 7200)
        except (TypeError, ValueError):
            expires_in = 7200.0
        if not (60.0 <= expires_in <= 86400.0):  # 同时挡掉 NaN / inf / 负数，避免令牌永不刷新或每次都刷新
            expires_in = 7200.0
        return token, expires_in


class QQRest:
    """基于 aiohttp 的轻量 REST 封装。"""

    def __init__(
        self,
        appid: str,
        secret: str,
        *,
        api_base: str,
        timeout: float = 15.0,
        upload_mode: str = "auto",
    ) -> None:
        self.appid = appid
        self.api_base = api_base.rstrip("/")
        self.timeout = timeout
        self.upload_mode = upload_mode if upload_mode in {"auto", "file_data", "chunked"} else "auto"
        self.tokens = TokenManager(appid, secret)
        self._session: aiohttp.ClientSession | None = None

    # ------------------------------------------------------------------ 生命周期
    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self.timeout),
                connector=aiohttp.TCPConnector(limit=32, ttl_dns_cache=300),
            )
        return self._session

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

    async def __aenter__(self) -> "QQRest":
        await self._get_session()
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.close()

    # ------------------------------------------------------------------ 基础请求
    async def request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        retries: int = 2,
    ) -> Any:
        url = f"{self.api_base}{path}"
        attempt = 0
        refreshed = False
        while True:
            token = await self.tokens.get()
            headers = {
                "Authorization": f"QQBot {token}",
                "X-Union-Appid": self.appid,
                "Content-Type": "application/json",
                "User-Agent": "musedash-bot/1.0",
            }
            session = await self._get_session()
            try:
                # 不跟随重定向：Authorization 头不能被带到别的主机去
                async with session.request(method, url, json=payload, headers=headers, allow_redirects=False) as response:
                    if 300 <= response.status < 400:
                        raise QQApiError(response.status, "意外的重定向", url=path)
                    text = await response.text()
                    if response.status in HTTP_OK:
                        try:
                            return json.loads(text) if text else None
                        except json.JSONDecodeError:
                            return text
                    data = _safe_json(text)
                    error = QQApiError(response.status, data, url=path)
                    if response.status == 401 and not refreshed:  # token 过期，刷新后重试一次
                        refreshed = True
                        await self.tokens.get(force=True)
                        continue
                    if error.retryable and attempt < retries:
                        attempt += 1
                        await asyncio.sleep(0.6 * attempt)
                        continue
                    raise error
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                if attempt < retries:
                    attempt += 1
                    _log.warning("请求 %s 失败（%s），第 %d 次重试", path, type(exc).__name__, attempt)
                    await asyncio.sleep(0.6 * attempt)
                    continue
                raise QQApiError(0, f"网络错误：{type(exc).__name__}: {exc}", url=path) from exc

    # ------------------------------------------------------------------ 消息
    async def bot_info(self) -> dict[str, Any]:
        data = await self.request("GET", "/users/@me")
        return data if isinstance(data, dict) else {}

    async def send_text(self, target: Target, content: str, *, msg_id: str, msg_seq: int) -> Any:
        body = {"content": content, "msg_type": 0, "msg_seq": msg_seq}
        if msg_id:
            body["msg_id"] = msg_id
        return await self.request("POST", target.messages_path, body)

    async def send_image(
        self, target: Target, file_info: str, *, msg_id: str | None = None, msg_seq: int = 1
    ) -> Any:
        body = {"msg_type": 7, "media": {"file_info": file_info}, "msg_seq": msg_seq}
        if msg_id:
            body["msg_id"] = msg_id
        return await self.request("POST", target.messages_path, body)

    async def send_markdown(
        self, target: Target, content: str, *, msg_id: str | None = None, msg_seq: int = 1
    ) -> Any:
        """发送 Markdown 消息（``msg_type=2``），可内嵌 ``qqbot-media://`` 图片。

        ``msg_id`` 为空时是**主动消息**（不占被动回复次数，但有每日额度）。
        """
        body = {"msg_type": 2, "markdown": {"content": content}, "msg_seq": msg_seq}
        if msg_id:
            body["msg_id"] = msg_id
        return await self.request("POST", target.messages_path, body)

    # ------------------------------------------------------------------ 素材图片
    async def upload_material_image(self, data: bytes, *, file_name: str | None = None) -> tuple[str, str]:
        """把本地图片上传到「素材管理」，返回 ``(qqbot-media:// 引用, image_id)``。

        这条路径专供 Markdown 内嵌图片使用：图片在发送时由平台转存，因此发完后
        可以立刻删除素材来释放配额（单机器人上限 100 张）。
        """
        content_type, extension = detect_image_type(data)
        if file_name is None:
            file_name = f"chart-{int(time.time() * 1000)}.{extension}"
        md5 = hashlib.md5(data).hexdigest()
        sha1 = hashlib.sha1(data).hexdigest()
        prepare = await self.request(
            "POST",
            MEDIA_PREPARE_PATH,
            {
                "file_name": file_name,
                "file_size": len(data),
                "content_type": content_type,
                "md5": md5,
                "sha1": sha1,
            },
            retries=1,
        )
        if not isinstance(prepare, dict) or not prepare.get("presigned_url"):
            raise QQApiError(0, prepare, url=MEDIA_PREPARE_PATH)
        upload_id = str(prepare.get("upload_id") or "")
        etag = await self._put_presigned(
            str(prepare["presigned_url"]), data, content_type=content_type, expect_etag=True
        )
        complete = await self.request(
            "POST",
            MEDIA_COMPLETE_PATH,
            {"upload_id": upload_id, "md5": etag or md5},
            retries=1,
        )
        if not isinstance(complete, dict) or not complete.get("url"):
            raise QQApiError(0, complete, url=MEDIA_COMPLETE_PATH)
        return str(complete["url"]), str(complete.get("image_id") or "")

    async def delete_material(self, image_id: str) -> None:
        """删除素材图片以释放配额（发送后调用，已发出的消息不受影响）。"""
        if not image_id:
            return
        try:
            await self.request("DELETE", f"/v2/media-images/{image_id}/delete", None, retries=0)
        except QQApiError as exc:
            _log.debug("删除素材失败 %s：%s", image_id, exc)

    # ------------------------------------------------------------------ 富媒体
    async def upload_image(
        self,
        target: Target,
        *,
        data: bytes | None = None,
        url: str | None = None,
        file_name: str = "chart.png",
    ) -> str:
        """上传图片并返回 ``file_info``。"""
        errors: list[str] = []
        if data is not None and self.upload_mode in {"auto", "file_data"}:
            if len(data) <= DIRECT_UPLOAD_LIMIT:
                try:
                    return await self._upload_direct(target, data, file_name)
                except QQApiError as exc:
                    errors.append(f"直传失败({exc})")
                    _log.info("二进制直传被拒（%s），改用分片上传", exc)
                    if self.upload_mode == "file_data":
                        raise
            else:
                errors.append(f"直传跳过(>{DIRECT_UPLOAD_LIMIT >> 20}MB)")
        if data is not None:
            try:
                return await self._upload_chunked(target, data, file_name)
            except QQApiError as exc:
                errors.append(f"分片失败({exc})")
                _log.warning("分片上传失败：%s", exc)
        if url:
            try:
                result = await self._files(target, {"file_type": 1, "url": url, "srv_send_msg": False})
                return str(result.get("file_info") or "")
            except QQApiError as exc:
                errors.append(f"URL 上传失败({exc})")
        raise QQApiError(0, "图片上传失败：" + "；".join(errors or ["无可用上传方式"]), url=target.files_path)

    async def _upload_direct(self, target: Target, data: bytes, file_name: str) -> str:
        """二进制直传。

        实测（2026-10，v2 接口）：``file_data`` 必须传**纯 base64 字符串**；
        加上社区常见的 ``base64://`` 前缀会被拒（40011000 请求数据异常）。
        为了兼容不同环境，先试纯 base64，再退回带前缀的写法。
        """
        encoded = base64.b64encode(data).decode("ascii")
        last_error: QQApiError | None = None
        for payload_data in (encoded, "base64://" + encoded):
            try:
                result = await self._files(
                    target,
                    {
                        "file_type": 1,
                        "file_name": file_name,
                        "file_data": payload_data,
                        "srv_send_msg": False,
                    },
                    retries=1,
                )
                return _require_file_info(result, target)
            except QQApiError as exc:
                last_error = exc
                _log.debug("直传写法被拒（%s），尝试下一种写法", exc)
        assert last_error is not None
        raise last_error

    async def _upload_chunked(self, target: Target, data: bytes, file_name: str) -> str:
        """预上传 → 逐片 PUT → 分片完成 → 携带 upload_id 合并。"""
        prepare = await self.request(
            "POST",
            target.prepare_path,
            {
                "file_type": 1,
                "file_size": str(len(data)),
                "file_name": file_name,
                "md5": hashlib.md5(data).hexdigest(),
                "sha1": hashlib.sha1(data).hexdigest(),
                "md5_10m": hashlib.md5(data[:MD5_10M_WINDOW]).hexdigest(),
            },
            retries=1,
        )
        if not isinstance(prepare, dict) or not prepare.get("upload_id"):
            raise QQApiError(0, prepare, url=target.prepare_path)
        upload_id = str(prepare["upload_id"])
        block_size = _as_int(prepare.get("block_size"), 5 * 1024 * 1024, 1, 1 << 30)
        parts = prepare.get("parts") or []
        if (
            not isinstance(parts, list)
            or not parts
            or len(parts) > MAX_UPLOAD_PARTS
            or not all(isinstance(part, dict) for part in parts)
        ):
            raise QQApiError(0, prepare, url=target.prepare_path)
        config = prepare.get("upload_config")
        config = config if isinstance(config, dict) else {}
        concurrency = _as_int(config.get("concurrency"), 1, 1, 4)
        semaphore = asyncio.Semaphore(concurrency)

        # 官方文档说分片序号从 0 开始，但实测返回的是 1、2、3…，
        # 所以这里不拿 index 直接乘偏移量，而是按顺序累加各片大小。
        ordered = sorted(parts, key=lambda part: _as_int(part.get("index"), 0, 0, 1 << 30))
        offsets: list[tuple[dict[str, Any], int, int]] = []
        cursor = 0
        for part in ordered:
            size = _as_int(part.get("block_size"), block_size, 0, 1 << 30)
            size = min(size, max(0, len(data) - cursor))
            offsets.append((part, cursor, size))
            cursor += size

        async def _one(item: tuple[dict[str, Any], int, int]) -> None:
            part, start, size = item
            chunk = data[start : start + size]
            presigned = str(part.get("presigned_url") or "")
            if not presigned or not chunk:
                raise QQApiError(0, f"分片 {part.get('index')} 数据为空", url=target.prepare_path)
            async with semaphore:
                await self._put_presigned(presigned, chunk)
                await self.request(
                    "POST",
                    target.part_finish_path,
                    {
                        "upload_id": upload_id,
                        "part_index": _as_int(part.get("index"), 0, 0, 1 << 30),
                        "block_size": str(len(chunk)),
                        "md5": hashlib.md5(chunk).hexdigest(),
                    },
                    retries=1,
                )

        await asyncio.gather(*(_one(item) for item in offsets))
        result = await self._files(
            target,
            {"file_type": 1, "srv_send_msg": False, "file_name": file_name, "upload_id": upload_id},
            retries=1,
        )
        return _require_file_info(result, target)

    async def _files(self, target: Target, body: dict[str, Any], *, retries: int = 2) -> dict[str, Any]:
        result = await self.request("POST", target.files_path, body, retries=retries)
        if not isinstance(result, dict):
            raise QQApiError(0, result, url=target.files_path)
        return result

    async def _put_presigned(
        self,
        url: str,
        chunk: bytes,
        *,
        content_type: str | None = None,
        expect_etag: bool = False,
    ) -> str | None:
        """把数据 PUT 到预签名地址。

        * 不能带 ``Authorization`` 头，否则会破坏签名；
        * 素材图片要求 ``Content-Type`` 与 prepare 时声明的一致，否则 COS 返回 403；
        * ``expect_etag=True`` 时返回响应头里的 ETag（等于文件 MD5，去掉引号）。
        * 只接受 https 地址，且不跟随重定向。
        """
        try:
            parts = urlsplit(url) if isinstance(url, str) else None
            is_https = parts is not None and parts.scheme.lower() == "https" and bool(parts.hostname)
        except ValueError:
            is_https = False
        if not is_https:
            raise QQApiError(0, "presigned_url 非 https", url="presigned-put")
        session = await self._get_session()
        headers: dict[str, str] = {"Content-Length": str(len(chunk))}
        if content_type:
            headers["Content-Type"] = content_type
        last_error: Exception | None = None
        for attempt in range(3):
            try:
                async with session.put(
                    url, data=chunk, headers=headers, timeout=aiohttp.ClientTimeout(total=90), allow_redirects=False
                ) as response:
                    if 300 <= response.status < 400:
                        raise QQApiError(response.status, "意外的重定向", url="presigned-put")
                    if response.status in HTTP_OK:
                        return response.headers.get("ETag", "").strip('"') if expect_etag else None
                    text = await response.text()
                    last_error = QQApiError(response.status, text[:200], url="presigned-put")
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                last_error = exc
            await asyncio.sleep(0.5 * (attempt + 1))
        raise QQApiError(0, f"分片 PUT 失败：{last_error}")


def _require_file_info(result: Any, target: Target) -> str:
    if isinstance(result, dict):
        file_info = str(result.get("file_info") or "")
        if file_info:
            return file_info
    raise QQApiError(0, result, url=target.files_path)


def _safe_json(text: str) -> Any:
    try:
        return json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return text


def detect_image_type(data: bytes) -> tuple[str, str]:
    """按文件头判断图片 MIME 与扩展名（素材上传要求两者严格一致）。"""
    head = data[:16]
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", "png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", "jpg"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif", "gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp", "webp"
    try:  # 兜底：交给 PIL 猜
        import io as _io

        from PIL import Image as _Image

        fmt = (_Image.open(_io.BytesIO(data)).format or "PNG").upper()
        mapping = {
            "PNG": ("image/png", "png"),
            "JPEG": ("image/jpeg", "jpg"),
            "GIF": ("image/gif", "gif"),
            "WEBP": ("image/webp", "webp"),
        }
        if fmt in mapping:
            return mapping[fmt]
    except Exception:  # noqa: BLE001
        pass
    return "image/png", "png"
