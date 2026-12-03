"""Flask 演练页：发布值班员停机预算演练。"""

from __future__ import annotations

import os

from flask import Flask, jsonify, render_template, request

from . import engine


def _form_int(value, field: str) -> int:
    if isinstance(value, bool):
        raise engine.DrillError(f"{field} 必须是整数")
    try:
        return int(value)
    except (TypeError, ValueError):
        raise engine.DrillError(f"{field} 必须是整数")


def _read_uploaded_image():
    """从 multipart 请求读取可选标识图；未附图片时返回 None。

    在打开数据库连接之前完整读取并校验，上传期间不会占用数据库写锁，
    值班员同时补报停机、推进时钟不受影响。
    """
    files = request.files.getlist("image")
    if len(files) > 1:
        raise engine.DrillError("一次只能附一张标识图，构建未入队")
    if not files:
        return None
    uploaded = files[0]
    if uploaded is None or not uploaded.filename:
        return None  # 表单选了“无图片”，按原方式提交
    try:
        data = uploaded.read(engine.IMAGE_MAX_BYTES + 1)
        extra = uploaded.read(1)
    except Exception as exc:  # 传输中断/解析失败
        raise engine.DrillError(f"标识图未收齐，构建未入队：{exc}") from exc
    if extra:
        raise engine.DrillError("标识图超过 2 MiB 上限，构建未入队")
    # 以实际字节为准（curl -F 默认可能是 application/octet-stream）；
    # validate_png 会校验 PNG 签名和完整块结构。
    engine.validate_png(data)
    return data


def create_app(db_path: str | None = None, image_dir: str | None = None) -> Flask:
    db_path = db_path or os.environ.get("DRILL_DB", "/data/drill.db")
    image_dir = image_dir or os.environ.get(
        "IMAGE_DIR",
        os.path.join(os.path.dirname(os.path.abspath(db_path)), "badge-images"),
    )
    image_dir = os.path.abspath(image_dir)
    db_path = os.path.abspath(db_path)
    os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
    # 目录创建失败不应阻止控制台启动；真正保存失败时提交会明确拒绝。
    try:
        os.makedirs(image_dir, exist_ok=True)
    except OSError:
        pass
    engine.init_db(db_path)

    app = Flask(__name__)
    app.url_map.strict_slashes = False
    # 2 MiB 图片 + multipart 边界与字段的余量；更小的超限由引擎逐字节拒绝。
    app.config["MAX_CONTENT_LENGTH"] = engine.IMAGE_MAX_BYTES + 1024 * 1024

    def conn():
        return engine.connect(db_path)

    @app.errorhandler(engine.DrillError)
    def _drill_error(exc):
        return jsonify({"error": str(exc)}), 400

    @app.errorhandler(413)
    def _too_large(_exc):
        return jsonify({
            "error": "请求体过大：标识图上限 2 MiB，构建未入队",
        }), 413

    @app.get("/")
    def index():
        return render_template("index.html")

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    @app.get("/api/state")
    def api_state():
        with conn() as c:
            return jsonify(engine.snapshot(c))

    @app.post("/api/clock/advance")
    def api_clock():
        data = request.get_json(silent=True) or {}
        minutes = data.get("minutes")
        if not isinstance(minutes, int):
            raise engine.DrillError("minutes 必须是整数")
        with conn() as c:
            result = engine.advance_clock(c, minutes)
            return jsonify({"ok": True, **result, "state": engine.snapshot(c)})

    @app.post("/api/budget")
    def api_budget():
        data = request.get_json(silent=True) or {}
        budget = data.get("budget")
        if not isinstance(budget, int):
            raise engine.DrillError("budget 必须是整数")
        with conn() as c:
            result = engine.set_budget(c, budget)
            return jsonify({"ok": True, **result, "state": engine.snapshot(c)})

    @app.post("/api/reports")
    def api_add_report():
        data = request.get_json(silent=True) or {}
        minute = data.get("minute")
        if not isinstance(minute, int):
            raise engine.DrillError("minute 必须是整数")
        with conn() as c:
            result = engine.add_report(c, minute)
            return jsonify({"ok": True, **result, "state": engine.snapshot(c)})

    @app.delete("/api/reports/<int:report_id>")
    def api_withdraw_report(report_id: int):
        with conn() as c:
            result = engine.withdraw_report(c, report_id)
            return jsonify({"ok": True, **result, "state": engine.snapshot(c)})

    @app.post("/api/builds")
    def api_submit_build():
        if request.mimetype == "application/json":
            data = request.get_json(silent=True) or {}
            version = data.get("version")
            prep = data.get("prep_minutes")
            image = None
            if not isinstance(version, str):
                raise engine.DrillError("version 必须是字符串")
            if not isinstance(prep, int) or isinstance(prep, bool):
                raise engine.DrillError("prep_minutes 必须是整数")
        else:
            # multipart/form-data：图片可选，无图时与原来的 JSON 提交等价。
            version = request.form.get("version")
            if version is None:
                raise engine.DrillError("version 必须是字符串")
            prep = _form_int(request.form.get("prep_minutes"), "prep_minutes")
            image = _read_uploaded_image()
        with conn() as c:
            result = engine.submit_build(
                c, version, prep, image=image, image_dir=image_dir
            )
            return jsonify({"ok": True, **result, "state": engine.snapshot(c)})

    @app.post("/api/reset")
    def api_reset():
        data = request.get_json(silent=True) or {}
        budget = data.get("budget", engine.DEFAULT_BUDGET)
        clock_now = data.get("clock_now", engine.DEFAULT_CLOCK)
        if not isinstance(budget, int) or not isinstance(clock_now, int):
            raise engine.DrillError("budget/clock_now 必须是整数")
        with conn() as c:
            engine.reset(c, budget=budget, clock_now=clock_now, image_dir=image_dir)
            return jsonify({"ok": True, "state": engine.snapshot(c)})

    @app.get("/service/version")
    def service_version():
        """服务入口实际生效的版本（网关代理的上游）。"""
        with conn() as c:
            state = engine.budget_state(c)
            live = engine.live_build(c)
            return jsonify({
                "live_version": live["version"] if live else None,
                "live_build_id": live["id"] if live else None,
                "has_image": bool(live["has_image"]) if live else False,
                "clock_now": state["clock_now"],
                "note": "无已上线构建时返回 null，线上无版本服务",
            })

    return app
