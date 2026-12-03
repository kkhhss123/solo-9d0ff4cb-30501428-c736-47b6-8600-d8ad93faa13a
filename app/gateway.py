"""服务入口（gateway）：对外只暴露当前实际生效的线上版本。

与演练控制台分开部署（docker-compose 的第二个服务），它只读数据库，
模拟流量入口：没有任何已上线构建时返回 503，有待发构建但未切换时
依旧服务旧版本——值班员可以用它验证“线上照常服务”。
"""

from __future__ import annotations

import os

from flask import Flask, jsonify

from . import engine


def create_gateway(db_path: str | None = None) -> Flask:
    db_path = db_path or os.environ.get("DRILL_DB", "/data/drill.db")
    app = Flask(__name__)

    def _state():
        with engine.connect(db_path) as c:
            return engine.budget_state(c), engine.live_version(c)

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    @app.get("/version")
    def version():
        budget, live = _state()
        if live is None:
            return jsonify({
                "status": "no_live_version",
                "live_version": None,
                "clock_now": budget["clock_now"],
                "message": "尚无已切换上线的构建，服务入口暂不可用",
            }), 503
        return jsonify({
            "status": "serving",
            "live_version": live,
            "clock_now": budget["clock_now"],
        })

    @app.get("/")
    def root():
        budget, live = _state()
        if live is None:
            return ("服务入口：尚无线上版本（待发构建不会自动暴露）", 503)
        return f"服务入口实际生效版本：{live}（演练时钟 {budget['clock_now']}）\n"

    return app
