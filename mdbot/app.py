"""QQ 官方机器人接入层：botpy 负责网关事件，消息发送走自写的 QQRest + Sender。"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from collections import Counter, OrderedDict
from typing import Any

import botpy
from botpy.message import C2CMessage, GroupMessage

from . import __version__
from .api_moe import MoeClient
from .commands import Ctx, Service, parse, redact
from .config import DATA_DIR, DB_PATH, RUNTIME_PATH, Settings
from .qq_rest import QQRest, Target
from .sender import Reply, Sender
from .store import Store
from .verify import Verifier

log = logging.getLogger("mdbot.app")

PID_PATH = DATA_DIR / "bot.pid"
SEEN_LIMIT = 4000
# 令牌桶限流（容量, 每秒补充）：单用户冷却之外再限制单个群和全局，
# 防止大量账号同时刷指令拖垮事件循环/数据站配额。超限的消息静默丢弃并计入 throttled。
GROUP_BUCKET = (12.0, 0.5)
GLOBAL_BUCKET = (60.0, 5.0)
RUNTIME_INTERVAL = 10.0
MAINTENANCE_INTERVAL = 3600.0
BUCKET_LIMIT = 5000  # 限流桶数量上限，超过时清理
# 带分隔符的手机号（138 1234 5678 / 138-1234-5678 / (138)1234.5678 等）：
# redact 只遮 5 位以上的连续数字，拆开写的手机号需要在日志里额外遮掉
_SEP_PHONE_RE = re.compile(r"(?<!\d)1[3-9]\d(?:[\s\-－.．()（）]{0,3}\d){8}(?!\d)")


def _log_args(cmd: str | None, args: str) -> str:
    """写日志用的指令参数：在 commands.redact 的基础上再遮掉带分隔符的手机号。"""
    return _SEP_PHONE_RE.sub("<phone>", redact(cmd, args))


def write_json_atomic(path, data: dict[str, Any]) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    for _ in range(5):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:  # 读者恰好打开着文件（Windows）
            time.sleep(0.05)
    tmp.unlink(missing_ok=True)


class MuseDashBot(botpy.Client):
    def __init__(
        self,
        settings: Settings,
        *,
        service: Service,
        sender: Sender,
        rest: QQRest,
        store: Store,
        moe: MoeClient,
        verifier: Verifier,
    ) -> None:
        super().__init__(
            intents=botpy.Intents(public_messages=True),
            timeout=20,
            is_sandbox=settings.sandbox,
            ext_handlers=False,
        )
        self.s = settings
        self.service = service
        self.sender = sender
        self.rest = rest
        self.store = store
        self.moe = moe
        self.verifier = verifier
        self.ready = False
        self.bot_name = ""
        self.started_at = time.time()
        self.ready_at: float | None = None
        self.last_event_at: float | None = None
        self.last_error = ""
        self.counters: Counter[str] = Counter()
        self._seen: OrderedDict[str, float] = OrderedDict()
        self._last_cmd: dict[str, float] = {}
        self._buckets: dict[str, list[float]] = {}
        self._sem = asyncio.Semaphore(max(1, int(settings.max_concurrency)))
        self._inflight = 0
        self._tasks: set[asyncio.Task[Any]] = set()
        self._bg_started = False

    # ------------------------------------------------------------------ lifecycle
    def _take_token(self, key: str, spec: tuple[float, float]) -> bool:
        cap, rate = spec
        now = time.monotonic()
        b = self._buckets.get(key)
        if b is None:
            if len(self._buckets) > BUCKET_LIMIT:
                self._prune_buckets(now)
            b = self._buckets[key] = [cap, now, cap, rate]  # [令牌, 上次时间, 容量, 每秒补充]
        tokens = min(cap, b[0] + (now - b[1]) * rate)
        b[1] = now
        if tokens < 1.0:
            b[0] = tokens
            return False
        b[0] = tokens - 1.0
        return True

    def _prune_buckets(self, now: float) -> None:
        """桶太多时只丢掉已经补满的桶（丢掉满桶与保留它等价，不会放松限流）。
        不能整体清空：否则刷出大量新群号就能把所有群（包括正在被限流的群）的限流一起重置。"""

        def level(b: list[float]) -> float:  # 当前令牌占容量的比例（越小 = 越接近被限流）
            return min(b[2], b[0] + (now - b[1]) * b[3]) / b[2]

        live = {k: b for k, b in self._buckets.items() if k == "*" or level(b) < 1.0}
        if len(live) > BUCKET_LIMIT // 2:
            # 仍然太多（大量群同时活跃）：优先丢掉令牌最多、最接近补满的桶——
            # 丢掉它们损失的限流信息最少；正在被限流的桶（令牌最少）一定保留，全局桶始终保留
            tightest = sorted(((k, b) for k, b in live.items() if k != "*"), key=lambda kb: level(kb[1]))
            kept = dict(tightest[: BUCKET_LIMIT // 2])
            if "*" in live:
                kept["*"] = live["*"]
            live = kept
        self._buckets = live

    async def _handle_limited(self, ctx: Ctx, content: str) -> tuple[str, list[Reply]]:
        """先拿并发信号量再处理；整体包在 wait_for 里，排队等待的时间也计入超时预算。"""
        async with self._sem:
            return await self.service.handle(ctx, content)

    def _spawn(self, coro: Any, name: str) -> None:
        task = asyncio.get_running_loop().create_task(coro, name=name)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def start(self, appid: str, secret: str, ret_coro: bool = False) -> Any:
        if not self._bg_started:
            self._bg_started = True
            self._spawn(self._runtime_loop(), "runtime")
            self._spawn(self._maintenance_loop(), "maintenance")
            self._spawn(self._warmup(), "warmup")
        return await super().start(appid, secret, ret_coro)

    async def shutdown(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        for closer in (self.moe.close, self.rest.close, self.verifier.close, self.service.official.close):
            try:
                await closer()
            except Exception:  # noqa: BLE001
                pass
        try:
            await self.close()
        except Exception:  # noqa: BLE001
            pass

    async def on_ready(self) -> None:
        self.ready = True
        self.ready_at = time.time()
        try:
            self.bot_name = str(getattr(self.robot, "name", "") or "")
        except Exception:  # noqa: BLE001
            self.bot_name = ""
        log.info("READY: %s (v%s)", self.bot_name or "?", __version__)
        self._write_runtime()

    async def on_error(self, event_method: str, *args: Any, **kwargs: Any) -> None:
        self.counters["errors"] += 1
        self.last_error = f"{event_method}: internal error"
        log.exception("event %s failed", event_method)

    async def on_group_add_robot(self, event: Any) -> None:
        log.info("added to group %s", self.store.who(str(getattr(event, "group_openid", "") or "?")))

    async def on_group_del_robot(self, event: Any) -> None:
        log.info("removed from group %s", self.store.who(str(getattr(event, "group_openid", "") or "?")))

    # ------------------------------------------------------------------ messages
    async def on_group_at_message_create(self, message: GroupMessage) -> None:
        if not self.s.allow_group:
            return
        author = getattr(message, "author", None)
        openid = str(getattr(author, "member_openid", "") or "")
        group = str(getattr(message, "group_openid", "") or "")
        await self._process("group", openid, group, str(message.id or ""), str(message.content or ""))

    async def on_c2c_message_create(self, message: C2CMessage) -> None:
        if not self.s.allow_c2c:
            return
        author = getattr(message, "author", None)
        openid = str(getattr(author, "user_openid", "") or "")
        await self._process("c2c", openid, "", str(message.id or ""), str(message.content or ""))

    async def _process(self, scene: str, openid: str, group: str, msg_id: str, content: str) -> None:
        if not openid or not msg_id or (scene == "group" and not group):
            return
        now = time.time()
        if msg_id in self._seen:
            return
        self._seen[msg_id] = now
        while len(self._seen) > SEEN_LIMIT:
            self._seen.popitem(last=False)
        self.counters["messages"] += 1
        self.last_event_at = now

        cmd, args = parse(content)
        key = f"{scene}:{openid}"
        if now - self._last_cmd.get(key, 0.0) < float(self.s.cooldown_seconds):
            self.counters["throttled"] += 1
            return
        self._last_cmd[key] = now
        if len(self._last_cmd) > 20000:
            cutoff = now - 600
            self._last_cmd = {k: v for k, v in self._last_cmd.items() if v > cutoff}
        if (scene == "group" and not self._take_token("g:" + group, GROUP_BUCKET)) or not self._take_token("*", GLOBAL_BUCKET):
            self.counters["throttled"] += 1
            return

        target = Target("group", group) if scene == "group" else Target("c2c", openid)
        t0 = time.monotonic()
        ok = True
        name = cmd or "unknown"
        if self._inflight >= int(self.s.max_concurrency) * 4:
            self.counters["busy"] += 1
            replies = [Reply.text_of("现在查询的人有点多，请稍等一会儿再试～")]
            ok = False
        else:
            self._inflight += 1
            try:
                # 等信号量的时间也算进超时预算：慢查询占满并发时，排队的请求同样会按时收到超时提示
                name, replies = await asyncio.wait_for(
                    self._handle_limited(Ctx(scene, openid, group), content), timeout=float(self.s.query_timeout)
                )
            except asyncio.TimeoutError:
                ok = False
                self.counters["timeouts"] += 1
                replies = [Reply.text_of("查询超时了（数据站响应较慢），请稍后再试")]
            except Exception:  # noqa: BLE001
                ok = False
                self.counters["errors"] += 1
                self.last_error = f"{name}: internal error"
                log.exception("command failed: %s", _log_args(cmd, args))
                replies = [Reply.text_of("出错了，请稍后再试")]
            finally:
                self._inflight -= 1
        ms = int((time.monotonic() - t0) * 1000)
        try:
            self.counters["replies"] += await self.sender.deliver(target, msg_id, replies)
        except Exception:  # noqa: BLE001
            ok = False
            self.counters["send_errors"] += 1
            log.exception("deliver failed")
        try:
            self.store.log_cmd(scene, openid, name, ms, ok)
        except Exception:  # noqa: BLE001
            log.exception("log_cmd failed")
        log.info("%s %s %s -> %s %dms", scene, self.store.who(openid), _log_args(cmd, args), "ok" if ok else "FAIL", ms)

    # ------------------------------------------------------------------ background
    def runtime_snapshot(self) -> dict[str, Any]:
        moe_stats = dict(getattr(self.moe, "stats", {}) or {})
        try:
            verify = self.verifier.status()
        except Exception:  # noqa: BLE001
            verify = {}
        try:
            official = self.service.official_status()
        except Exception:  # noqa: BLE001
            official = {}
        commands = {k[4:]: v for k, v in self.service.counters.items() if k.startswith("cmd:")}
        db = self.service._db  # noqa: SLF001 - 只读状态
        return {
            "pid": os.getpid(),
            "version": __version__,
            "started_at": self.started_at,
            "ready": self.ready,
            "ready_at": self.ready_at,
            "bot_name": self.bot_name,
            "last_event_at": self.last_event_at,
            "last_error": self.last_error[:200],
            "counters": dict(self.counters),
            "commands": commands,
            "images": int(self.service.counters.get("images", 0)),
            "inflight": self._inflight,
            "songs": len(db) if db else 0,
            "moe": {k: v for k, v in moe_stats.items() if isinstance(v, (int, float, str))},
            "verify": verify,
            "official": official,
            "ts": time.time(),
        }

    def _write_runtime(self) -> None:
        try:
            write_json_atomic(RUNTIME_PATH, self.runtime_snapshot())
        except Exception:  # noqa: BLE001
            log.debug("runtime write failed", exc_info=True)

    async def _runtime_loop(self) -> None:
        while True:
            self._write_runtime()
            await asyncio.sleep(RUNTIME_INTERVAL)

    async def _maintenance_loop(self) -> None:
        while True:
            await asyncio.sleep(MAINTENANCE_INTERVAL)
            try:
                self.verifier.cleanup()
                await asyncio.to_thread(self.store.prune)
            except Exception:  # noqa: BLE001
                log.exception("maintenance failed")

    async def _warmup(self) -> None:
        try:
            db = await self.service.songdb()
            names = sorted({c.song.cover for c in db.rated_charts() if c.song.cover})
            n = await self.moe.warm_covers(names, delay=0.6)
            log.info("cover warmup done: %d downloaded", n)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.warning("warmup failed", exc_info=True)


def build_components(settings: Settings, *, db_path=DB_PATH) -> tuple[Store, MoeClient, Verifier, Service]:
    store = Store(db_path)
    moe = MoeClient(settings, store)
    verifier = Verifier(settings, store)
    service = Service(settings, store, moe, verifier)
    return store, moe, verifier, service


def run_bot(settings: Settings) -> None:
    asyncio.set_event_loop(asyncio.new_event_loop())
    store, moe, verifier, service = build_components(settings)
    rest = QQRest(settings.appid, settings.secret, api_base=settings.api_base, upload_mode=settings.upload_mode)
    client = MuseDashBot(
        settings, service=service, sender=Sender(rest), rest=rest, store=store, moe=moe, verifier=verifier,
    )
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    PID_PATH.write_text(str(os.getpid()), encoding="ascii")
    log.info("starting MuseDash bot v%s (%s)", __version__, settings.masked())
    try:
        client.run(appid=settings.appid, secret=settings.secret)
    finally:
        loop = client.loop
        if not loop.is_closed():
            try:
                loop.run_until_complete(client.shutdown())
            except Exception:  # noqa: BLE001
                pass
        try:
            store.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            if PID_PATH.read_text(encoding="ascii").strip() == str(os.getpid()):
                PID_PATH.unlink()
        except OSError:
            pass
