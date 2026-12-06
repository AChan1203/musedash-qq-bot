"""SQLite 持久化：绑定关系、RL 快照、玩家数据缓存、验证码频控、关联码、命令统计。

隐私约定：
- 手机号 / 邮箱只存打码形式（138****5678）和带本地密钥的 HMAC 摘要，不存明文；
- 验证码只在内存里保存其 HMAC，不落盘；
- 命令日志里的 openid 只存 HMAC 摘要前 12 位。
所有 SQL 一律参数化。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import threading
import time
import zlib
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS bindings (
    openid      TEXT PRIMARY KEY,
    scene       TEXT NOT NULL DEFAULT '',
    player_id   TEXT NOT NULL,
    nickname    TEXT NOT NULL DEFAULT '',
    method      TEXT NOT NULL DEFAULT 'name',
    phone_hash  TEXT NOT NULL DEFAULT '',
    phone_mask  TEXT NOT NULL DEFAULT '',
    created_at  REAL NOT NULL,
    updated_at  REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_bindings_player ON bindings(player_id);
CREATE INDEX IF NOT EXISTS idx_bindings_phone ON bindings(phone_hash);
CREATE TABLE IF NOT EXISTS snapshots (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    player_id   TEXT NOT NULL,
    ts          REAL NOT NULL,
    rl          REAL NOT NULL,
    b30         REAL NOT NULL DEFAULT 0,
    plays       INTEGER NOT NULL DEFAULT 0,
    source      TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_snapshots_player ON snapshots(player_id, ts);
CREATE TABLE IF NOT EXISTS players (
    player_id   TEXT PRIMARY KEY,
    nickname    TEXT NOT NULL DEFAULT '',
    fetched_at  REAL NOT NULL,
    payload     BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS verify_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    who         TEXT NOT NULL,
    target_hash TEXT NOT NULL,
    channel     TEXT NOT NULL,
    ts          REAL NOT NULL,
    ok          INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_verify_ts ON verify_events(ts);
CREATE TABLE IF NOT EXISTS link_codes (
    code        TEXT PRIMARY KEY,
    openid      TEXT NOT NULL,
    created_at  REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS cmd_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          REAL NOT NULL,
    scene       TEXT NOT NULL,
    who         TEXT NOT NULL,
    cmd         TEXT NOT NULL,
    ms          INTEGER NOT NULL DEFAULT 0,
    ok          INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_cmd_ts ON cmd_log(ts);
CREATE TABLE IF NOT EXISTS kv (
    key         TEXT PRIMARY KEY,
    value       TEXT NOT NULL
);
-- 官方账号（手机号验证码登录）同步下来的云存档成绩快照：只有成绩，不含任何登录凭证
CREATE TABLE IF NOT EXISTS official_saves (
    player_id   TEXT PRIMARY KEY,
    payload     BLOB NOT NULL,
    fetched_at  REAL NOT NULL
);
"""

LINK_CODE_TTL = 600.0
LINK_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # 去掉易混淆的 0/O/1/I
SNAPSHOT_DEDUP_SECONDS = 6 * 3600


def mask_phone(phone: str) -> str:
    digits = "".join(ch for ch in phone if ch.isdigit())
    if len(digits) < 7:
        return "*" * len(digits)
    return digits[:3] + "****" + digits[-4:]


def mask_email(email: str) -> str:
    user, _, domain = email.partition("@")
    if not domain:
        return "***"
    head = user[:2] if len(user) > 2 else user[:1]
    return f"{head}***@{domain}"


def day_start(ts: float | None = None) -> float:
    lt = time.localtime(ts or time.time())
    return time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))


def _load_key(path: Path) -> bytes:
    """本地 HMAC 密钥（首次运行随机生成，32 字节）。

    只有文件不存在时才生成新密钥；文件存在但无法读取或长度不足时直接报错，
    绝不静默覆盖——换钥会让所有已关联的手机号/邮箱失效、频率计数清零。
    """
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        data = None
    if data is not None:
        if len(data) < 32:
            raise RuntimeError(f"HMAC 密钥文件损坏（{len(data)} 字节 < 32）：{path}；请从备份恢复，或确认后手动删除再启动")
        return data[:32]
    key = secrets.token_bytes(32)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(key)
    os.replace(tmp, path)
    return key


class Store:
    def __init__(self, path: Path, key_path: Path | None = None) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._key = _load_key(key_path or self.path.with_name("secret.key"))
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.path), timeout=15, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.executescript(SCHEMA)

    # ------------------------------------------------------------------ helpers
    def digest(self, text: str) -> str:
        # surrogatepass：孤立代理项也能编码（且仍是一一对应的，不会让不同输入撞成同一个摘要）
        return hmac.new(self._key, text.encode("utf-8", "surrogatepass"), hashlib.sha256).hexdigest()

    def who(self, openid: str) -> str:
        return self.digest("who:" + openid)[:12]

    def _exec(self, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Cursor:
        with self._lock:
            return self._conn.execute(sql, params)

    def _one(self, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Row | None:
        with self._lock:
            return self._conn.execute(sql, params).fetchone()

    def _all(self, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, params).fetchall()

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except sqlite3.Error:
                pass

    # ------------------------------------------------------------------ bindings
    def get_binding(self, openid: str) -> dict[str, Any] | None:
        row = self._one("SELECT * FROM bindings WHERE openid=?", (openid,))
        return dict(row) if row else None

    def set_binding(
        self,
        openid: str,
        *,
        scene: str,
        player_id: str,
        nickname: str,
        method: str,
        phone_hash: str | None = None,
        phone_mask: str | None = None,
    ) -> None:
        now = time.time()
        with self._lock:
            old = self._conn.execute("SELECT phone_hash, phone_mask, created_at FROM bindings WHERE openid=?", (openid,)).fetchone()
            ph = phone_hash if phone_hash is not None else (old["phone_hash"] if old else "")
            pm = phone_mask if phone_mask is not None else (old["phone_mask"] if old else "")
            created = old["created_at"] if old else now
            self._conn.execute(
                "INSERT OR REPLACE INTO bindings(openid, scene, player_id, nickname, method, phone_hash, phone_mask, created_at, updated_at)"
                " VALUES(?,?,?,?,?,?,?,?,?)",
                (openid, scene, player_id, nickname[:64], method, ph, pm, created, now),
            )

    def set_phone(self, openid: str, phone_hash: str, phone_mask: str) -> bool:
        cur = self._exec(
            "UPDATE bindings SET phone_hash=?, phone_mask=?, updated_at=? WHERE openid=?",
            (phone_hash, phone_mask, time.time(), openid),
        )
        return cur.rowcount > 0

    def find_binding_by_phone(self, phone_hash: str) -> dict[str, Any] | None:
        if not phone_hash:
            return None
        row = self._one(
            "SELECT * FROM bindings WHERE phone_hash=? "
            "ORDER BY (scene IN ('c2c','test')) DESC, updated_at DESC LIMIT 1", (phone_hash,)
        )
        return dict(row) if row else None

    def sync_phone_group(self, phone_hash: str, *, player_id: str, nickname: str) -> int:
        """同一手机号/邮箱验证过的所有身份共享绑定：换绑时一起更新。"""
        if not phone_hash:
            return 0
        cur = self._exec(
            "UPDATE bindings SET player_id=?, nickname=?, updated_at=? WHERE phone_hash=?",
            (player_id, nickname[:64], time.time(), phone_hash),
        )
        return cur.rowcount

    def update_binding_nickname(self, player_id: str, nickname: str) -> None:
        self._exec(
            "UPDATE bindings SET nickname=? WHERE player_id=? AND nickname<>?", (nickname[:64], player_id, nickname[:64])
        )

    def delete_binding(self, openid: str) -> bool:
        cur = self._exec("DELETE FROM bindings WHERE openid=?", (openid,))
        return cur.rowcount > 0

    def count_bindings(self) -> int:
        row = self._one("SELECT COUNT(*) AS n FROM bindings")
        return int(row["n"]) if row else 0

    def count_bindings_for(self, player_id: str) -> int:
        row = self._one("SELECT COUNT(*) AS n FROM bindings WHERE player_id=?", (player_id,))
        return int(row["n"]) if row else 0

    def bound_player_ids(self) -> list[str]:
        return [r["player_id"] for r in self._all("SELECT DISTINCT player_id FROM bindings")]

    # ------------------------------------------------------------------ snapshots
    def add_snapshot(self, player_id: str, rl: float, b30: float, plays: int, source: str, ts: float | None = None) -> bool:
        now = ts or time.time()
        with self._lock:
            last = self._conn.execute(
                "SELECT ts, rl, b30, plays FROM snapshots WHERE player_id=? ORDER BY ts DESC LIMIT 1", (player_id,)
            ).fetchone()
            if (
                last is not None
                and now - float(last["ts"]) < SNAPSHOT_DEDUP_SECONDS
                and abs(float(last["rl"]) - rl) < 1e-6
                and abs(float(last["b30"]) - b30) < 1e-6
                and int(last["plays"]) == plays
            ):
                return False
            self._conn.execute(
                "INSERT INTO snapshots(player_id, ts, rl, b30, plays, source) VALUES(?,?,?,?,?,?)",
                (player_id, now, float(rl), float(b30), int(plays), source[:16]),
            )
            return True

    def snapshots(self, player_id: str, limit: int = 3000) -> list[dict[str, Any]]:
        rows = self._all(
            "SELECT ts, rl, b30, plays, source FROM snapshots WHERE player_id=? ORDER BY ts DESC LIMIT ?",
            (player_id, int(limit)),
        )
        return [dict(r) for r in reversed(rows)]

    def count_snapshots(self) -> int:
        row = self._one("SELECT COUNT(*) AS n FROM snapshots")
        return int(row["n"]) if row else 0

    # ------------------------------------------------------------------ player cache
    def cache_player(self, player_id: str, payload: dict[str, Any], fetched_at: float | None = None) -> None:
        user = payload.get("user") if isinstance(payload, dict) else None
        # 数据站 JSON 里可能有 "\ud800" 这类孤立代理项：昵称列用 replace 兜底，整包用 ensure_ascii 转义，
        # 否则 UTF-8 编码会抛异常，导致这个玩家的查询全部失败
        nickname = str((user or {}).get("nickname") or "")[:64].encode("utf-8", "replace").decode("utf-8")
        blob = zlib.compress(json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode("ascii"), 6)
        self._exec(
            "INSERT OR REPLACE INTO players(player_id, nickname, fetched_at, payload) VALUES(?,?,?,?)",
            (player_id, nickname, fetched_at or time.time(), blob),
        )

    def cached_player(self, player_id: str) -> tuple[dict[str, Any], float] | None:
        row = self._one("SELECT fetched_at, payload FROM players WHERE player_id=?", (player_id,))
        if not row:
            return None
        # 局部导入：supervisor 也会导入 store，避免把 aiohttp/PIL 拉进守护进程。
        # 与网络响应走同一个严格解析器：旧版本缓存里的 NaN/Infinity 等按缓存未命中处理。
        from .api_moe import parse_json

        try:
            data = parse_json(zlib.decompress(row["payload"]))
        except (zlib.error, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        return data, float(row["fetched_at"])

    # ------------------------------------------------------------------ official cloud-save snapshots
    def set_official(self, player_id: str, payload: dict[str, Any], fetched_at: float | None = None) -> None:
        # ensure_ascii=True：存档里可能带孤立代理字符（\ud800 之类），直接按 UTF-8 编码会抛异常导致绑定失败；
        # 转义成纯 ASCII 的 JSON 无损且可往返，旧的 UTF-8 记录照常能读
        blob = zlib.compress(json.dumps(payload, ensure_ascii=True, separators=(",", ":"), allow_nan=False).encode("ascii"), 6)
        self._exec(
            "INSERT OR REPLACE INTO official_saves(player_id, payload, fetched_at) VALUES(?,?,?)",
            (player_id, blob, fetched_at or time.time()),
        )

    def get_official(self, player_id: str) -> tuple[dict[str, Any], float] | None:
        if not player_id:
            return None
        row = self._one("SELECT fetched_at, payload FROM official_saves WHERE player_id=?", (player_id,))
        if not row:
            return None
        try:
            data = json.loads(zlib.decompress(row["payload"]).decode("utf-8"))
        except (zlib.error, ValueError, UnicodeDecodeError):
            return None
        if not isinstance(data, dict):
            return None
        return data, float(row["fetched_at"])

    def delete_official(self, player_id: str) -> bool:
        return self._exec("DELETE FROM official_saves WHERE player_id=?", (player_id,)).rowcount > 0

    def count_official(self) -> dict[str, int]:
        saves = self._one("SELECT COUNT(*) AS n FROM official_saves")
        binds = self._one("SELECT COUNT(*) AS n FROM bindings WHERE method='official'")
        return {"saves": int(saves["n"]) if saves else 0, "bindings": int(binds["n"]) if binds else 0}

    # ------------------------------------------------------------------ verification rate limit
    def verify_count(self, *, since: float, who: str | None = None, target_hash: str | None = None, channel: str | None = None) -> int:
        sql = "SELECT COUNT(*) AS n FROM verify_events WHERE ts>=?"
        params: list[Any] = [since]
        if who is not None:
            sql += " AND who=?"
            params.append(who)
        if target_hash is not None:
            sql += " AND target_hash=?"
            params.append(target_hash)
        if channel is not None:
            sql += " AND channel=?"
            params.append(channel)
        row = self._one(sql, tuple(params))
        return int(row["n"]) if row else 0

    def verify_last(self, who: str) -> float:
        row = self._one("SELECT MAX(ts) AS t FROM verify_events WHERE who=?", (who,))
        return float(row["t"]) if row and row["t"] is not None else 0.0

    def add_verify_event(self, who: str, target_hash: str, channel: str, ok: bool) -> None:
        self._exec(
            "INSERT INTO verify_events(who, target_hash, channel, ts, ok) VALUES(?,?,?,?,?)",
            (who, target_hash, channel, time.time(), 1 if ok else 0),
        )

    # ------------------------------------------------------------------ link codes
    def create_link_code(self, openid: str) -> str:
        now = time.time()
        with self._lock:
            self._conn.execute("DELETE FROM link_codes WHERE created_at<? OR openid=?", (now - LINK_CODE_TTL, openid))
            for _ in range(10):
                code = "".join(secrets.choice(LINK_ALPHABET) for _ in range(8))
                try:
                    self._conn.execute("INSERT INTO link_codes(code, openid, created_at) VALUES(?,?,?)", (code, openid, now))
                    return code
                except sqlite3.IntegrityError:
                    continue
        raise RuntimeError("无法生成关联码")

    def consume_link_code(self, code: str) -> str | None:
        code = (code or "").strip().upper()
        if not code or len(code) > 16:
            return None
        now = time.time()
        with self._lock:
            row = self._conn.execute("SELECT openid, created_at FROM link_codes WHERE code=?", (code,)).fetchone()
            if not row:
                return None
            self._conn.execute("DELETE FROM link_codes WHERE code=?", (code,))
            if now - float(row["created_at"]) > LINK_CODE_TTL:
                return None
            return str(row["openid"])

    # ------------------------------------------------------------------ command log / kv
    def log_cmd(self, scene: str, openid: str, cmd: str, ms: int, ok: bool) -> None:
        self._exec(
            "INSERT INTO cmd_log(ts, scene, who, cmd, ms, ok) VALUES(?,?,?,?,?,?)",
            (time.time(), scene[:8], self.who(openid), cmd[:24], int(ms), 1 if ok else 0),
        )

    def kv_get(self, key: str, default: str = "") -> str:
        row = self._one("SELECT value FROM kv WHERE key=?", (key,))
        return str(row["value"]) if row else default

    def kv_set(self, key: str, value: str) -> None:
        self._exec("INSERT OR REPLACE INTO kv(key, value) VALUES(?,?)", (key, value))

    def prune(self) -> None:
        now = time.time()
        self._exec("DELETE FROM cmd_log WHERE ts<?", (now - 60 * 86400,))
        self._exec("DELETE FROM verify_events WHERE ts<?", (now - 30 * 86400,))
        self._exec("DELETE FROM link_codes WHERE created_at<?", (now - LINK_CODE_TTL,))
        # 只保留仍被绑定、或 7 天内查询过的玩家缓存
        self._exec(
            "DELETE FROM players WHERE fetched_at<? AND player_id NOT IN (SELECT player_id FROM bindings)",
            (now - 7 * 86400,),
        )


def open_readonly(path: Path) -> sqlite3.Connection | None:
    """给状态接口用的只读连接（数据库不存在时返回 None）。"""
    path = Path(path)
    if not path.exists():
        return None
    # as_uri() 会对 # ? % 空格等做百分号编码；直接拼接时路径里出现这些字符会被当成 URI 语法解析错
    uri = path.resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


__all__ = ["Store", "mask_phone", "mask_email", "open_readonly", "day_start", "LINK_CODE_TTL"]
