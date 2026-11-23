
import os
import sqlite3
import threading
import time
from datetime import datetime, date, timedelta

# LOCALAPPDATA 保存当前电脑、当前 Windows 用户的数据
_LOCAL_DATA_DIR = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~/AppData/Local")
DB_PATH = os.path.join(_LOCAL_DATA_DIR, "PostureAssistant", "health.db")

# 保护共享数据库连接
_lock = threading.Lock()
# 当前数据库连接
_conn = None


# 建表

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at  INTEGER NOT NULL,          -- 开始工作的时间 (UTC 秒)
    ended_at    INTEGER,                   -- 结束时间，NULL 表示还在进行
    work_seconds INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS events (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id       INTEGER,              -- 属于哪个工作时段
    kind             TEXT    NOT NULL,     -- bad_posture / too_close / sitting_long
    started_at       INTEGER NOT NULL,
    duration_seconds INTEGER NOT NULL DEFAULT 0,
    detail           TEXT,                 -- 附加信息(JSON 字符串)，比如角度值
    FOREIGN KEY (session_id) REFERENCES sessions(id)
);

CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_events_started ON events(started_at);
CREATE INDEX IF NOT EXISTS idx_events_kind    ON events(kind, started_at);
"""

# 数据库中的事件类型
KIND_SHOULDER     = "posture_shoulder"  # 肩部倾斜
KIND_HEAD         = "posture_head"  # 头部左右偏移
KIND_HUNCHBACK    = "posture_hunchback"  # 疑似驼背（低头 或 耳肩比异常）
KIND_TOO_CLOSE    = "too_close"  # 离屏幕过近
KIND_SITTING_LONG = "sitting_long"  # 久坐

POSTURE_KINDS = (KIND_SHOULDER, KIND_HEAD, KIND_HUNCHBACK)
ALL_KINDS = POSTURE_KINDS + (KIND_TOO_CLOSE, KIND_SITTING_LONG)


def init_db():
    # 创建本机数据库和数据表
    global _conn
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)

    with _lock:
        if _conn is None:
            # 当前数据库连接
            _conn = sqlite3.connect(DB_PATH, check_same_thread=False)
            _conn.row_factory = sqlite3.Row
            _conn.execute("PRAGMA journal_mode=WAL")  # 使用 WAL 日志模式
            _conn.execute("PRAGMA foreign_keys=ON")
        _conn.executescript(_SCHEMA)
        _conn.commit()
    return _conn


def _get_conn():
    # 获取数据库连接
    if _conn is None:
        init_db()
    return _conn


# 保存工作时段的开始、结束和时长

def start_session() -> int:
    # 新建工作时段并返回编号
    now = int(time.time())
    with _lock:
        cur = _get_conn().execute(
            "INSERT INTO sessions (started_at, work_seconds) VALUES (?, 0)", (now,)
        )
        _get_conn().commit()
        return cur.lastrowid


def update_work_seconds(session_id: int, seconds: int):
    # 保存指定时段的累计工作秒数
    with _lock:
        _get_conn().execute(
            "UPDATE sessions SET work_seconds = ? WHERE id = ?", (seconds, session_id)
        )
        _get_conn().commit()


def end_session(session_id: int):
    # 记录指定工作时段的结束时间
    with _lock:
        _get_conn().execute(
            "UPDATE sessions SET ended_at = ? WHERE id = ?", (int(time.time()), session_id)
        )
        _get_conn().commit()


# 保存检测到的异常事件

def log_event(kind, duration_seconds=0, session_id=None, detail=None) -> int:
    # 保存一次检测事件并返回编号
    with _lock:
        cur = _get_conn().execute(
            "INSERT INTO events (session_id, kind, started_at, duration_seconds, detail) "
            "VALUES (?, ?, ?, ?, ?)",
            (session_id, kind, int(time.time()), duration_seconds, detail))
        _get_conn().commit()
        return cur.lastrowid


def update_event_duration(event_id: int, duration_seconds: int):
    # 保存事件实际持续的秒数
    with _lock:
        _get_conn().execute(
            "UPDATE events SET duration_seconds = ? WHERE id = ?",
            (duration_seconds, event_id))
        _get_conn().commit()



# 设置缺失时使用这些默认值
DEFAULT_SETTINGS = {
    "shoulder_threshold_deg":   "4.0",  # 肩线倾斜阈值（度）
    "head_threshold_ratio":     "0.15",  # 头部左右偏移阈值（肩宽倍数）
    "hunchback_threshold_ratio": "0.40",  # 耳肩水平距离比阈值
    "distance_threshold_cm":    "50",  # 距离过近阈值
    "landmark_confidence":      "0.6",  # 关键点置信度下限
    "alert_cooldown_sec":       "60",  # 同一问题再次提醒的间隔
    "sitting_limit_min":        "45",
    "voice_enabled":            "true",
    "break_duration_min":       "5",
    "work_duration_min":        "45",
}


def get_settings() -> dict:
    # 读取偏好设置并补齐默认值
    with _lock:
        rows = _get_conn().execute("SELECT key, value FROM settings").fetchall()
    result = dict(DEFAULT_SETTINGS)
    result.update({r["key"]: r["value"] for r in rows})
    return result


def set_setting(key: str, value: str):
    # 保存指定的偏好设置
    with _lock:
        _get_conn().execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, str(value)),
        )
        _get_conn().commit()


# 健康报告的统计接口

def _local_day_range(day: date):
    # 计算本地日期对应的时间戳范围
    start_local = datetime.combine(day, datetime.min.time())
    start_utc = int(start_local.timestamp())
    end_utc = int((start_local + timedelta(days=1)).timestamp())
    return start_utc, end_utc


def daily_stats(day: date | None = None) -> dict:
    # 统计一天的事件次数和工作时间
    day = day or date.today()
    start, end = _local_day_range(day)

    with _lock:
        rows = _get_conn().execute(
            "SELECT kind, COUNT(*) AS c, SUM(duration_seconds) AS s "
            "FROM events WHERE started_at >= ? AND started_at < ? GROUP BY kind",
            (start, end),
        ).fetchall()

        work = _get_conn().execute(
            "SELECT SUM(work_seconds) AS w FROM sessions "
            "WHERE started_at < ? AND (ended_at IS NULL OR ended_at >= ?)",
            (end, start),
        ).fetchone()

    counts = {k: 0 for k in ALL_KINDS}
    total = 0
    for r in rows:
        counts[r["kind"]] = r["c"]
        total += (r["s"] or 0)

    return {
        "date": str(day),
        "counts": counts,
        "bad_posture_total": sum(counts[k] for k in POSTURE_KINDS),
        "total_seconds": total,
        "work_seconds": work["w"] or 0,

    }


def weekly_stats(end_day: date | None = None) -> list[dict]:
    # 返回截至指定日期的最近七天统计
    end_day = end_day or date.today()
    return [daily_stats(end_day - timedelta(days=i)) for i in range(6, -1, -1)]


# 直接运行时检查数据库接口

if __name__ == "__main__":
    init_db()
    sid = start_session()
    log_event(KIND_SHOULDER, 6, sid)
    log_event(KIND_HUNCHBACK, 8, sid)
    log_event(KIND_TOO_CLOSE, 2, sid)
    update_work_seconds(sid, 600)
    set_setting("voice_enabled", "false")

    print("设置:", get_settings())
    print("今日:", daily_stats())
    end_session(sid)
    print("数据库位置:", DB_PATH)
