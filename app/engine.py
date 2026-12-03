"""停机预算演练核心引擎（纯标准库，不依赖 Flask，便于单测）。

领域规则
--------
1. 演练时钟 clock_now 为整数分钟，由值班员在页面推进。
2. 停机预算 budget 是“最近 30 分钟”的滚动窗口：统计区间为
   [clock_now - 29, clock_now]，共 30 个分钟槽。
3. 同一分钟可以有多份停机报告，但该分钟只扣一次预算；撤回其中一份后
   若仍有其它报告，该分钟继续扣费（报告按 id 独立跟踪，分钟按
   active 报告去重计数）。
4. 预算用完时仍可提交构建，进入 waiting（待发），线上版本保持不变。
5. 每次状态变化都触发续办评估：按 FIFO 检查 waiting 构建。已到准备
   完成时刻（ready_at <= clock_now）且预算有余（窗口内停机分钟数 <
   预算）的候选，自动切为线上；预算不足则继续等，线上照常服务。
6. 构建切换前再次核对当时预算；切换本身不额外扣预算，只有停机分钟
   占预算。

构建标识图
----------
- 提交构建时可附一张不超过 2 MiB 的 PNG（可选）；无图构建照常提交。
- 图片按构建 id 保存为不可变文件，构建入队与图片落盘是原子的：图片
  未收齐、超限或保存失败时，构建不会入队。
- 只有 status=live（演练记为已上线）的构建才可由服务入口读取图片。
  页面打开时把图片地址固定为当次构建 id，因此换版后旧页面按原地址仍
  能取回旧图；重置会删除构建记录与图片，旧地址随之失效（即使之后又
  提交同名版本，新构建的 id 不同）。
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
import tempfile
from contextlib import contextmanager

WINDOW_MINUTES = 30
DEFAULT_BUDGET = 3
DEFAULT_CLOCK = 1000

BUILD_WAITING = "waiting"
BUILD_LIVE = "live"

IMAGE_MAX_BYTES = 2 * 1024 * 1024  # 2 MiB
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


class DrillError(ValueError):
    """面向用户的输入/规则错误（HTTP 400）。"""


SCHEMA = """
CREATE TABLE IF NOT EXISTS config(
    id INTEGER PRIMARY KEY CHECK (id = 1),
    clock_now INTEGER NOT NULL,
    budget INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS downtime_reports(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    minute INTEGER NOT NULL,
    active INTEGER NOT NULL CHECK (active IN (0, 1)),
    created_clock INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_reports_minute ON downtime_reports(minute);
CREATE TABLE IF NOT EXISTS builds(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    version TEXT NOT NULL UNIQUE,
    submitted_clock INTEGER NOT NULL,
    prep_minutes INTEGER NOT NULL,
    ready_at INTEGER NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('waiting', 'live')),
    has_image INTEGER NOT NULL DEFAULT 0,
    image_sha256 TEXT,
    promoted_clock INTEGER
);
CREATE TABLE IF NOT EXISTS events(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    clock INTEGER NOT NULL,
    kind TEXT NOT NULL,
    message TEXT NOT NULL
);
"""


def connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def init_db(db_path: str) -> None:
    with connect(db_path) as conn:
        conn.executescript(SCHEMA)
        _migrate(conn)
        row = conn.execute("SELECT id FROM config WHERE id = 1").fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO config(id, clock_now, budget) VALUES (1, ?, ?)",
                (DEFAULT_CLOCK, DEFAULT_BUDGET),
            )
            log_event(conn, "init", f"演练初始化：时钟 {DEFAULT_CLOCK}，预算 {DEFAULT_BUDGET} 分钟")


def _migrate(conn: sqlite3.Connection) -> None:
    """给已有命名卷里的旧库补上标识图列（新库由 SCHEMA 直接创建）。"""
    columns = {row[1] for row in conn.execute("PRAGMA table_info(builds)")}
    additions = {
        "has_image": "ALTER TABLE builds ADD COLUMN has_image INTEGER NOT NULL DEFAULT 0",
        "image_sha256": "ALTER TABLE builds ADD COLUMN image_sha256 TEXT",
        "promoted_clock": "ALTER TABLE builds ADD COLUMN promoted_clock INTEGER",
    }
    for name, ddl in additions.items():
        if name not in columns:
            conn.execute(ddl)


@contextmanager
def transaction(conn: sqlite3.Connection):
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def log_event(conn: sqlite3.Connection, kind: str, message: str) -> None:
    clock = get_clock(conn)
    conn.execute(
        "INSERT INTO events(clock, kind, message) VALUES (?, ?, ?)",
        (clock, kind, message),
    )


def get_clock(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT clock_now FROM config WHERE id = 1").fetchone()[0]


def get_budget(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT budget FROM config WHERE id = 1").fetchone()[0]


def window_start(clock_now: int) -> int:
    """最近 30 分钟窗口的下界（含），即 clock_now - 29。"""
    return clock_now - WINDOW_MINUTES + 1


def image_path(image_dir: str, build_id: int) -> str:
    """构建标识图的不可变存储路径（按构建 id，而不是版本号）。"""
    return os.path.join(image_dir, f"{build_id}.png")


def validate_png(data: bytes) -> None:
    """校验 PNG 完整性与大小上限。

    逐块走到 IEND，能发现“图片未收齐/传输截断”的半张图；仅看文件头
    不足以证明图片完整。超限时拒绝，且调用方保证构建不入队。
    """
    if not isinstance(data, (bytes, bytearray)):
        raise DrillError("标识图内容无效")
    if len(data) == 0:
        raise DrillError("标识图内容为空（未收齐），构建未入队")
    if len(data) > IMAGE_MAX_BYTES:
        raise DrillError(
            f"标识图 {len(data)} 字节，超过 2 MiB（{IMAGE_MAX_BYTES} 字节）上限，构建未入队"
        )
    if len(data) < len(PNG_SIGNATURE) or data[:8] != PNG_SIGNATURE:
        raise DrillError("标识图必须是 PNG 格式，构建未入队")

    pos = len(PNG_SIGNATURE)
    first = True
    while True:
        if pos + 8 > len(data):
            raise DrillError("PNG 数据不完整（未收齐），构建未入队")
        length = int.from_bytes(data[pos:pos + 4], "big")
        chunk_type = data[pos + 4:pos + 8]
        end = pos + 12 + length
        if end > len(data):
            raise DrillError("PNG 数据不完整（未收齐），构建未入队")
        if first:
            if chunk_type != b"IHDR" or length != 13:
                raise DrillError("PNG 结构无效（缺少 IHDR），构建未入队")
            first = False
        if chunk_type == b"IEND":
            if length != 0:
                raise DrillError("PNG 结构无效（IEND 长度非 0），构建未入队")
            if end != len(data):
                raise DrillError("PNG 在 IEND 之后仍有多余数据，构建未入队")
            return
        pos = end


def _stage_image(image_dir: str, data: bytes) -> str:
    """在库事务之外把图片写入临时文件；失败即报错，构建不会入队。"""
    try:
        os.makedirs(image_dir, exist_ok=True)
        fd, staged = tempfile.mkstemp(prefix=".upload-", suffix=".png.tmp", dir=image_dir)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
        except Exception:
            try:
                os.unlink(staged)
            except OSError:
                pass
            raise
        return staged
    except OSError as exc:
        raise DrillError(f"标识图保存失败，构建未入队：{exc}") from exc


def _remove_quietly(path: str | None) -> None:
    if not path:
        return
    try:
        os.unlink(path)
    except OSError:
        pass


def used_minutes(conn: sqlite3.Connection, clock_now: int | None = None) -> int:
    """窗口内被停机占用的去重分钟数。"""
    if clock_now is None:
        clock_now = get_clock(conn)
    row = conn.execute(
        """
        SELECT COUNT(DISTINCT minute) FROM downtime_reports
        WHERE active = 1 AND minute >= ? AND minute <= ?
        """,
        (window_start(clock_now), clock_now),
    ).fetchone()
    return row[0]


def budget_state(conn: sqlite3.Connection) -> dict:
    clock_now = get_clock(conn)
    budget = get_budget(conn)
    used = used_minutes(conn, clock_now)
    return {
        "clock_now": clock_now,
        "window_minutes": WINDOW_MINUTES,
        "window_start": window_start(clock_now),
        "window_end": clock_now,
        "budget": budget,
        "used": used,
        "remaining": budget - used,
        "exhausted": used >= budget,
    }


def _advance_clock(conn: sqlite3.Connection, minutes: int) -> int:
    if not isinstance(minutes, int) or minutes <= 0:
        raise DrillError("推进分钟数必须是正整数")
    new_clock = get_clock(conn) + minutes
    conn.execute("UPDATE config SET clock_now = ? WHERE id = 1", (new_clock,))
    log_event(conn, "clock", f"演练时钟推进 {minutes} 分钟 → {new_clock}")
    return new_clock


def _set_budget(conn: sqlite3.Connection, budget: int) -> None:
    if not isinstance(budget, int) or budget < 0:
        raise DrillError("预算必须是不小于 0 的整数")
    old = get_budget(conn)
    conn.execute("UPDATE config SET budget = ? WHERE id = 1", (budget,))
    log_event(conn, "budget", f"停机预算调整：{old} → {budget} 分钟")


def add_report(conn: sqlite3.Connection, minute: int) -> dict:
    clock_now = get_clock(conn)
    if not isinstance(minute, int):
        raise DrillError("分钟必须是整数")
    if minute < 0:
        raise DrillError("分钟不能为负数")
    if minute > clock_now:
        raise DrillError(f"不能补报未来的停机（当前时钟 {clock_now}）")
    with transaction(conn):
        existing_active = conn.execute(
            "SELECT COUNT(*) AS c FROM downtime_reports WHERE minute = ? AND active = 1",
            (minute,),
        ).fetchone()["c"]
        cur = conn.execute(
            "INSERT INTO downtime_reports(minute, active, created_clock) VALUES (?, 1, ?)",
            (minute, clock_now),
        )
        report_id = cur.lastrowid
        if existing_active == 0:
            msg = f"补报停机报告 #{report_id}：分钟 {minute} 首次占用，扣 1 分钟预算"
        else:
            msg = (
                f"补报停机报告 #{report_id}：分钟 {minute} 已有 {existing_active} 份报告，"
                "同分钟只扣一次，不重复扣费"
            )
        log_event(conn, "report_add", msg)
        promoted = evaluate_builds(conn)
    return {"report_id": report_id, "promoted": promoted}


def withdraw_report(conn: sqlite3.Connection, report_id: int) -> dict:
    with transaction(conn):
        row = conn.execute(
            "SELECT id, minute, active FROM downtime_reports WHERE id = ?",
            (report_id,),
        ).fetchone()
        if row is None:
            raise DrillError(f"停机报告 #{report_id} 不存在")
        if not row["active"]:
            raise DrillError(f"停机报告 #{report_id} 已撤回，不能重复撤回")
        minute = row["minute"]
        conn.execute(
            "UPDATE downtime_reports SET active = 0 WHERE id = ?", (report_id,)
        )
        still = conn.execute(
            "SELECT COUNT(*) AS c FROM downtime_reports WHERE minute = ? AND active = 1",
            (minute,),
        ).fetchone()["c"]
        if still > 0:
            msg = (
                f"撤回停机报告 #{report_id}：分钟 {minute} 仍有 {still} 份报告，"
                "该分钟继续占用预算"
            )
        else:
            in_window = window_start(get_clock(conn)) <= minute <= get_clock(conn)
            tail = "该分钟释放，预算恢复 1 分钟" if in_window else "该分钟已在窗口外，预算无变化"
            msg = f"撤回停机报告 #{report_id}：分钟 {minute} 已无有效报告，{tail}"
        log_event(conn, "report_withdraw", msg)
        promoted = evaluate_builds(conn)
    return {"report_id": report_id, "promoted": promoted}


def submit_build(conn: sqlite3.Connection, version: str, prep_minutes: int,
                 image: bytes | None = None, image_dir: str | None = None) -> dict:
    if not isinstance(version, str) or not version.strip():
        raise DrillError("版本号不能为空")
    version = version.strip()
    if not isinstance(prep_minutes, int) or prep_minutes < 0:
        raise DrillError("准备延时必须是不小于 0 的整数分钟")
    if image is not None:
        validate_png(image)
        if not image_dir:
            raise DrillError("未配置标识图存储目录，构建未入队")

    # 图片先落到临时文件，避免接收/落盘期间占住数据库写锁；
    # 真正的入队与改名在同一事务内完成，任一步失败都回滚、不留构建。
    staged = _stage_image(image_dir, image) if image is not None else None
    placed: str | None = None
    try:
        with transaction(conn):
            dup = conn.execute(
                "SELECT id FROM builds WHERE version = ?", (version,)
            ).fetchone()
            if dup is not None:
                raise DrillError(f"版本 {version} 已存在，版本号必须唯一")
            clock_now = get_clock(conn)
            ready_at = clock_now + prep_minutes
            cur = conn.execute(
                """
                INSERT INTO builds(version, submitted_clock, prep_minutes, ready_at,
                                   status, has_image, image_sha256)
                VALUES (?, ?, ?, ?, ?, 0, NULL)
                """,
                (version, clock_now, prep_minutes, ready_at, BUILD_WAITING),
            )
            build_id = cur.lastrowid
            if staged is not None:
                placed = image_path(image_dir, build_id)
                try:
                    os.replace(staged, placed)
                except OSError as exc:
                    raise DrillError(f"标识图保存失败，构建未入队：{exc}") from exc
                staged = None
                conn.execute(
                    "UPDATE builds SET has_image = 1, image_sha256 = ? WHERE id = ?",
                    (hashlib.sha256(image).hexdigest(), build_id),
                )
            state = budget_state(conn)
            if state["exhausted"]:
                msg = (
                    f"提交构建 {version}（#{build_id}），准备 {prep_minutes} 分钟，"
                    f"将于时钟 {ready_at} 就绪；预算已用完，进入待发，线上版本保持不变"
                )
            else:
                msg = (
                    f"提交构建 {version}（#{build_id}），准备 {prep_minutes} 分钟，"
                    f"将于时钟 {ready_at} 就绪"
                )
            if image is not None:
                msg += f"；已附标识图（{len(image)} 字节）"
            log_event(conn, "build_submit", msg)
            promoted = evaluate_builds(conn)
    except BaseException:
        _remove_quietly(staged)
        _remove_quietly(placed)
        raise
    finally:
        _remove_quietly(staged)
    return {"build_id": build_id, "version": version, "ready_at": ready_at,
            "has_image": image is not None, "promoted": promoted}


def evaluate_builds(conn: sqlite3.Connection) -> list[dict]:
    """续办评估：FIFO 处理 waiting 构建，返回本次切上线的构建列表。

    每个候选切换前都重新核对当时预算；预算不足则该候选继续等，
    后面的候选也不允许插队（FIFO），线上照常服务。
    """
    clock_now = get_clock(conn)
    promoted: list[dict] = []
    rows = conn.execute(
        "SELECT * FROM builds WHERE status = ? ORDER BY id ASC", (BUILD_WAITING,)
    ).fetchall()
    for row in rows:
        state = budget_state(conn)
        if row["ready_at"] > clock_now:
            # 排在队首但还没准备好；后面的也不能越过它（FIFO）
            break
        if state["exhausted"]:
            log_event(
                conn,
                "build_hold",
                f"候选 {row['version']}（#{row['id']}）已就绪但预算已用完"
                f"（窗口停机 {state['used']}/{state['budget']}），继续等待，线上照常服务",
            )
            break
        previous = conn.execute(
            "SELECT version FROM builds WHERE status = ? ORDER BY id DESC LIMIT 1",
            (BUILD_LIVE,),
        ).fetchone()
        conn.execute(
            "UPDATE builds SET status = ?, promoted_clock = ? WHERE id = ?",
            (BUILD_LIVE, clock_now, row["id"]),
        )
        prev_ver = previous["version"] if previous else "（无）"
        log_event(
            conn,
            "build_promote",
            f"预算有余（剩余 {state['remaining']} 分钟），自动续办："
            f"{row['version']}（#{row['id']}）切换上线，替换 {prev_ver}",
        )
        promoted.append({"id": row["id"], "version": row["version"]})
    return promoted


def advance_clock(conn: sqlite3.Connection, minutes: int) -> dict:
    with transaction(conn):
        new_clock = _advance_clock(conn, minutes)
        promoted = evaluate_builds(conn)
    return {"clock_now": new_clock, "promoted": promoted}


def set_budget(conn: sqlite3.Connection, budget: int) -> dict:
    with transaction(conn):
        _set_budget(conn, budget)
        promoted = evaluate_builds(conn)
    return {"budget": budget, "promoted": promoted}


def live_build(conn: sqlite3.Connection) -> dict | None:
    """当前线上构建（最新一次切换）。"""
    row = conn.execute(
        "SELECT * FROM builds WHERE status = ? ORDER BY id DESC LIMIT 1",
        (BUILD_LIVE,),
    ).fetchone()
    return dict(row) if row else None


def live_version(conn: sqlite3.Connection) -> str | None:
    build = live_build(conn)
    return build["version"] if build else None


def get_build(conn: sqlite3.Connection, build_id: int) -> dict | None:
    row = conn.execute("SELECT * FROM builds WHERE id = ?", (build_id,)).fetchone()
    return dict(row) if row else None


def list_reports(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        """
        SELECT r.id, r.minute, r.active, r.created_clock,
               (SELECT COUNT(*) FROM downtime_reports s
                 WHERE s.minute = r.minute AND s.active = 1) AS active_same_minute
        FROM downtime_reports r ORDER BY r.id DESC
        """
    ).fetchall()
    return [dict(r) for r in rows]


def list_builds(conn: sqlite3.Connection) -> list[dict]:
    clock_now = get_clock(conn)
    rows = conn.execute("SELECT * FROM builds ORDER BY id DESC").fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["ready"] = clock_now >= d["ready_at"]
        out.append(d)
    return out


def list_events(conn: sqlite3.Connection, limit: int = 100) -> list[dict]:
    rows = conn.execute(
        "SELECT id, clock, kind, message FROM events ORDER BY id DESC LIMIT ?",
        (limit,),
    ).fetchall()
    return [dict(r) for r in rows]


def snapshot(conn: sqlite3.Connection) -> dict:
    live = live_build(conn)
    return {
        "budget": budget_state(conn),
        "live_version": live["version"] if live else None,
        "live_build_id": live["id"] if live else None,
        "reports": list_reports(conn),
        "builds": list_builds(conn),
        "events": list_events(conn),
    }


def reset(conn: sqlite3.Connection, budget: int = DEFAULT_BUDGET,
          clock_now: int = DEFAULT_CLOCK, image_dir: str | None = None) -> None:
    """清空演练数据重新开始（测试/页面重置用）。

    image_dir 提供时一并删除已保存的标识图；即使文件清理失败，构建记录
    也已删除，旧图片地址在服务入口同样失效。"""
    if not isinstance(budget, int) or budget < 0:
        raise DrillError("预算必须是不小于 0 的整数")
    if not isinstance(clock_now, int) or clock_now < 0:
        raise DrillError("时钟必须是不小于 0 的整数")
    with transaction(conn):
        image_ids = [
            row[0]
            for row in conn.execute("SELECT id FROM builds WHERE has_image = 1")
        ]
        conn.execute("DELETE FROM events")
        conn.execute("DELETE FROM builds")
        conn.execute("DELETE FROM downtime_reports")
        conn.execute(
            "UPDATE config SET clock_now = ?, budget = ? WHERE id = 1",
            (clock_now, budget),
        )
        log_event(conn, "reset", f"演练重置：时钟 {clock_now}，预算 {budget} 分钟")
    if image_dir:
        for build_id in image_ids:
            _remove_quietly(image_path(image_dir, build_id))
