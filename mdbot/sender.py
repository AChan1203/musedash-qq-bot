"""把回复（文本 / 图片）投递到 QQ。

QQ 官方接口的被动回复：
- 同一条用户消息（msg_id）最多回复 5 次（群）/ 5 次（单聊），``msg_seq`` 不能重复；
- 文本走 ``msg_type=0``，图片先上传富媒体拿 ``file_info`` 再发 ``msg_type=7``；
- 文本里的 URL / 域名未报备会被拒（40054010），这里自动隐藏链接、把域名的点换成全角后重发一次；
- 所有文本里的尖括号都换成全角，外部内容无法注入 QQ 富文本标签。
"""

from __future__ import annotations

import io
import logging
import re
from dataclasses import dataclass

from mdbot.qq_rest import QQApiError, QQRest, Target

_log = logging.getLogger("mdbot.sender")

IMAGE_BYTE_BUDGET = 4 * 1024 * 1024
_URL_RE = re.compile(r"(?:https?://|www\.)\S+", re.IGNORECASE)
# 不带协议的裸域名（如 musedash.moe）：QQ 同样可能按未报备链接拒发，重试时把点换成全角
_DOMAIN_RE = re.compile(
    r"(?<![A-Za-z0-9.@-])((?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,24})(?![A-Za-z0-9-])(?!\.[A-Za-z0-9])",
    re.IGNORECASE,
)

CODE_LENGTH_LIMIT = 40054007
CODE_URL_REJECTED = 40054010
CODE_PASSIVE_EXHAUSTED = 40034128
CODE_MSG_NOT_GROUP_MEMBER = (40034101, 40054003)
CODE_MSG_DEDUP = 40054005
MAX_TEXT_CHARS = 1500


@dataclass(slots=True)
class Reply:
    kind: str  # "text" | "image"
    text: str = ""
    data: bytes | None = None

    @staticmethod
    def text_of(text: str) -> "Reply":
        return Reply("text", text=text)

    @staticmethod
    def image_of(data: bytes) -> "Reply":
        return Reply("image", data=data)


def _code(exc: QQApiError) -> int | None:
    try:
        return int(exc.code)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def neutralize(text: str) -> str:
    """出站文本统一把尖括号换成全角：昵称、曲名、服务器消息等外部内容里的
    <qqbot-at-everyone /> 之类富文本标签就不会被 QQ 解析。"""
    return text.replace("<", "＜").replace(">", "＞")


def _strip_urls(text: str) -> str:
    text = _URL_RE.sub("〔链接已隐藏〕", text)
    text = _DOMAIN_RE.sub(lambda m: m.group(1).replace(".", "．"), text)
    return text.strip()


def _split_text(text: str, limit: int = MAX_TEXT_CHARS) -> list[str]:
    text = text.strip()
    if len(text) <= limit:
        return [text] if text else []
    parts: list[str] = []
    buf = ""
    for line in text.splitlines():
        if len(buf) + len(line) + 1 > limit and buf:
            parts.append(buf.rstrip())
            buf = ""
        while len(line) > limit:
            parts.append(line[:limit])
            line = line[limit:]
        buf += line + "\n"
    if buf.strip():
        parts.append(buf.rstrip())
    return parts


def shrink_image(data: bytes, budget: int = IMAGE_BYTE_BUDGET) -> bytes:
    """超出体积预算时转 JPEG 并逐步降质 / 缩小。"""
    if len(data) <= budget:
        return data
    try:
        from PIL import Image

        image = Image.open(io.BytesIO(data)).convert("RGB")
        quality = 88
        while True:
            out = io.BytesIO()
            image.save(out, format="JPEG", quality=quality, optimize=True)
            blob = out.getvalue()
            if len(blob) <= budget or (quality <= 50 and image.width <= 900):
                return blob
            if quality > 60:
                quality -= 10
            else:
                image = image.resize((int(image.width * 0.8), int(image.height * 0.8)))
    except Exception as exc:  # noqa: BLE001
        _log.warning("压缩图片失败：%s", exc)
        return data


class Sender:
    def __init__(self, rest: QQRest) -> None:
        self.rest = rest

    async def deliver(self, target: Target, msg_id: str, replies: list[Reply], *, start_seq: int = 0, limit: int = 5) -> int:
        """按顺序发送，返回最后使用的 msg_seq（便于同一 msg_id 继续追加）。"""
        seq = start_seq
        queue: list[Reply] = []
        for reply in replies:
            if reply.kind == "text":
                queue.extend(Reply.text_of(chunk) for chunk in _split_text(reply.text))
            elif reply.data:
                queue.append(reply)
        for reply in queue:
            if seq >= limit:
                _log.warning("已达到被动回复上限 %d 条，剩余消息不再发送", limit)
                break
            seq += 1
            if reply.kind == "text":
                status = await self._send_text(target, reply.text, msg_id=msg_id, msg_seq=seq)
            else:
                status = await self._send_image(target, reply.data or b"", msg_id=msg_id, msg_seq=seq)
                if status == "fail" and seq < limit:
                    seq += 1
                    status = await self._send_text(
                        target, "（图片发送失败，请稍后再试）", msg_id=msg_id, msg_seq=seq
                    )
            if status == "stop":
                break
        return seq

    async def _send_text(self, target: Target, text: str, *, msg_id: str, msg_seq: int) -> str:
        body = neutralize(text).strip()
        if not body:
            return "ok"
        for attempt in range(2):
            try:
                await self.rest.send_text(target, body, msg_id=msg_id, msg_seq=msg_seq)
                return "ok"
            except QQApiError as exc:
                code = _code(exc)
                if code == CODE_URL_REJECTED and attempt == 0:
                    stripped = _strip_urls(body)
                    if stripped and stripped != body:
                        body = stripped
                        continue
                if code == CODE_PASSIVE_EXHAUSTED:
                    _log.warning("被动回复次数/时效已用尽：%s", exc)
                    return "stop"
                if code in CODE_MSG_NOT_GROUP_MEMBER:
                    _log.error("发送失败：机器人不在该群或被禁言（%s）", exc)
                    return "stop"
                if code == CODE_MSG_DEDUP:
                    _log.warning("消息被去重（msg_seq 冲突）：%s", exc)
                    return "fail"
                _log.warning("文本发送失败 seq=%s：%s", msg_seq, exc)
                return "fail"
        return "fail"

    async def _send_image(self, target: Target, data: bytes, *, msg_id: str, msg_seq: int) -> str:
        if not data:
            return "fail"
        try:
            file_info = await self.rest.upload_image(target, data=shrink_image(data), file_name="musedash.jpg")
            await self.rest.send_image(target, file_info, msg_id=msg_id, msg_seq=msg_seq)
            return "ok"
        except QQApiError as exc:
            if _code(exc) == CODE_PASSIVE_EXHAUSTED:
                return "stop"
            _log.warning("图片发送失败 seq=%s：%s", msg_seq, exc)
            return "fail"
