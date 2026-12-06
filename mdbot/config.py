"""配置加载：config.json（与项目同目录）+ 环境变量覆盖。

敏感字段（secret / 短信密钥 / SMTP 授权码）只在本地文件里保存，``masked()`` 用于日志输出。
"""

from __future__ import annotations

import json
import os
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = PROJECT_ROOT / "config.json"
DATA_DIR = PROJECT_ROOT / "data"
CACHE_DIR = DATA_DIR / "cache"
LOG_DIR = PROJECT_ROOT / "logs"
ASSET_DIR = PROJECT_ROOT / "assets"
RUNTIME_PATH = DATA_DIR / "runtime.json"
DB_PATH = DATA_DIR / "musedash.db"


@dataclass(slots=True)
class Settings:
    appid: str = ""
    secret: str = ""
    sandbox: bool = False
    allow_group: bool = True
    allow_c2c: bool = True
    admins: list[str] = field(default_factory=list)
    admin_claim_token: str = ""
    status_port: int = 6213
    # 允许跨域调用本地状态接口（127.0.0.1:status_port）的网页来源，如自己的管理面板；默认不允许任何网页
    panel_origins: list[str] = field(default_factory=list)
    moe_api_base: str = "https://api.musedash.moe"
    moe_site_base: str = "https://musedash.moe"
    query_timeout: float = 90.0
    http_timeout: float = 25.0
    max_concurrency: int = 3
    render_concurrency: int = 2
    cooldown_seconds: float = 2.0
    update_cooldown_seconds: float = 60.0
    player_cache_seconds: float = 600.0
    upload_mode: str = "auto"
    log_level: str = "INFO"
    log_file: str = "logs/bot.log"
    # ---- 验证码（手机短信 / 邮箱）。不配置服务商时功能自动关闭，不会发送任何东西。
    verify_send_interval: float = 60.0
    verify_daily_per_user: int = 5
    verify_daily_per_target: int = 5
    verify_daily_global: int = 50
    verify_code_ttl: float = 300.0
    verify_max_attempts: int = 5
    sms: dict[str, Any] = field(default_factory=dict)
    email: dict[str, Any] = field(default_factory=dict)
    # ---- 官方账号（PeroPero 手机号验证码登录，读取云存档）。默认关闭，official.enabled=true 开启；
    #      official.allow_group=true 才允许在群聊里发起（默认只允许私聊）
    official: dict[str, Any] = field(default_factory=dict)
    source: str = ""

    @property
    def api_base(self) -> str:
        return "https://sandbox.api.sgroup.qq.com" if self.sandbox else "https://api.sgroup.qq.com"

    def masked(self) -> str:
        return f"appid={self.appid} secret=***(len {len(self.secret)})"


def _as_bool(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    return default


def _as_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    if isinstance(value, (list, tuple)):
        return [str(part).strip() for part in value if str(part).strip()]
    return []


def _as_dict(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    return {str(k): v for k, v in value.items() if isinstance(v, (str, int, float, bool))}


def read_raw_config(path: Path | None = None) -> dict[str, Any]:
    path = path or CONFIG_PATH
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def write_raw_config(data: dict[str, Any], path: Path | None = None) -> None:
    """原子写回 config.json（UTF-8 无 BOM）。
    面板状态接口每次都会读 config.json；Windows 上若恰好在读，os.replace 会短暂 PermissionError，重试几次。"""
    path = path or CONFIG_PATH
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    for attempt in range(10):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt == 9:
                tmp.unlink(missing_ok=True)
                raise
            time.sleep(0.05)


def load_settings(path: Path | None = None) -> Settings:
    raw = read_raw_config(path)
    s = Settings()
    s.source = str(path or CONFIG_PATH) if raw else "（无配置文件，使用环境变量/默认值）"

    def pick(key: str, env: str | None = None) -> Any:
        if env and os.environ.get(env):
            return os.environ[env]
        return raw.get(key)

    s.appid = str(pick("appid", "MDBOT_APPID") or "").strip()
    s.secret = str(pick("secret", "MDBOT_SECRET") or "").strip()
    s.sandbox = _as_bool(raw.get("sandbox"), False)
    s.allow_group = _as_bool(raw.get("allow_group"), True)
    s.allow_c2c = _as_bool(raw.get("allow_c2c"), True)
    s.admins = _as_list(raw.get("admins"))
    s.admin_claim_token = str(raw.get("admin_claim_token") or "")
    origins = _as_list(raw.get("panel_origins"))
    if origins:
        s.panel_origins = origins
    for key in ("moe_api_base", "moe_site_base", "upload_mode", "log_level", "log_file"):
        if raw.get(key):
            setattr(s, key, str(raw[key]))
    for key, minimum in (
        ("status_port", 1024),
        ("max_concurrency", 1),
        ("render_concurrency", 1),
        ("verify_daily_per_user", 1),
        ("verify_daily_per_target", 1),
        ("verify_daily_global", 1),
        ("verify_max_attempts", 1),
    ):
        try:
            if raw.get(key) is not None:
                setattr(s, key, max(minimum, int(raw[key])))
        except (TypeError, ValueError):
            pass
    for key, minimum in (
        ("query_timeout", 10.0),
        ("http_timeout", 5.0),
        ("cooldown_seconds", 0.0),
        ("update_cooldown_seconds", 0.0),
        ("player_cache_seconds", 0.0),
        ("verify_send_interval", 30.0),
        ("verify_code_ttl", 60.0),
    ):
        try:
            if raw.get(key) is not None:
                setattr(s, key, max(minimum, float(raw[key])))
        except (TypeError, ValueError):
            pass
    s.verify_code_ttl = min(s.verify_code_ttl, 900.0)
    s.verify_max_attempts = min(s.verify_max_attempts, 10)
    s.sms = _as_dict(raw.get("sms"))
    s.email = _as_dict(raw.get("email"))
    s.official = _as_dict(raw.get("official"))
    return s


def _read_config_for_write(path: Path | None = None) -> dict[str, Any]:
    """写回前严格读取：文件缺失、损坏或缺少 appid 时直接报错，
    避免 read_raw_config 的“出错返回 {}”把整个配置覆盖成只剩几个字段。"""
    path = path or CONFIG_PATH
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict) or not data.get("appid"):
        raise RuntimeError(f"{path.name} 无法解析或缺少 appid，已放弃写入")
    return data


def ensure_claim_token(path: Path | None = None) -> str:
    """首次运行时生成管理员认领口令（一次性），写回配置。"""
    raw = read_raw_config(path)
    token = str(raw.get("admin_claim_token") or "")
    if not token and not _as_list(raw.get("admins")) and raw.get("appid"):
        token = secrets.token_hex(6)
        raw["admin_claim_token"] = token
        write_raw_config(raw, path)
    return token


def add_admin(openid: str, path: Path | None = None) -> None:
    """认领成功：写入管理员并作废口令。"""
    raw = _read_config_for_write(path)
    admins = _as_list(raw.get("admins"))
    if openid not in admins:
        admins.append(openid)
    raw["admins"] = admins
    raw["admin_claim_token"] = ""
    write_raw_config(raw, path)
