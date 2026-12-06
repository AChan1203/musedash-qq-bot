#!/usr/bin/env python
"""MuseDash bot 守护进程 + 本地状态接口（只监听 127.0.0.1）。

  pythonw supervisor.py      后台运行（start-bot.ps1 / 管理面板 watch-panel 调用）

职责：
  * 拉起 `python run.py`（无窗口），崩溃后指数退避重启，卡死（心跳超时）时强制重启；
  * 子进程放进 Job Object（KILL_ON_JOB_CLOSE），守护进程退出时 bot 一并退出，不留孤儿；
  * 提供给后台管理面板的状态/控制接口：
        GET  /health                 存活探测
        GET  /api/status             运行状态 + 统计
        GET  /api/logs?src=bot&n=200 最近日志（已脱敏）
        POST /api/start|stop|restart 控制 bot
    浏览器请求必须带 `X-MD-Bridge: 1`，Origin 必须在 config.json 的 panel_origins 中，
    Host 必须是 127.0.0.1/localhost（防 DNS 重绑定）。
"""

from __future__ import annotations

import ctypes
import json
import logging
import os
import re
import socket
import subprocess
import sys
import threading
import time
from ctypes import wintypes
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parent
os.chdir(ROOT)
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mdbot import __version__  # noqa: E402
from mdbot.config import DATA_DIR, DB_PATH, PROJECT_ROOT, RUNTIME_PATH, load_settings  # noqa: E402
from mdbot.store import day_start, open_readonly  # noqa: E402

LOG_DIR = PROJECT_ROOT / "logs"
BOT_PID_PATH = DATA_DIR / "bot.pid"
SUP_PID_PATH = DATA_DIR / "supervisor.pid"
CREATE_NO_WINDOW = 0x08000000
HEARTBEAT_STALE = 150.0  # runtime.json 超过这么久没刷新视为卡死
CONTROL_INTERVAL = 10.0
MAX_BODY = 1024

log = logging.getLogger("mdbot.supervisor")

# ---------------------------------------------------------------------- Win32 helpers
_k32 = ctypes.WinDLL("kernel32", use_last_error=True) if os.name == "nt" else None
if _k32 is not None:
    _k32.CreateJobObjectW.restype = wintypes.HANDLE
    _k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    _k32.SetInformationJobObject.restype = wintypes.BOOL
    _k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    _k32.AssignProcessToJobObject.restype = wintypes.BOOL
    _k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _k32.OpenProcess.restype = wintypes.HANDLE
    _k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]
    _k32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _k32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    _k32.CreateMutexW.restype = wintypes.HANDLE
    _k32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    _k32.OpenMutexW.restype = wintypes.HANDLE
    _k32.OpenMutexW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    _k32.GetProcessTimes.restype = wintypes.BOOL
    _k32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [(name, ctypes.c_ulonglong) for name in (
        "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
        "ReadTransferCount", "WriteTransferCount", "OtherTransferCount",
    )]


class _BASIC_LIMIT(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _EXTENDED_LIMIT(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _BASIC_LIMIT),
        ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class KillOnCloseJob:
    def __init__(self) -> None:
        self.handle = None
        if _k32 is None:
            return
        handle = _k32.CreateJobObjectW(None, None)
        if not handle:
            log.warning("CreateJobObject failed: %s", ctypes.get_last_error())
            return
        info = _EXTENDED_LIMIT()
        info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not _k32.SetInformationJobObject(handle, 9, ctypes.byref(info), ctypes.sizeof(info)):
            log.warning("SetInformationJobObject failed: %s", ctypes.get_last_error())
        self.handle = handle

    def assign(self, pid: int) -> bool:
        if not self.handle:
            return False
        hproc = _k32.OpenProcess(0x0100 | 0x0001, False, pid)  # SET_QUOTA | TERMINATE
        if not hproc:
            return False
        try:
            return bool(_k32.AssignProcessToJobObject(self.handle, hproc))
        finally:
            _k32.CloseHandle(hproc)


def process_image(pid: int) -> str:
    if _k32 is None or pid <= 0:
        return ""
    hproc = _k32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
    if not hproc:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(len(buf))
        if _k32.QueryFullProcessImageNameW(hproc, 0, buf, ctypes.byref(size)):
            return buf.value
        return ""
    finally:
        _k32.CloseHandle(hproc)


def process_created_at(pid: int) -> float | None:
    """进程创建时间（Unix 秒）；取不到返回 None。"""
    if _k32 is None or pid <= 0:
        return None
    hproc = _k32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
    if not hproc:
        return None
    try:
        times = [wintypes.FILETIME() for _ in range(4)]
        if not _k32.GetProcessTimes(hproc, *(ctypes.byref(t) for t in times)):
            return None
        ticks = (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
        return (ticks - 116444736000000000) / 1e7
    finally:
        _k32.CloseHandle(hproc)


def terminate_pid(pid: int) -> bool:
    if _k32 is None:
        return False
    hproc = _k32.OpenProcess(0x0001, False, pid)
    if not hproc:
        return False
    try:
        return bool(_k32.TerminateProcess(hproc, 1))
    finally:
        _k32.CloseHandle(hproc)


def mutex_exists(name: str) -> bool:
    if _k32 is None:
        return False
    handle = _k32.OpenMutexW(0x00100000, False, name)  # SYNCHRONIZE
    if handle:
        _k32.CloseHandle(handle)
        return True
    return False


def acquire_mutex(name: str) -> Any:
    if _k32 is None:
        return object()
    handle = _k32.CreateMutexW(None, False, name)
    err = ctypes.get_last_error()
    if not handle:
        # 拿不到互斥量就无法保证单实例，宁可拒绝启动（fail closed）
        log.error("CreateMutexW(%s) failed: %s", name, err)
        return None
    if err == 183:  # ERROR_ALREADY_EXISTS
        _k32.CloseHandle(handle)
        return None
    return handle


def child_python() -> tuple[str, dict[str, str]]:
    """返回启动 bot 的解释器与环境变量。

    venv 下的 Scripts\\python.exe 只是转发器，会再起一个真正的解释器子进程；这里参照
    multiprocessing 的做法直接启动基础解释器并设置 __PYVENV_LAUNCHER__，pid 才准确、
    Job Object 才能覆盖到真正的 bot 进程。
    """
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env.pop("PYTHONPATH", None)
    venv_python = PROJECT_ROOT / ".venv" / "Scripts" / "python.exe"
    base = Path(getattr(sys, "_base_executable", "") or sys.executable)
    base_console = base.with_name("python.exe")
    if venv_python.exists() and base_console.exists() and os.name == "nt":
        env["__PYVENV_LAUNCHER__"] = str(venv_python)
        return str(base_console), env
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe" and exe.with_name("python.exe").exists():
        exe = exe.with_name("python.exe")
    return str(exe), env


# ---------------------------------------------------------------------- child management
class BotProcess:
    def __init__(self, appid: str) -> None:
        self.appid = appid
        self.lock = threading.RLock()
        self.job = KillOnCloseJob()
        self.proc: subprocess.Popen[bytes] | None = None
        self.desired = True
        self.state = "starting"
        self.started_at: float | None = None
        self.restarts = 0
        self.backoff = 0.0
        self.next_start_at = 0.0
        self.last_exit_code: int | None = None
        self.last_exit_at: float | None = None
        self.last_reason = ""
        self.last_heartbeat = 0.0  # 最近一次读到的、属于当前 bot 实例的 runtime.json 时间戳
        self._stderr = None

    @property
    def pid(self) -> int | None:
        return self.proc.pid if self.proc is not None and self.proc.poll() is None else None

    def kill_orphan(self) -> None:
        """清理上一个守护进程遗留的 bot（正常情况下 Job Object 已处理）。"""
        if not mutex_exists(f"Local\\musedash-bot-{self.appid}"):
            return
        try:
            pid = int(BOT_PID_PATH.read_text(encoding="ascii").strip())
            pid_written = BOT_PID_PATH.stat().st_mtime
        except (OSError, ValueError):
            return
        image = process_image(pid).lower()
        expected = child_python()[0].lower()
        created = process_created_at(pid)
        # PID 可能已被同一解释器的其它进程复用：除镜像一致外，还要求进程创建时间与
        # bot.pid 的写入时间吻合（bot 启动后几秒内写入一次）。
        if (image and image == expected and created is not None
                and created <= pid_written + 2 and pid_written - created < 600):
            log.warning("terminating orphan bot pid=%s", pid)
            terminate_pid(pid)
            time.sleep(1.5)
        else:
            log.info("bot.pid=%s is not an orphan bot (image/creation time mismatch); skip", pid)

    def start(self, reason: str = "") -> bool:
        with self.lock:
            self.desired = True
            if self.pid is not None:
                return False
            self.kill_orphan()
            LOG_DIR.mkdir(parents=True, exist_ok=True)
            err_path = LOG_DIR / "child-stderr.log"
            try:
                if err_path.exists() and err_path.stat().st_size > 1024 * 1024:
                    os.replace(err_path, err_path.with_suffix(".log.1"))
            except OSError:
                pass
            if self._stderr is not None:
                self._stderr.close()
                self._stderr = None
            exe, env = child_python()
            try:
                self._stderr = open(err_path, "ab")
                self.proc = subprocess.Popen(
                    [exe, str(PROJECT_ROOT / "run.py")],
                    cwd=str(PROJECT_ROOT),
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=self._stderr,
                    creationflags=CREATE_NO_WINDOW,
                    close_fds=True,
                )
            except OSError as exc:
                # 解释器缺失/被锁等：进入退避而不是把异常抛给监控循环或面板请求
                self.proc = None
                self.backoff = min(max(self.backoff * 2, 5.0), 300.0)
                self.next_start_at = time.time() + self.backoff
                self.state = "backoff"
                self.last_reason = f"spawn failed: {type(exc).__name__}"
                log.error("failed to spawn bot (%s); retry in %.0fs", exc, self.backoff)
                return False
            if not self.job.assign(self.proc.pid):
                log.warning("could not assign bot pid=%s to job object", self.proc.pid)
            self.started_at = time.time()
            self.last_heartbeat = self.started_at  # 启动宽限：从启动时刻开始计算心跳超时
            self.state = "running"
            self.last_reason = reason
            log.info("bot started pid=%s (%s)", self.proc.pid, reason or "start")
            return True

    def stop(self, reason: str = "") -> bool:
        with self.lock:
            self.desired = False
            stopped = self._terminate()
            self.state = "stopped"
            self.last_reason = reason
            log.info("bot stopped (%s)", reason or "stop")
            return stopped

    def restart(self, reason: str = "") -> None:
        with self.lock:
            self._terminate()
            self.backoff = 0.0
            self.start(reason or "restart")

    def _terminate(self) -> bool:
        proc = self.proc
        if proc is None or proc.poll() is not None:
            return False
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        self.last_exit_code = proc.returncode
        self.last_exit_at = time.time()
        return True

    def tick(self) -> None:
        with self.lock:
            now = time.time()
            proc = self.proc
            if proc is not None and proc.poll() is not None:
                code = proc.returncode
                uptime = now - (self.started_at or now)
                self.proc = None
                self.last_exit_code = code
                self.last_exit_at = now
                if self.desired:
                    self.restarts += 1
                    self.backoff = 5.0 if uptime > 600 else min(max(self.backoff * 2, 5.0), 300.0)
                    if code in (2,):  # 配置缺失：没必要频繁重试
                        self.backoff = 300.0
                    self.next_start_at = now + self.backoff
                    self.state = "backoff"
                    log.warning("bot exited code=%s after %.0fs; restart in %.0fs", code, uptime, self.backoff)
                else:
                    self.state = "stopped"
            if self.desired and self.proc is None and now >= self.next_start_at:
                self.start("auto-restart" if self.restarts else "start")
                return
            if self.proc is not None and self.started_at:
                # 只在“连续 HEARTBEAT_STALE 秒都没有新心跳”时重启：单次读失败（文件正被替换、
                # 面板同时在读）不会再触发误重启。
                rt = read_runtime()
                if runtime_is_current(rt, self.started_at, HEARTBEAT_STALE):
                    self.last_heartbeat = max(self.last_heartbeat, float(rt.get("ts") or 0))
                silent = now - max(self.last_heartbeat, self.started_at)
                if silent > HEARTBEAT_STALE:
                    log.error("bot heartbeat stale for %.0fs; restarting pid=%s", silent, self.proc.pid)
                    self.restarts += 1
                    self.restart("watchdog")

    def describe(self) -> dict[str, Any]:
        with self.lock:
            pid = self.pid
            return {
                "state": self.state if pid is not None or self.state != "running" else "exited",
                "desired": "running" if self.desired else "stopped",
                "pid": pid,
                "started_at": self.started_at if pid is not None else None,
                "restarts": self.restarts,
                "next_start_at": self.next_start_at if self.state == "backoff" else None,
                "last_exit_code": self.last_exit_code,
                "last_exit_at": self.last_exit_at,
                "last_reason": self.last_reason,
            }

    def shutdown(self) -> None:
        with self.lock:
            self.desired = False
            self._terminate()
            if self._stderr is not None:
                self._stderr.close()
                self._stderr = None


# ---------------------------------------------------------------------- status data
def read_runtime(retries: int = 4) -> dict[str, Any]:
    # bot 每 10 秒用 os.replace 原子替换 runtime.json。Windows 上恰好在替换瞬间打开目标文件
    # 会得到 PermissionError（delete-pending），所以这里短暂重试；文件不存在则直接返回。
    for attempt in range(retries):
        try:
            data = json.loads(RUNTIME_PATH.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except FileNotFoundError:
            return {}
        except (OSError, ValueError):
            if attempt + 1 < retries:
                time.sleep(0.05)
    return {}


def runtime_is_current(rt: dict[str, Any], child_started_at: float | None, max_age: float) -> bool:
    """runtime.json 是否由当前这个 bot 实例写出、且足够新。"""
    if not rt or not child_started_at:
        return False
    try:
        return float(rt.get("started_at") or 0) >= child_started_at - 2 and time.time() - float(rt.get("ts") or 0) < max_age
    except (TypeError, ValueError):
        return False


_stats_cache: dict[str, Any] = {"ts": 0.0, "data": {}}
_stats_lock = threading.Lock()


def db_stats() -> dict[str, Any]:
    with _stats_lock:
        if time.time() - _stats_cache["ts"] < 5:
            return _stats_cache["data"]
        data: dict[str, Any] = {}
        conn = None
        try:
            conn = open_readonly(DB_PATH)
            if conn is not None:
                today = day_start()
                week = time.time() - 7 * 86400

                def one(sql: str, params: tuple[Any, ...] = ()) -> Any:
                    row = conn.execute(sql, params).fetchone()
                    return row[0] if row else 0

                data = {
                    "bindings": one("SELECT COUNT(*) FROM bindings"),
                    "players": one("SELECT COUNT(DISTINCT player_id) FROM bindings"),
                    "phone_bound": one("SELECT COUNT(*) FROM bindings WHERE phone_hash<>''"),
                    "snapshots": one("SELECT COUNT(*) FROM snapshots"),
                    "cached_players": one("SELECT COUNT(*) FROM players"),
                    "cmds_today": one("SELECT COUNT(*) FROM cmd_log WHERE ts>=?", (today,)),
                    "users_today": one("SELECT COUNT(DISTINCT who) FROM cmd_log WHERE ts>=?", (today,)),
                    "errors_today": one("SELECT COUNT(*) FROM cmd_log WHERE ts>=? AND ok=0", (today,)),
                    "avg_ms_today": int(one("SELECT COALESCE(AVG(ms),0) FROM cmd_log WHERE ts>=? AND ok=1", (today,)) or 0),
                    "cmds_total": one("SELECT COUNT(*) FROM cmd_log"),
                    "verify_today": one("SELECT COUNT(*) FROM verify_events WHERE ts>=?", (today,)),
                    "top_week": [
                        {"cmd": r[0], "count": r[1]}
                        for r in conn.execute(
                            "SELECT cmd, COUNT(*) c FROM cmd_log WHERE ts>=? GROUP BY cmd ORDER BY c DESC LIMIT 10", (week,)
                        ).fetchall()
                    ],
                    "recent": [
                        {"ts": r[0], "scene": r[1], "cmd": r[2], "ms": r[3], "ok": bool(r[4])}
                        for r in conn.execute(
                            "SELECT ts, scene, cmd, ms, ok FROM cmd_log ORDER BY id DESC LIMIT 15"
                        ).fetchall()
                    ],
                }
        except Exception as exc:  # noqa: BLE001
            data = {"error": type(exc).__name__}
        finally:
            if conn is not None:
                conn.close()
        _stats_cache.update(ts=time.time(), data=data)
        return data


_PHONE_RE = re.compile(r"(?<!\d)(1[3-9]\d)\d{4}(\d{4})(?!\d)")
# 带分隔符的手机号（138 1234 5678 / 138-1234-5678 / 138.1234.5678 等）
_SEP_PHONE_RE = re.compile(r"(?<!\d)(1[3-9]\d)(?:[\s\-－.．()（）]{0,3}\d){4}((?:[\s\-－.．()（）]{0,3}\d){4})(?!\d)")
_EMAIL_RE = re.compile(r"([A-Za-z0-9._%+-]{1,2})[A-Za-z0-9._%+-]*@([A-Za-z0-9.-]+\.[A-Za-z]{2,})")
_SECRET_RE = re.compile(r"(?i)(secret[\w-]*|token[\w-]*|password|passwd|authorization|api[_-]?key)([\"'=:\s]+)(?:(?:bearer|basic|qqbot)\s+)?[^\s,\"'}&]{4,}")
# 没带字段名、单独出现的鉴权头值（Bearer xxx / QQBot xxx）
_AUTH_SCHEME_RE = re.compile(r"(?i)\b(bearer|qqbot)\s+[A-Za-z0-9._~+/=-]{8,}")


def redact_line(line: str) -> str:
    line = _PHONE_RE.sub(r"\1****\2", line)
    line = _SEP_PHONE_RE.sub(lambda m: m.group(1) + "****" + re.sub(r"\D", "", m.group(2)), line)
    line = _EMAIL_RE.sub(r"\1***@\2", line)
    line = _SECRET_RE.sub(r"\1\2***", line)
    line = _AUTH_SCHEME_RE.sub(r"\1 ***", line)
    # 日志尾巴会显示在管理面板里：尖括号换成形近字符，面板就算误用 innerHTML 也不会被注入
    line = line.replace("<", "‹").replace(">", "›")
    return line[:600]


LOG_SOURCES = {"bot": "bot.log", "supervisor": "supervisor.log", "stderr": "child-stderr.log"}


def tail_log(src: str, n: int) -> list[str]:
    name = LOG_SOURCES.get(src)
    if not name:
        return []
    path = LOG_DIR / name
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - 96 * 1024))
            blob = fh.read()
    except OSError:
        return []
    lines = blob.decode("utf-8", errors="replace").splitlines()[-n:]
    return [redact_line(line) for line in lines]


# ---------------------------------------------------------------------- HTTP API
class StatusServer(ThreadingHTTPServer):
    allow_reuse_address = False
    daemon_threads = True

    def server_bind(self) -> None:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


class Api:
    def __init__(self, bot: BotProcess, settings: Any) -> None:
        self.bot = bot
        self.settings = settings
        self.started_at = time.time()
        self.port = int(settings.status_port)
        self.allowed_hosts = {f"127.0.0.1:{self.port}", f"localhost:{self.port}"}
        self.allowed_origins = {o.rstrip("/") for o in settings.panel_origins}
        self.last_control = 0.0
        self.control_lock = threading.Lock()

    def status(self) -> dict[str, Any]:
        rt = read_runtime()
        child = self.bot.describe()
        now = time.time()
        fresh = child.get("pid") is not None and runtime_is_current(rt, child.get("started_at"), 40)
        s = load_settings()  # 每次重读：认领口令/管理员会在运行中变化（bot 写回 config.json）
        verify = rt.get("verify") if isinstance(rt.get("verify"), dict) else {}
        return {
            "ok": True,
            "service": "musedash-bot",
            "version": __version__,
            "online": bool(fresh and rt.get("ready") and child.get("pid")),
            "supervisor": {"pid": os.getpid(), "started_at": self.started_at, "port": self.port},
            "bot": child,
            "runtime": {k: rt.get(k) for k in (
                "ready", "ready_at", "bot_name", "last_event_at", "last_error", "counters", "commands",
                "images", "inflight", "songs", "moe", "ts",
            )} if fresh else None,
            "config": {
                "appid": s.appid,
                "sandbox": s.sandbox,
                "allow_group": s.allow_group,
                "allow_c2c": s.allow_c2c,
                "admins": len(s.admins),
                "claim_pending": bool(s.admin_claim_token) and not s.admins,
                "sms": bool(verify.get("sms")),
                "email": bool(verify.get("email")),
                "cooldown_seconds": s.cooldown_seconds,
                "update_cooldown_seconds": s.update_cooldown_seconds,
            },
            "stats": db_stats(),
            "ts": now,
        }

    def control(self, action: str) -> tuple[int, dict[str, Any]]:
        with self.control_lock:
            now = time.time()
            if now - self.last_control < CONTROL_INTERVAL:
                return 429, {"ok": False, "error": "操作太频繁，请稍后再试"}
            self.last_control = now
        if action == "start":
            self.bot.start("panel")
        elif action == "stop":
            self.bot.stop("panel")
        elif action == "restart":
            self.bot.restart("panel")
        else:
            return 404, {"ok": False, "error": "unknown action"}
        log.info("control action: %s", action)
        return 200, {"ok": True, "action": action, "bot": self.bot.describe()}


def make_handler(api: Api) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "musedash-bot"
        sys_version = ""
        # HTTP/1.0：每个连接只处理一个请求。若保持长连接，被拒绝请求里未读取的 body
        # 会被当成同一连接上的“下一个请求”解析，从而绕过 Host/Origin/X-MD-Bridge 检查。
        protocol_version = "HTTP/1.0"
        # 套接字读写超时：连上来却迟迟不发完请求头 / body 的连接（slowloris）10 秒后断开，
        # 不会无限期占住处理线程（ThreadingHTTPServer 每个连接一个线程）。
        timeout = 10

        def log_message(self, fmt: str, *args: Any) -> None:  # 不记录访问日志
            return

        # -------------------------------------------------- helpers
        def _origin(self) -> str | None:
            origin = self.headers.get("Origin")
            return origin.rstrip("/") if origin is not None else None

        _SINGLE_HEADERS = ("Host", "Origin", "Content-Length", "Transfer-Encoding", "X-MD-Bridge")

        def _dup_headers(self) -> bool:
            # RFC 7230 §5.4 / §3.3.2：重复的 Host、Content-Length 等直接拒绝，
            # 避免“校验第一个、使用另一个”的解析歧义（浏览器不会发出这种请求）。
            return any(len(self.headers.get_all(h) or []) > 1 for h in self._SINGLE_HEADERS)

        def _send(self, code: int, body: dict[str, Any] | None, *, extra: dict[str, str] | None = None) -> None:
            payload = b"" if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
            if code >= 400 or self.command == "OPTIONS":
                self.close_connection = True
            self.send_response(code)
            if self.close_connection:
                self.send_header("Connection", "close")
            origin = self._origin()
            if origin and origin in api.allowed_origins:
                self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            if body is not None:
                self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if payload and self.command != "HEAD":
                self.wfile.write(payload)

        def _guard(self, *, need_bridge: bool) -> bool:
            # 先校验并读完 body，再做身份检查；任何拒绝都会关闭连接（见 _send）。
            if self._dup_headers():
                self._send(400, {"ok": False, "error": "duplicate header"})
                return False
            raw_len = (self.headers.get("Content-Length") or "0").strip()
            # isascii：'²' 之类的 Unicode 数字 isdigit() 为真但 int() 会抛异常；长度限制挡掉超长数字串
            length = int(raw_len) if raw_len.isascii() and raw_len.isdigit() and len(raw_len) <= 12 else -1
            if length < 0 or length > MAX_BODY or self.headers.get("Transfer-Encoding"):
                self._send(413, {"ok": False, "error": "bad or too large body"})
                return False
            if length:
                self.rfile.read(length)
            if self.headers.get("Host", "") not in api.allowed_hosts:
                self._send(403, {"ok": False, "error": "forbidden host"})
                return False
            origin = self._origin()
            if origin is not None and origin not in api.allowed_origins:
                self._send(403, {"ok": False, "error": "forbidden origin"})
                return False
            if need_bridge and self.headers.get("X-MD-Bridge") != "1":
                self._send(403, {"ok": False, "error": "missing header"})
                return False
            return True

        # -------------------------------------------------- verbs
        def do_OPTIONS(self) -> None:  # noqa: N802
            origin = self._origin()
            method = (self.headers.get("Access-Control-Request-Method") or "").upper()
            if (
                self._dup_headers()
                or self.headers.get("Host", "") not in api.allowed_hosts
                or origin is None
                or origin not in api.allowed_origins
                or method not in {"GET", "POST"}
            ):
                self._send(403, None)
                return
            self._send(204, None, extra={
                "Access-Control-Allow-Methods": "GET, POST",
                "Access-Control-Allow-Headers": "X-MD-Bridge, Content-Type",
                "Access-Control-Max-Age": "600",
            })

        def do_GET(self) -> None:  # noqa: N802
            url = urlsplit(self.path)
            if url.path == "/health":
                if self._guard(need_bridge=False):
                    self._send(200, {"ok": True, "service": "musedash-bot", "online": api.status()["online"]})
                return
            if not self._guard(need_bridge=True):
                return
            if url.path == "/api/status":
                self._send(200, api.status())
            elif url.path == "/api/logs":
                qs = parse_qs(url.query)
                src = (qs.get("src") or ["bot"])[0]
                try:
                    n = max(1, min(400, int((qs.get("n") or ["200"])[0])))
                except ValueError:
                    n = 200
                if src not in LOG_SOURCES:
                    self._send(400, {"ok": False, "error": "unknown source"})
                    return
                self._send(200, {"ok": True, "src": src, "lines": tail_log(src, n)})
            else:
                self._send(404, {"ok": False, "error": "not found"})

        def do_HEAD(self) -> None:  # noqa: N802
            self._send(405, None)

        def do_POST(self) -> None:  # noqa: N802
            if not self._guard(need_bridge=True):
                return
            url = urlsplit(self.path)
            match = re.fullmatch(r"/api/(start|stop|restart)", url.path)
            if not match:
                self._send(404, {"ok": False, "error": "not found"})
                return
            code, body = api.control(match.group(1))
            self._send(code, body)

        def do_PUT(self) -> None:  # noqa: N802
            self._send(405, {"ok": False, "error": "method not allowed"})

        do_DELETE = do_PATCH = do_PUT

    return Handler


# ---------------------------------------------------------------------- main
def setup_logging() -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    root.handlers.clear()
    root.setLevel(logging.INFO)
    fh = RotatingFileHandler(LOG_DIR / "supervisor.log", maxBytes=2 * 1024 * 1024, backupCount=2, encoding="utf-8")
    fh.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
    root.addHandler(fh)


def main() -> int:
    for name in ("stdout", "stderr"):
        if getattr(sys, name) is None:
            setattr(sys, name, open(os.devnull, "w", encoding="utf-8"))
    setup_logging()
    guard = acquire_mutex("Local\\musedash-bot-supervisor")
    if guard is None:
        log.info("another supervisor is already running (or the mutex is unavailable); exit")
        return 0
    settings = load_settings()
    bot = BotProcess(settings.appid)
    api = Api(bot, settings)
    try:
        server = StatusServer(("127.0.0.1", api.port), make_handler(api))
    except OSError as exc:
        log.error("cannot bind 127.0.0.1:%s (%s); exit", api.port, exc)
        return 1
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    SUP_PID_PATH.write_text(str(os.getpid()), encoding="ascii")
    threading.Thread(target=server.serve_forever, name="status-api", daemon=True).start()
    log.info("supervisor v%s pid=%s listening on 127.0.0.1:%s", __version__, os.getpid(), api.port)
    try:
        while True:
            try:
                bot.tick()
            except Exception:  # noqa: BLE001
                log.exception("supervisor tick failed")
            time.sleep(1.0)
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        bot.shutdown()
        try:
            if SUP_PID_PATH.read_text(encoding="ascii").strip() == str(os.getpid()):
                SUP_PID_PATH.unlink()
        except OSError:
            pass
        log.info("supervisor exit")
    return 0


if __name__ == "__main__":
    sys.exit(main())
