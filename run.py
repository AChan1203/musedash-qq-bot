#!/usr/bin/env python
"""Muse Dash 查分 bot 入口。

  python run.py                      运行 bot（平时由 supervisor.py 拉起并守护）
  python run.py --check              检查凭据、机器人信息与网关（不收发消息）
  python run.py --test "b30 Atriiy"  离线执行指令（可重复 --test），图片写入 out/
        --group                      以群聊身份执行
        --mock-verify                验证码走本地模拟通道，可在后续指令里用 {code} 引用
  python run.py --selfcheck          用一组默认指令做离线自检
  python run.py --claim-token        显示管理员认领码（首次部署用）
"""

from __future__ import annotations

import argparse
import asyncio
import ctypes
import logging
import os
import re
import sys
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

ROOT = Path(__file__).resolve().parent
os.chdir(ROOT)
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

log = logging.getLogger("mdbot.run")


def setup_stdio() -> None:
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name)
        if stream is None:  # pythonw
            setattr(sys, name, open(os.devnull, "w", encoding="utf-8"))
            continue
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


def setup_logging(settings, *, console: bool, verbose: bool = False) -> None:
    from mdbot.config import PROJECT_ROOT

    root = logging.getLogger()
    for handler in list(root.handlers):
        root.removeHandler(handler)
    level = logging.DEBUG if verbose else getattr(logging, str(settings.log_level).upper(), logging.INFO)
    root.setLevel(level)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    log_path = Path(settings.log_file)
    if not log_path.is_absolute():
        log_path = PROJECT_ROOT / log_path
    log_path.parent.mkdir(parents=True, exist_ok=True)
    fh = RotatingFileHandler(log_path, maxBytes=8 * 1024 * 1024, backupCount=3, encoding="utf-8")
    fh.setFormatter(fmt)
    root.addHandler(fh)
    if console:
        sh = logging.StreamHandler(sys.stderr)
        sh.setFormatter(fmt)
        root.addHandler(sh)
    for noisy in ("aiohttp.access", "PIL", "asyncio", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def single_instance(name: str) -> object | None:
    """Windows 具名互斥量；已有实例时返回 None。"""
    if os.name != "nt":
        return object()
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    handle = kernel32.CreateMutexW(None, False, name)
    err = ctypes.get_last_error()
    if not handle:
        # 拿不到互斥量就无法保证单实例：宁可拒绝启动，也不要两个实例同时连网关（重复回复、互相顶号）
        sys.stderr.write(f"CreateMutexW failed ({err}); refusing to start\n")
        return None
    if err == 183:  # ERROR_ALREADY_EXISTS
        kernel32.CloseHandle(ctypes.c_void_p(handle))
        return None
    return handle


class MockProvider:
    """测试用验证码通道：不真正发送，只把验证码打印出来。"""

    configured = True

    def __init__(self) -> None:
        self.last_code = ""

    async def send(self, session, target: str, code: str, minutes: int) -> None:  # noqa: ANN001
        self.last_code = code
        print(f"[mock] 验证码 {code}（{minutes} 分钟）已“发送”")


async def do_check(settings) -> int:
    from mdbot.qq_rest import QQRest

    if not settings.appid or not settings.secret:
        print("✗ 缺少 appid / secret（config.json 或环境变量 MDBOT_APPID / MDBOT_SECRET）")
        return 2
    print(f"配置：{settings.source}  {settings.masked()}  {'沙箱' if settings.sandbox else '正式环境'}")
    rest = QQRest(settings.appid, settings.secret, api_base=settings.api_base)
    try:
        await rest.tokens.get(force=True)
        print("✓ access token 获取成功")
        me = await rest.bot_info()
        print(f"✓ 机器人：{me.get('username')}（id {me.get('id')}）")
        gw = await rest.request("GET", "/gateway")
        ok = isinstance(gw, dict) and str(gw.get("url", "")).startswith("wss://")
        print("✓ 网关可用" if ok else f"✗ 网关返回异常：{str(gw)[:200]}")
        return 0 if ok else 1
    except Exception as exc:  # noqa: BLE001
        print(f"✗ 检查失败：{type(exc).__name__}: {str(exc)[:300]}")
        return 1
    finally:
        await rest.close()


async def do_test(settings, commands: list[str], *, group: bool, openid: str, mock_verify: bool) -> int:
    from mdbot import commands as cmds
    from mdbot.app import build_components
    from mdbot.config import DATA_DIR, PROJECT_ROOT
    from mdbot.verify import Verifier

    out_dir = PROJECT_ROOT / "out"
    out_dir.mkdir(exist_ok=True)
    store, moe, verifier, service = build_components(settings, db_path=DATA_DIR / "test.db")
    service.admin_writer = lambda _openid: None  # 测试不改动正式 config.json
    mock = None
    if mock_verify:
        mock = MockProvider()
        await verifier.close()
        verifier = Verifier(settings, store, providers={"sms": mock, "email": mock})
        service.verifier = verifier
    ctx = cmds.Ctx("group" if group else "test", openid, "local-test-group" if group else "")
    rc = 0
    try:
        for i, text in enumerate(commands, 1):
            if mock is not None:
                text = text.replace("{code}", mock.last_code or "000000")
            t0 = time.monotonic()
            try:
                name, replies = await asyncio.wait_for(service.handle(ctx, text), timeout=settings.query_timeout)
            except Exception as exc:  # noqa: BLE001
                log.exception("test command failed")
                print(f"── [{i}] {text!r} 出错：{type(exc).__name__}: {exc}")
                rc = 1
                continue
            ms = int((time.monotonic() - t0) * 1000)
            print(f"── [{i}] {text!r} → {name}（{ms} ms）")
            for j, reply in enumerate(replies, 1):
                if reply.kind == "text":
                    print(reply.text)
                else:
                    slug = re.sub(r"[^0-9A-Za-z]+", "-", name).strip("-") or "img"
                    path = out_dir / f"{i:02d}-{j:02d}-{slug}.jpg"
                    path.write_bytes(reply.data or b"")
                    print(f"[图片] {path}（{len(reply.data or b'') // 1024} KB）")
    finally:
        await moe.close()
        await verifier.close()
        await service.official.close()
        store.close()
    return rc


def do_claim_token() -> int:
    from mdbot.config import ensure_claim_token, load_settings

    token = ensure_claim_token()
    s = load_settings()
    if s.admins and not token:
        print(f"已有 {len(s.admins)} 位管理员，无需认领。")
    elif token:
        print(f"管理员认领码：{token}\n私聊机器人发送「admin claim {token}」即可认领（只能使用一次）。")
    else:
        print("config.json 不存在或为空，请先填写 appid / secret。")
    return 0


def main(argv: list[str] | None = None) -> int:
    setup_stdio()
    parser = argparse.ArgumentParser(description="Muse Dash 查分 QQ 机器人")
    parser.add_argument("--check", action="store_true", help="检查凭据与网关")
    parser.add_argument("--test", action="append", metavar="CMD", help="离线执行一条指令，可重复")
    parser.add_argument("--group", action="store_true", help="--test 时以群聊身份执行")
    parser.add_argument("--openid", default="local-test", help="--test 时使用的用户标识")
    parser.add_argument("--mock-verify", action="store_true", help="--test 时使用模拟验证码通道")
    parser.add_argument("--selfcheck", action="store_true", help="离线自检")
    parser.add_argument("--claim-token", action="store_true", help="显示管理员认领码")
    parser.add_argument("--verbose", action="store_true", help="输出调试日志")
    args = parser.parse_args(argv)

    from mdbot.config import ensure_claim_token, load_settings

    settings = load_settings()
    interactive = bool(args.check or args.test or args.selfcheck or args.claim_token)
    console = interactive or bool(getattr(sys.stderr, "isatty", lambda: False)())
    setup_logging(settings, console=console and args.verbose, verbose=args.verbose)

    if args.claim_token:
        return do_claim_token()
    if args.check:
        return asyncio.run(do_check(settings))
    if args.test or args.selfcheck:
        commands = args.test or [
            "帮助", "绑定 Atriiy", "b30", "rl", "趋势", "成绩 大触 2", "推分", "查歌 Brain Power", "随机 11", "更新",
        ]
        return asyncio.run(do_test(
            settings, commands, group=args.group, openid=args.openid, mock_verify=args.mock_verify,
        ))

    # ---- 正式运行
    if not settings.appid or not settings.secret:
        log.error("缺少 appid / secret，无法启动")
        return 2
    guard = single_instance(f"Local\\musedash-bot-{settings.appid}")
    if guard is None:
        log.error("已有一个相同 AppID 的 bot 实例在运行，本次启动取消")
        return 3
    if ensure_claim_token():
        log.warning("尚未设置管理员：私聊机器人发送「admin claim 认领码」认领，认领码见 config.json 的 admin_claim_token")
    settings = load_settings()
    from mdbot.app import run_bot  # botpy 在 import 时会改日志配置，必须放在 setup_logging 之后

    try:
        run_bot(settings)
    except KeyboardInterrupt:
        return 0
    except Exception:  # noqa: BLE001
        log.exception("bot 异常退出")
        return 1
    log.warning("bot 主循环已结束")
    return 0


if __name__ == "__main__":
    sys.exit(main())
