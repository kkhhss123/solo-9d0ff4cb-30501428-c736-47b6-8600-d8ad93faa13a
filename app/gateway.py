"""服务入口（gateway）：对外只暴露当前实际生效的线上构建与其标识图。

与演练控制台分开部署（docker-compose 的第二个服务），它只读数据库，
模拟流量入口：没有任何已上线构建时返回 503，有待发构建但未切换时
依旧服务旧版本——值班员可以用它验证“线上照常服务”。

样例页在打开时把“当前生效构建”渲染成静态 HTML，并把标识图地址固定为
`builds/<构建id>/badge.png`。浏览器即使晚于换版才请求图片，该地址仍然
指向打开时那次构建的图；重置后构建记录被删除，旧地址随即失效。
"""

from __future__ import annotations

import os

from flask import Flask, jsonify, render_template, send_file

from . import engine

CACHE_SECONDS = 365 * 24 * 3600  # 按构建 id 的不可变地址，可长期缓存


def _normalize_prefix(prefix: str) -> str:
    """网关在 nginx 后时图片地址需要带 /gateway 前缀；直连时为空。"""
    prefix = (prefix or "").strip()
    if not prefix or prefix == "/":
        return ""
    if not prefix.startswith("/"):
        prefix = "/" + prefix
    return prefix.rstrip("/")


def create_gateway(db_path: str | None = None, image_dir: str | None = None,
                   public_prefix: str | None = None) -> Flask:
    db_path = db_path or os.environ.get("DRILL_DB", "/data/drill.db")
    image_dir = image_dir or os.environ.get(
        "IMAGE_DIR",
        os.path.join(os.path.dirname(os.path.abspath(db_path)), "badge-images"),
    )
    # send_file 会把相对路径当作相对 Flask 应用根目录，这里统一用绝对路径。
    image_dir = os.path.abspath(image_dir)
    db_path = os.path.abspath(db_path)
    # 与 web 服务共享命名卷；独立启动时也幂等地确保表结构存在（只初始化一次），
    # 之后本服务保持只读。
    engine.init_db(db_path)
    if public_prefix is None:
        public_prefix = os.environ.get("PUBLIC_PATH_PREFIX", "")
    prefix = _normalize_prefix(public_prefix)

    app = Flask(__name__)

    def _state():
        with engine.connect(db_path) as c:
            return engine.budget_state(c), engine.live_build(c)

    def _badge_url(build: dict | None) -> str | None:
        if not build or not build["has_image"]:
            return None
        return f"{prefix}/builds/{build['id']}/badge.png"

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    @app.get("/")
    def root():
        budget, live = _state()
        if live is None:
            return render_template(
                "gateway.html",
                live=None,
                badge_url=None,
                clock_now=budget["clock_now"],
                prefix=prefix,
            ), 503
        return render_template(
            "gateway.html",
            live=live,
            badge_url=_badge_url(live),
            clock_now=budget["clock_now"],
            prefix=prefix,
        )

    @app.get("/version")
    def version():
        budget, live = _state()
        if live is None:
            return jsonify({
                "status": "no_live_version",
                "live_version": None,
                "live_build_id": None,
                "clock_now": budget["clock_now"],
                "message": "尚无已切换上线的构建，服务入口暂不可用",
            }), 503
        return jsonify({
            "status": "serving",
            "live_version": live["version"],
            "live_build_id": live["id"],
            "promoted_clock": live["promoted_clock"],
            "badge_url": _badge_url(live),
            "clock_now": budget["clock_now"],
        })

    @app.get("/builds/<int:build_id>/badge.png")
    def build_badge(build_id: int):
        with engine.connect(db_path) as c:
            build = engine.get_build(c, build_id)
        if build is None:
            return jsonify({
                "error": "构建不存在或演练已重置，旧标识图地址已失效",
                "build_id": build_id,
            }), 404
        if build["status"] != engine.BUILD_LIVE:
            return jsonify({
                "error": "构建尚未记为上线，标识图不可从服务入口获取",
                "build_id": build_id,
            }), 404
        if not build["has_image"]:
            return jsonify({
                "error": "该线上构建未附标识图",
                "build_id": build_id,
            }), 404
        path = engine.image_path(image_dir, build_id)
        if not os.path.isfile(path):
            return jsonify({
                "error": "标识图文件缺失",
                "build_id": build_id,
            }), 404
        try:
            resp = send_file(path, mimetype="image/png", conditional=True,
                             max_age=CACHE_SECONDS)
        except FileNotFoundError:
            # 与演练重置并发时，文件可能刚被清理
            return jsonify({
                "error": "构建不存在或演练已重置，旧标识图地址已失效",
                "build_id": build_id,
            }), 404
        # 图片地址按构建 id 不可变：换版不影响旧地址内容。
        resp.headers["Cache-Control"] = f"public, max-age={CACHE_SECONDS}, immutable"
        return resp

    return app
