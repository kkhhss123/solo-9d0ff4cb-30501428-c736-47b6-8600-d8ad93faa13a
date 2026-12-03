"""Flask 演练页：发布值班员停机预算演练。"""

from __future__ import annotations

import os

from flask import Flask, jsonify, render_template, request

from . import engine


def create_app(db_path: str | None = None) -> Flask:
    db_path = db_path or os.environ.get("DRILL_DB", "/data/drill.db")
    os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
    engine.init_db(db_path)

    app = Flask(__name__)
    app.url_map.strict_slashes = False

    def conn():
        return engine.connect(db_path)

    @app.errorhandler(engine.DrillError)
    def _drill_error(exc):
        return jsonify({"error": str(exc)}), 400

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
        data = request.get_json(silent=True) or {}
        version = data.get("version")
        prep = data.get("prep_minutes")
        if not isinstance(version, str):
            raise engine.DrillError("version 必须是字符串")
        if not isinstance(prep, int):
            raise engine.DrillError("prep_minutes 必须是整数")
        with conn() as c:
            result = engine.submit_build(c, version, prep)
            return jsonify({"ok": True, **result, "state": engine.snapshot(c)})

    @app.post("/api/reset")
    def api_reset():
        data = request.get_json(silent=True) or {}
        budget = data.get("budget", engine.DEFAULT_BUDGET)
        clock_now = data.get("clock_now", engine.DEFAULT_CLOCK)
        if not isinstance(budget, int) or not isinstance(clock_now, int):
            raise engine.DrillError("budget/clock_now 必须是整数")
        with conn() as c:
            engine.reset(c, budget=budget, clock_now=clock_now)
            return jsonify({"ok": True, "state": engine.snapshot(c)})

    @app.get("/service/version")
    def service_version():
        """服务入口实际生效的版本（网关代理的上游）。"""
        with conn() as c:
            state = engine.budget_state(c)
            return jsonify({
                "live_version": engine.live_version(c),
                "clock_now": state["clock_now"],
                "note": "无已上线构建时返回 null，线上无版本服务",
            })

    return app
