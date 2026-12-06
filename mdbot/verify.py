"""手机号 / 邮箱验证码。

说明：MuseDash（PeroPeroGames）没有公开的手机号登录或短信接口——游戏里的手机号账号属于
TapTap(XD) / 天下网游等发行商 SDK，第三方既不能也不应该去调用（逆向登录接口违反用户协议，
还会让 bot 持有可接管玩家账号的凭据）。

所以这里实现的是 **bot 自己的身份验证**：
- 用户在私聊里提交手机号（或邮箱），bot 通过管理员配置的短信服务（腾讯云 SMS）/ SMTP 邮箱发送 6 位验证码；
- 验证通过后，手机号的 HMAC 摘要与 MD 账号绑定关联：换 QQ、在别的群里，只要验证同一个手机号就能找回绑定；
- 不配置服务商时功能自动关闭，**绝不会**有任何“控制台打印验证码”之类的旁路。

安全：验证码只在内存里存 HMAC、5 分钟过期、最多尝试 5 次、常量时间比较；
发送频控按「用户 / 号码 / 全局」三个维度，失败的发送也计入次数；手机号只在私聊里处理，日志与回复只出现打码形式。
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import re
import secrets
import smtplib
import ssl
import time
import unicodedata
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formataddr
from typing import Any, Protocol

import aiohttp

from .config import Settings
from .store import Store, day_start, mask_email, mask_phone

log = logging.getLogger("mdbot.verify")

# 纯 ASCII 数字 + fullmatch：\d 会匹配阿拉伯-印度数字等 Unicode 数字，$ 会放过结尾的 \n
PHONE_RE = re.compile(r"(?:\+?86)?(1[3-9][0-9]{9})", re.ASCII)
EMAIL_RE = re.compile(
    r"^[A-Za-z0-9._%+\-]{1,64}@[A-Za-z0-9](?:[A-Za-z0-9\-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9\-]{0,61}[A-Za-z0-9])?)*\.[A-Za-z]{2,24}\Z"
)
CHANNEL_NAMES = {"sms": "短信", "email": "邮件"}
VERIFIED_TTL = 600.0
SMS_FAILED = "短信发送失败，请稍后再试或联系管理员"
_GMAIL_DOMAINS = {"gmail.com", "googlemail.com"}


class VerifyError(Exception):
    """可以直接回复给用户的验证错误。"""


def normalize_phone(text: str) -> str | None:
    """NFKC 后去掉空格 / 横线 / 括号（全角数字因此可用）；归一后仍含非 ASCII 字符的一律拒绝。"""
    t = unicodedata.normalize("NFKC", text or "")
    t = re.sub(r"[\s\-()]", "", t)
    if not t.isascii():
        return None
    m = PHONE_RE.fullmatch(t)
    return m.group(1) if m else None


def normalize_email(text: str) -> str | None:
    t = unicodedata.normalize("NFKC", text or "").strip()
    if len(t) > 254 or not EMAIL_RE.match(t):
        return None
    user, domain = t.rsplit("@", 1)
    return f"{user}@{domain.lower()}"


def canonical_email(email: str) -> str:
    """频控专用的邮箱规范形式：小写、去掉 +tag；Gmail 再去掉点并把 googlemail.com 归一成 gmail.com。

    只用于“每个邮箱每日上限”的计数，绑定 / 找回用的身份摘要（target_hash）不受影响。
    """
    user, sep, domain = email.strip().lower().rpartition("@")
    if not sep or not user:
        return email.strip().lower()
    user = user.split("+", 1)[0] or user
    if domain in _GMAIL_DOMAINS:
        user = user.replace(".", "") or user
        domain = "gmail.com"
    return f"{user}@{domain}"


def looks_like_phone(text: str) -> bool:
    digits = re.sub(r"\D", "", unicodedata.normalize("NFKC", text or ""))
    return bool(re.search(r"1[3-9]\d{9}", digits))


class Provider(Protocol):
    channel: str

    @property
    def configured(self) -> bool: ...

    async def send(self, session: aiohttp.ClientSession, target: str, code: str, minutes: int) -> None: ...


# --------------------------------------------------------------------------- 腾讯云短信
class TencentSmsProvider:
    """腾讯云短信 SendSms（API 3.0，TC3-HMAC-SHA256 签名）。

    需要在腾讯云控制台申请：短信签名（SignName）、验证码模板（TemplateId，模板形如
    「验证码为：{1}，{2} 分钟内有效」）、应用 SdkAppId，以及 API 密钥 SecretId/SecretKey。
    """

    channel = "sms"
    HOST = "sms.tencentcloudapi.com"
    SERVICE = "sms"
    ACTION = "SendSms"
    VERSION = "2021-01-11"

    def __init__(self, cfg: dict[str, Any]) -> None:
        self.provider = str(cfg.get("provider") or "").strip().lower()
        self.secret_id = str(cfg.get("secret_id") or "").strip()
        self.secret_key = str(cfg.get("secret_key") or "").strip()
        self.sdk_app_id = str(cfg.get("sdk_app_id") or "").strip()
        self.sign_name = str(cfg.get("sign_name") or "").strip()
        self.template_id = str(cfg.get("template_id") or "").strip()
        self.region = str(cfg.get("region") or "ap-guangzhou").strip()
        self.with_minutes = bool(cfg.get("template_has_minutes", True))

    @property
    def configured(self) -> bool:
        return self.provider == "tencent" and all(
            (self.secret_id, self.secret_key, self.sdk_app_id, self.sign_name, self.template_id)
        )

    @staticmethod
    def _sha256(data: str) -> str:
        return hashlib.sha256(data.encode("utf-8")).hexdigest()

    @staticmethod
    def _hmac(key: bytes, msg: str) -> bytes:
        return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()

    def build_headers(self, payload: str, ts: int) -> dict[str, str]:
        date = time.strftime("%Y-%m-%d", time.gmtime(ts))
        signed_headers = "content-type;host;x-tc-action"
        canonical_headers = (
            "content-type:application/json; charset=utf-8\n"
            f"host:{self.HOST}\n"
            f"x-tc-action:{self.ACTION.lower()}\n"
        )
        canonical_request = f"POST\n/\n\n{canonical_headers}\n{signed_headers}\n{self._sha256(payload)}"
        scope = f"{date}/{self.SERVICE}/tc3_request"
        string_to_sign = f"TC3-HMAC-SHA256\n{ts}\n{scope}\n{self._sha256(canonical_request)}"
        k_date = self._hmac(("TC3" + self.secret_key).encode("utf-8"), date)
        k_service = self._hmac(k_date, self.SERVICE)
        k_signing = self._hmac(k_service, "tc3_request")
        signature = hmac.new(k_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
        return {
            "Authorization": (
                f"TC3-HMAC-SHA256 Credential={self.secret_id}/{scope}, "
                f"SignedHeaders={signed_headers}, Signature={signature}"
            ),
            "Content-Type": "application/json; charset=utf-8",
            "Host": self.HOST,
            "X-TC-Action": self.ACTION,
            "X-TC-Timestamp": str(ts),
            "X-TC-Version": self.VERSION,
            "X-TC-Region": self.region,
        }

    async def send(self, session: aiohttp.ClientSession, target: str, code: str, minutes: int) -> None:
        params = [code, str(minutes)] if self.with_minutes else [code]
        payload = json.dumps(
            {
                "PhoneNumberSet": ["+86" + target],
                "SmsSdkAppId": self.sdk_app_id,
                "SignName": self.sign_name,
                "TemplateId": self.template_id,
                "TemplateParamSet": params,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
        headers = self.build_headers(payload, int(time.time()))
        try:
            async with session.post(
                f"https://{self.HOST}/",
                data=payload.encode("utf-8"),
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=15),
                allow_redirects=False,
            ) as resp:
                data = await resp.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
            log.warning("tencent sms request failed: %s", type(exc).__name__)
            raise VerifyError("短信服务暂时不可用，请稍后再试") from exc
        response = data.get("Response") if isinstance(data, dict) else None
        if not isinstance(response, dict):
            raise VerifyError("短信服务返回异常")
        # 错误码只进日志（截断，且不记录 Message——可能含号码；号码只记打码形式），用户只看到通用提示
        if "Error" in response:
            err = response.get("Error")
            code = err.get("Code") if isinstance(err, dict) else None
            log.warning("tencent sms error: %s (to %s)", str(code)[:64], mask_phone(target))
            raise VerifyError(SMS_FAILED)
        status_set = response.get("SendStatusSet")
        status = status_set[0] if isinstance(status_set, list) and status_set else None
        code = status.get("Code") if isinstance(status, dict) else None
        if str(code) != "Ok":
            log.warning("tencent sms status: %s (to %s)", str(code)[:64], mask_phone(target))
            raise VerifyError(SMS_FAILED)


# --------------------------------------------------------------------------- SMTP 邮件
class SmtpEmailProvider:
    """SMTP 邮件验证码（如 QQ 邮箱：smtp.qq.com:465 + 授权码）。"""

    channel = "email"

    def __init__(self, cfg: dict[str, Any]) -> None:
        self.host = str(cfg.get("host") or "").strip()
        try:
            self.port = int(cfg.get("port") or 465)
        except (TypeError, ValueError):
            self.port = 465
        self.user = str(cfg.get("user") or "").strip()
        self.password = str(cfg.get("password") or "")
        self.from_name = str(cfg.get("from_name") or "MuseDash 查分 Bot")[:40]
        self.enabled = bool(cfg.get("enabled", True))

    @property
    def configured(self) -> bool:
        return self.enabled and bool(self.host and self.user and self.password)

    async def send(self, session: aiohttp.ClientSession, target: str, code: str, minutes: int) -> None:
        try:
            await asyncio.to_thread(self._send_sync, target, code, minutes)
        except (smtplib.SMTPException, OSError, ssl.SSLError) as exc:
            log.warning("smtp send failed: %s", type(exc).__name__)
            raise VerifyError("邮件发送失败，请稍后再试") from exc

    def _send_sync(self, target: str, code: str, minutes: int) -> None:
        msg = EmailMessage()
        msg["Subject"] = f"MuseDash 查分 Bot 验证码：{code}"
        msg["From"] = formataddr((self.from_name, self.user))
        msg["To"] = target
        msg.set_content(
            f"你的验证码是 {code}，{minutes} 分钟内有效。\n\n"
            "请在 QQ 私聊中向 bot 发送「验证 验证码」完成绑定。\n"
            "如果这不是你本人的操作，请忽略这封邮件。"
        )
        ctx = ssl.create_default_context()
        if self.port == 465:
            with smtplib.SMTP_SSL(self.host, self.port, context=ctx, timeout=20) as smtp:
                smtp.login(self.user, self.password)
                smtp.send_message(msg)
        else:
            with smtplib.SMTP(self.host, self.port, timeout=20) as smtp:
                smtp.starttls(context=ctx)
                smtp.login(self.user, self.password)
                smtp.send_message(msg)


# --------------------------------------------------------------------------- 验证流程
@dataclass(slots=True)
class Pending:
    channel: str
    target_hash: str
    target_mask: str
    code_hash: str
    expires: float
    created: float
    attempts: int = 0
    player_id: str = ""
    nickname: str = ""


@dataclass(slots=True)
class Verified:
    channel: str
    target_hash: str
    target_mask: str
    expires: float


class Verifier:
    def __init__(
        self,
        settings: Settings,
        store: Store,
        providers: dict[str, Any] | None = None,
    ) -> None:
        self.settings = settings
        self.store = store
        self.providers: dict[str, Any] = (
            providers
            if providers is not None
            else {"sms": TencentSmsProvider(settings.sms), "email": SmtpEmailProvider(settings.email)}
        )
        self._pending: dict[str, Pending] = {}
        self._verified: dict[str, Verified] = {}
        # openid -> (who, 频控摘要, 渠道, 时间)：已通过限额检查、正在发送（尚未落库）的验证码
        self._sending: dict[str, tuple[str, str, str, float]] = {}
        self._session: aiohttp.ClientSession | None = None
        self._lock = asyncio.Lock()

    def available(self, channel: str) -> bool:
        p = self.providers.get(channel)
        return bool(p is not None and p.configured)

    def status(self) -> dict[str, Any]:
        try:
            sent_today = self.store.verify_count(since=day_start())
        except Exception:  # noqa: BLE001 - 状态查询不能影响主流程
            sent_today = -1
        return {
            "sms": self.available("sms"),
            "email": self.available("email"),
            "pending": len(self._pending),
            "sent_today": sent_today,
        }

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()

    async def _sess(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20))
        return self._session

    def _code_hash(self, openid: str, code: str) -> str:
        return self.store.digest(f"code:{openid}:{code}")

    def cleanup(self) -> None:
        now = time.time()
        for key in [k for k, p in self._pending.items() if p.expires < now]:
            self._pending.pop(key, None)
        for key in [k for k, v in self._verified.items() if v.expires < now]:
            self._verified.pop(key, None)

    def normalize(self, channel: str, raw: str) -> tuple[str, str]:
        if channel == "sms":
            target = normalize_phone(raw)
            if not target:
                raise VerifyError("手机号格式不正确：目前只支持中国大陆 11 位手机号")
            return target, mask_phone(target)
        target = normalize_email(raw)
        if not target:
            raise VerifyError("邮箱格式不正确")
        return target, mask_email(target)

    def target_hash(self, channel: str, target: str) -> str:
        return self.store.digest(f"{channel}:{target.lower()}")

    def rate_key(self, channel: str, target: str) -> str:
        """“每个号码 / 邮箱每日上限”用的摘要：邮箱先做别名归一（a+1@x、a.b@gmail 算同一个），手机号与身份摘要相同。"""
        return self.target_hash(channel, canonical_email(target) if channel == "email" else target)

    async def request(self, openid: str, channel: str, raw_target: str, *, player_id: str = "", nickname: str = "") -> str:
        """发送验证码，返回打码后的目标（138****5678 / ab***@qq.com）。"""
        provider = self.providers.get(channel)
        if provider is None or not provider.configured:
            raise VerifyError(
                f"管理员还没有配置{CHANNEL_NAMES.get(channel, channel)}服务，暂时不能用验证码绑定。\n"
                "可以先发送「绑定 游戏昵称」完成普通绑定。"
            )
        target, mask = self.normalize(channel, raw_target)
        s = self.settings
        # 锁内只做限额检查并登记“发送中”预留；真正的网络发送放到锁外，
        # 避免一个慢的短信/邮件服务（最长 20 秒）把所有人的验证码请求串行卡住。
        # 预留会计入发送间隔与各项每日上限，因此并发请求无法绕过限额。
        async with self._lock:
            self.cleanup()
            if openid in self._sending:
                raise VerifyError("上一条验证码还在发送中，请稍等几秒再试")
            who = self.store.who(openid)
            thash = self.target_hash(channel, target)  # 身份摘要：绑定 / 找回用，保持不变
            rhash = self.rate_key(channel, target)  # 频控摘要：别名归一后的
            now = time.time()
            inflight = list(self._sending.values())
            last = max([self.store.verify_last(who)] + [r[3] for r in inflight if r[0] == who])
            wait = s.verify_send_interval - (now - last)
            if wait > 0:
                raise VerifyError(f"发送太频繁了，请 {int(wait) + 1} 秒后再试")
            since = day_start(now)
            if self.store.verify_count(since=since, who=who) + sum(r[0] == who for r in inflight) >= s.verify_daily_per_user:
                raise VerifyError("你今天获取验证码的次数已经用完了，明天再试吧")
            if self.store.verify_count(since=since, target_hash=rhash) + sum(r[1] == rhash for r in inflight) >= s.verify_daily_per_target:
                raise VerifyError("这个号码今天收到的验证码太多了，明天再试吧")
            # 全局上限按渠道分别计：邮件刷满不会连带把短信也锁死，反之亦然
            if self.store.verify_count(since=since, channel=channel) + sum(r[2] == channel for r in inflight) >= s.verify_daily_global:
                raise VerifyError("今天 bot 的验证码发送总量已达上限，明天再试吧")
            self._sending[openid] = (who, rhash, channel, now)
        code = f"{secrets.randbelow(1_000_000):06d}"
        minutes = max(1, int(s.verify_code_ttl // 60))
        ok = False
        try:
            await provider.send(await self._sess(), target, code, minutes)
            ok = True
        finally:
            # 失败也计数，避免被用来反复打服务商接口；落库与撤销预留之间没有 await，计数不会出现空档
            try:
                self.store.add_verify_event(who, rhash, channel, ok)
            finally:
                self._sending.pop(openid, None)
        sent = time.time()
        self._pending[openid] = Pending(
            channel=channel,
            target_hash=thash,
            target_mask=mask,
            code_hash=self._code_hash(openid, code),
            expires=sent + s.verify_code_ttl,
            created=sent,
            player_id=player_id,
            nickname=nickname,
        )
        log.info("verify code sent via %s to %s (who=%s)", channel, mask, who)
        return mask

    def has_pending(self, openid: str) -> bool:
        p = self._pending.get(openid)
        return bool(p and p.expires >= time.time())

    def confirm(self, openid: str, code: str) -> Pending:
        p = self._pending.get(openid)
        if p is None:
            raise VerifyError("没有待验证的请求。请先私聊发送「手机绑定 手机号」或「邮箱绑定 邮箱」")
        if time.time() > p.expires:
            self._pending.pop(openid, None)
            raise VerifyError("验证码已过期，请重新获取")
        digits = re.sub(r"\D", "", unicodedata.normalize("NFKC", code or ""))
        p.attempts += 1
        if len(digits) != 6 or not hmac.compare_digest(p.code_hash, self._code_hash(openid, digits)):
            left = self.settings.verify_max_attempts - p.attempts
            if left <= 0:
                self._pending.pop(openid, None)
                raise VerifyError("验证码错误次数过多，本次验证已作废，请重新获取")
            raise VerifyError(f"验证码不正确，还可以再试 {left} 次")
        self._pending.pop(openid, None)
        return p

    def remember_verified(self, openid: str, p: Pending) -> None:
        self._verified[openid] = Verified(p.channel, p.target_hash, p.target_mask, time.time() + VERIFIED_TTL)

    def take_verified(self, openid: str) -> Verified | None:
        v = self._verified.pop(openid, None)
        if v is None or v.expires < time.time():
            return None
        return v
