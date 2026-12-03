"""端到端验收测试（标准库 unittest + Flask 测试客户端，无需 Docker）。

覆盖需求点名的三个实测场景：
  1. 重叠报告撤回（同分钟多份只扣一次，撤回一份仍有报告则继续扣）
  2. 准备期间预算耗尽（构建继续等，线上照常服务）
  3. 预算恢复后自动续办（FIFO、切换前再核对预算）
另含：滚动 30 分钟窗口、FIFO 阻塞、API 层与服务入口行为。

运行：PYTHONPATH=. python3 -I -m unittest -v tests.test_drill
"""

import os
import io
import struct
import tempfile
import unittest
import zlib

os.environ.setdefault("PYTHONPATH", os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import engine  # noqa: E402
from app.gateway import create_gateway  # noqa: E402
from app.web import create_app  # noqa: E402


def make_png(rgb=(52, 211, 153), size=(4, 4), note: bytes = b"") -> bytes:
    """生成结构完整的最小 PNG（可选附加 tEXt 文本块）。"""
    width, height = size
    raw = b"".join(
        b"\x00" + bytes(rgb) * width for _ in range(height)
    )

    def chunk(kind: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    out = engine.PNG_SIGNATURE + chunk(b"IHDR", ihdr)
    if note:
        out += chunk(b"tEXt", note)
    out += chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")
    return out


class EngineTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "test.db")
        self.image_dir = os.path.join(self.tmp.name, "badge-images")
        engine.init_db(self.db)
        self.conn = engine.connect(self.db)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def used(self):
        return engine.used_minutes(self.conn)


class TestOverlapWithdraw(EngineTestBase):
    """场景一：重叠停机报告与撤回。"""

    def test_same_minute_charged_once(self):
        clock = engine.get_clock(self.conn)  # 默认 1000
        engine.add_report(self.conn, clock)
        self.assertEqual(self.used(), 1)
        # 同一分钟再来两份：分钟去重，预算仍只扣 1
        r2 = engine.add_report(self.conn, clock)["report_id"]
        r3 = engine.add_report(self.conn, clock)["report_id"]
        self.assertEqual(self.used(), 1)
        self.assertEqual(engine.budget_state(self.conn)["remaining"],
                         engine.DEFAULT_BUDGET - 1)

        # 撤回一份，仍有两份报告 → 该分钟继续扣
        engine.withdraw_report(self.conn, r2)
        self.assertEqual(self.used(), 1)
        # 再撤回一份，还剩一份 → 仍然扣
        engine.withdraw_report(self.conn, r3)
        self.assertEqual(self.used(), 1)

    def test_withdraw_last_report_releases_minute(self):
        clock = engine.get_clock(self.conn)
        r1 = engine.add_report(self.conn, clock)["report_id"]
        r2 = engine.add_report(self.conn, clock)["report_id"]
        engine.withdraw_report(self.conn, r1)
        self.assertEqual(self.used(), 1)  # 还有 r2
        engine.withdraw_report(self.conn, r2)
        self.assertEqual(self.used(), 0)  # 最后一份撤回，分钟释放

    def test_cannot_withdraw_twice_or_unknown(self):
        r1 = engine.add_report(self.conn, engine.get_clock(self.conn))["report_id"]
        engine.withdraw_report(self.conn, r1)
        with self.assertRaises(engine.DrillError):
            engine.withdraw_report(self.conn, r1)
        with self.assertRaises(engine.DrillError):
            engine.withdraw_report(self.conn, 99999)

    def test_no_future_report(self):
        with self.assertRaises(engine.DrillError):
            engine.add_report(self.conn, engine.get_clock(self.conn) + 1)


class TestRollingWindow(EngineTestBase):
    """最近 30 分钟滚动窗口边界。"""

    def test_window_is_trailing_30_minutes(self):
        clock = engine.get_clock(self.conn)  # 1000，窗口 [971,1000]
        engine.add_report(self.conn, clock - 29)  # 窗口下界，计入
        self.assertEqual(self.used(), 1)
        engine.add_report(self.conn, clock - 30)  # 窗口外，不计入
        self.assertEqual(self.used(), 1)
        # 推进 1 分钟：原下界 minute 滑出窗口
        engine.advance_clock(self.conn, 1)  # 窗口 [972,1001]
        self.assertEqual(self.used(), 0)

    def test_old_reports_age_off_and_free_budget(self):
        clock = engine.get_clock(self.conn)
        engine.add_report(self.conn, clock)       # 1000
        engine.add_report(self.conn, clock - 10)  # 990
        self.assertEqual(self.used(), 2)
        engine.advance_clock(self.conn, 20)       # 窗口 [991,1020]
        self.assertEqual(self.used(), 1)          # 990 滑出，1000 还在
        engine.advance_clock(self.conn, 10)       # 窗口 [1001,1030]
        self.assertEqual(self.used(), 0)


class TestExhaustDuringPrep(EngineTestBase):
    """场景二：构建准备期间预算被耗尽。"""

    def test_submit_allowed_when_exhausted_but_not_promoted(self):
        # 预算 3，先打满：3 个不同分钟各一份
        clock = engine.get_clock(self.conn)
        for m in (clock, clock - 1, clock - 2):
            engine.add_report(self.conn, m)
        self.assertTrue(engine.budget_state(self.conn)["exhausted"])

        # 预算用完仍可提交构建
        out = engine.submit_build(self.conn, "svc-1.0.0", prep_minutes=5)
        self.assertEqual(out["promoted"], [])
        self.assertIsNone(engine.live_version(self.conn))  # 线上没切

        # 时钟走过准备期，构建已就绪，但预算仍耗尽 → 继续等
        engine.advance_clock(self.conn, 5)
        self.assertIsNone(engine.live_version(self.conn))
        builds = {b["id"]: b for b in engine.list_builds(self.conn)}
        only = next(iter(builds.values()))
        self.assertEqual(only["status"], engine.BUILD_WAITING)
        self.assertTrue(only["ready"])

        # 服务入口在无线上版本时应体现“照常服务/无版本”
        gw = create_gateway(self.db).test_client()
        resp = gw.get("/version")
        self.assertEqual(resp.status_code, 503)
        self.assertIsNone(resp.get_json()["live_version"])

    def test_not_ready_build_not_promoted_even_with_budget(self):
        engine.submit_build(self.conn, "svc-1.0.0", prep_minutes=10)
        engine.advance_clock(self.conn, 9)
        self.assertIsNone(engine.live_version(self.conn))
        engine.advance_clock(self.conn, 1)  # 刚到 ready_at
        self.assertEqual(engine.live_version(self.conn), "svc-1.0.0")


class TestBudgetRecovery(EngineTestBase):
    """场景三：预算恢复后自动续办，切换前再核对预算。"""

    def test_withdraw_restores_budget_and_auto_promotes(self):
        clock = engine.get_clock(self.conn)
        # 打满预算（3），提交一个 0 准备延时的构建 → 待发
        reports = [engine.add_report(self.conn, clock - i)["report_id"]
                   for i in range(3)]
        engine.submit_build(self.conn, "svc-2.0.0", prep_minutes=0)
        self.assertIsNone(engine.live_version(self.conn))

        # 撤回一份 → 预算有余，自动续办
        promoted = engine.withdraw_report(self.conn, reports[0])["promoted"]
        self.assertEqual([p["version"] for p in promoted], ["svc-2.0.0"])
        self.assertEqual(engine.live_version(self.conn), "svc-2.0.0")

    def test_window_aging_restores_and_promotes(self):
        clock = engine.get_clock(self.conn)
        # 老报告放在窗口前缘，靠时钟推进自然滑出
        engine.add_report(self.conn, clock - 29)
        engine.add_report(self.conn, clock - 28)
        engine.add_report(self.conn, clock - 27)
        engine.submit_build(self.conn, "svc-3.0.0", prep_minutes=0)
        self.assertIsNone(engine.live_version(self.conn))
        engine.advance_clock(self.conn, 1)  # clock-29 滑出，腾出 1 分钟
        self.assertEqual(engine.live_version(self.conn), "svc-3.0.0")

    def test_budget_increase_promotes(self):
        clock = engine.get_clock(self.conn)
        for i in range(3):
            engine.add_report(self.conn, clock - i)
        engine.submit_build(self.conn, "svc-4.0.0", prep_minutes=0)
        self.assertIsNone(engine.live_version(self.conn))
        engine.set_budget(self.conn, 4)  # 预算扩容 → 有余
        self.assertEqual(engine.live_version(self.conn), "svc-4.0.0")

    def test_recheck_budget_at_promotion_time_fifo(self):
        """两个待发构建：队首就绪时预算不足，队尾即使就绪也不能插队；
        预算恢复后先切队首，再切队尾（每次切换前都重新核对）。"""
        clock = engine.get_clock(self.conn)
        # 先上线一个稳定版本，之后打满预算
        engine.submit_build(self.conn, "svc-a", prep_minutes=0)
        self.assertEqual(engine.live_version(self.conn), "svc-a")
        for i in range(3):
            engine.add_report(self.conn, clock - i)
        # 预算耗尽期间提交 svc-c、svc-d（均 0 延时，立即就绪），双双待发
        engine.submit_build(self.conn, "svc-c", prep_minutes=0)
        engine.submit_build(self.conn, "svc-d", prep_minutes=0)
        self.assertEqual(engine.live_version(self.conn), "svc-a")  # 线上不变

        # 释放 1 分钟：预算有余，切换本身不扣预算，FIFO 中已就绪的
        # svc-c、svc-d 依次续办（每次切换前重新核对当时预算）
        rows = engine.list_reports(self.conn)
        target = next(r for r in rows if r["minute"] == clock)
        out = engine.withdraw_report(self.conn, target["id"])
        self.assertEqual([p["version"] for p in out["promoted"]],
                         ["svc-c", "svc-d"])
        self.assertEqual(engine.live_version(self.conn), "svc-d")

        # 反向验证“切换前再核对”：预算再次耗尽时，新候选只能等
        engine.add_report(self.conn, clock)  # 重新打满（3/3）
        engine.submit_build(self.conn, "svc-e", prep_minutes=0)
        self.assertEqual(engine.live_version(self.conn), "svc-d")  # 线上照常
        # 释放后 svc-e 才续办，网关服务新版本
        rows = engine.list_reports(self.conn)
        target = next(r for r in rows if r["minute"] == clock and r["active"])
        engine.withdraw_report(self.conn, target["id"])
        self.assertEqual(engine.live_version(self.conn), "svc-e")

        gw = create_gateway(self.db).test_client()
        resp = gw.get("/version")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["live_version"], "svc-e")

    def test_live_kept_serving_while_waiting(self):
        engine.submit_build(self.conn, "svc-stable", prep_minutes=0)
        self.assertEqual(engine.live_version(self.conn), "svc-stable")
        clock = engine.get_clock(self.conn)
        for i in range(3):
            engine.add_report(self.conn, clock - i)
        engine.submit_build(self.conn, "svc-candidate", prep_minutes=0)
        engine.advance_clock(self.conn, 10)  # 候选就绪且等待，线上照常服务
        self.assertEqual(engine.live_version(self.conn), "svc-stable")


class TestBuildImages(EngineTestBase):
    """构建标识图：提交、原子入队、按上线状态放行、旧地址与重置。"""

    def _submit(self, version, prep, image=None):
        return engine.submit_build(self.conn, version, prep, image=image,
                                   image_dir=self.image_dir)

    def test_no_image_build_still_queues(self):
        out = self._submit("no-image-1.0", 0)
        self.assertFalse(out["has_image"])
        builds = engine.list_builds(self.conn)
        self.assertEqual([b["version"] for b in builds], ["no-image-1.0"])
        self.assertEqual(builds[0]["has_image"], 0)
        self.assertFalse(
            os.path.exists(engine.image_path(self.image_dir, out["build_id"]))
        )

    def test_valid_png_is_saved_and_hash_recorded(self):
        png = make_png()
        out = self._submit("with-image-1.0", 0, image=png)
        self.assertTrue(out["has_image"])
        path = engine.image_path(self.image_dir, out["build_id"])
        with open(path, "rb") as fh:
            self.assertEqual(fh.read(), png)
        build = engine.get_build(self.conn, out["build_id"])
        self.assertEqual(build["image_sha256"],
                         engine.hashlib.sha256(png).hexdigest())

    def test_truncated_png_rejected_and_not_queued(self):
        png = make_png()
        truncated = png[:-12]  # 砍掉 IEND 及前面部分，模拟“未收齐”
        with self.assertRaises(engine.DrillError):
            self._submit("trunc-1.0", 0, image=truncated)
        self.assertEqual(engine.list_builds(self.conn), [])
        self.assertEqual(os.listdir(self.image_dir) if os.path.isdir(self.image_dir) else [], [])

    def test_non_png_rejected_and_not_queued(self):
        with self.assertRaises(engine.DrillError):
            self._submit("jpeg-1.0", 0, image=b"\xff\xd8\xff\xe0" + b"x" * 100)
        self.assertEqual(engine.list_builds(self.conn), [])

    def test_oversize_rejected_and_not_queued(self):
        # 结构合法但超过 2 MiB 的 PNG：塞一个超大的 tEXt 块
        big = make_png(note=b"x" * (engine.IMAGE_MAX_BYTES + 1))
        with self.assertRaises(engine.DrillError):
            self._submit("big-1.0", 0, image=big)
        self.assertEqual(engine.list_builds(self.conn), [])

    def test_exactly_2mib_png_accepted(self):
        # 构造刚好等于 2 MiB 的完整 PNG（tEXt 块长度为补足量）
        base = len(make_png(note=b""))
        note_len = engine.IMAGE_MAX_BYTES - base - 12  # tEXt 块头 12 字节
        png = make_png(note=b"x" * note_len)
        self.assertEqual(len(png), engine.IMAGE_MAX_BYTES)
        out = self._submit("edge-2mib", 0, image=png)
        self.assertTrue(out["has_image"])

    def test_save_failure_leaves_no_build(self):
        # 用一个“目录路径”指向普通文件，mkstemp 必然失败
        blocker = os.path.join(self.tmp.name, "not-a-dir")
        with open(blocker, "w") as fh:
            fh.write("x")
        with self.assertRaises(engine.DrillError) as ctx:
            engine.submit_build(self.conn, "save-fail-1.0", 0,
                                image=make_png(), image_dir=blocker)
        self.assertIn("保存失败", str(ctx.exception))
        self.assertEqual(engine.list_builds(self.conn), [])

    def test_duplicate_version_with_image_does_not_leave_file(self):
        self._submit("dup-1.0", 0, image=make_png())
        files_before = set(os.listdir(self.image_dir))
        with self.assertRaises(engine.DrillError):
            self._submit("dup-1.0", 0, image=make_png(rgb=(248, 113, 113)))
        self.assertEqual(set(os.listdir(self.image_dir)), files_before)
        self.assertEqual(len(engine.list_builds(self.conn)), 1)


class TestGatewayImages(unittest.TestCase):
    """服务入口只对“已记为上线”的构建放图；旧页面地址与重置语义。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "gw.db")
        self.image_dir = os.path.join(self.tmp.name, "images")
        self.web = create_app(self.db, image_dir=self.image_dir).test_client()
        self.gw = create_gateway(self.db, image_dir=self.image_dir).test_client()
        self.gw_prefixed = create_gateway(
            self.db, image_dir=self.image_dir, public_prefix="/gateway"
        ).test_client()
        self.conn = engine.connect(self.db)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def _submit(self, version, prep, image=None):
        with self.conn as c:
            return engine.submit_build(c, version, prep, image=image,
                                       image_dir=self.image_dir)

    def _badge(self, build_id, client=None):
        return (client or self.gw).get(f"/builds/{build_id}/badge.png")

    def test_waiting_build_image_not_exposed(self):
        out = self._submit("waiting-1.0", 5, image=make_png())
        resp = self._badge(out["build_id"])
        self.assertEqual(resp.status_code, 404)
        self.assertIn("尚未记为上线", resp.get_json()["error"])
        # 控制台自己的服务查询能看到待发构建，但网关不暴露
        self.assertEqual(self.gw.get("/version").status_code, 503)

    def test_promoted_build_image_served_with_immutable_cache(self):
        png = make_png()
        out = self._submit("live-1.0", 0, image=png)
        self.assertEqual(self.gw.get("/version").get_json()["live_build_id"],
                         out["build_id"])
        resp = self._badge(out["build_id"])
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.mimetype, "image/png")
        self.assertEqual(resp.data, png)
        self.assertIn("immutable", resp.headers["Cache-Control"])

    def test_old_page_badge_survives_new_version(self):
        old_png = make_png(rgb=(96, 165, 250), note=b"old")
        new_png = make_png(rgb=(248, 113, 113), note=b"new")
        old = self._submit("page-old-1.0", 0, image=old_png)
        # 模拟“已经打开的旧页面”：记下旧构建的图片地址，随后换版
        old_url = f"/builds/{old['build_id']}/badge.png"
        new = self._submit("page-new-2.0", 0, image=new_png)
        self.assertNotEqual(old["build_id"], new["build_id"])

        # 换版后按旧地址取图，仍是旧图（即使新版本已上线）
        resp = self.gw.get(old_url)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data, old_png)
        self.assertEqual(self.gw.get(f"/builds/{new['build_id']}/badge.png").data,
                         new_png)
        self.assertEqual(self.gw.get("/version").get_json()["live_version"],
                         "page-new-2.0")

    def test_old_page_badge_survives_without_image_on_new_version(self):
        old_png = make_png()
        old = self._submit("old-with-image", 0, image=old_png)
        self._submit("new-no-image", 0)
        self.assertEqual(self.gw.get(f"/builds/{old['build_id']}/badge.png").data,
                         old_png)

    def test_reset_invalidates_old_address_even_with_same_version(self):
        png1 = make_png(rgb=(52, 211, 153))
        old = self._submit("same-version", 0, image=png1)
        old_url = f"/builds/{old['build_id']}/badge.png"
        self.assertEqual(self.gw.get(old_url).status_code, 200)

        with self.conn as c:
            engine.reset(c, image_dir=self.image_dir)
        self.assertEqual(self.gw.get(old_url).status_code, 404)

        # 重新提交同名版本：新构建、新 id、新图；旧 id 地址仍失效
        png2 = make_png(rgb=(251, 191, 36))
        new = self._submit("same-version", 0, image=png2)
        self.assertNotEqual(new["build_id"], old["build_id"])
        self.assertEqual(self.gw.get(old_url).status_code, 404)
        new_resp = self.gw.get(f"/builds/{new['build_id']}/badge.png")
        self.assertEqual(new_resp.status_code, 200)
        self.assertEqual(new_resp.data, png2)

    def test_unknown_build_badge_404(self):
        self.assertEqual(self._badge(999999).status_code, 404)

    def test_sample_page_pins_build_and_badge_url(self):
        png = make_png()
        out = self._submit("sample-1.0", 0, image=png)
        page = self.gw.get("/").get_data(as_text=True)
        self.assertIn("sample-1.0", page)
        self.assertIn(f"/builds/{out['build_id']}/badge.png", page)
        # nginx 前缀部署时样例页图片地址要带 /gateway
        page = self.gw_prefixed.get("/").get_data(as_text=True)
        self.assertIn(f"/gateway/builds/{out['build_id']}/badge.png", page)
        # 405：网关自身仍按去掉前缀后的 /builds/... 提供图片
        self.assertEqual(
            self._badge(out["build_id"], client=self.gw_prefixed).status_code, 200
        )

    def test_sample_page_without_live_returns_503(self):
        resp = self.gw.get("/")
        self.assertEqual(resp.status_code, 503)
        self.assertIn("尚无已切换上线的构建", resp.get_data(as_text=True))


class TestFlaskApi(unittest.TestCase):
    """API 层端到端（含校验与状态返回）。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "api.db")
        self.image_dir = os.path.join(self.tmp.name, "images")
        self.client = create_app(self.db, image_dir=self.image_dir).test_client()
        self.gw = create_gateway(self.db, image_dir=self.image_dir).test_client()

    def tearDown(self):
        self.tmp.cleanup()

    def _j(self, resp, code=200):
        self.assertEqual(resp.status_code, code, resp.get_data(as_text=True))
        return resp.get_json()

    def test_full_flow_via_http(self):
        state = self._j(self.client.get("/api/state"))
        self.assertEqual(state["budget"]["budget"], engine.DEFAULT_BUDGET)
        self.assertIsNone(state["live_version"])

        # 打满预算
        clock = state["budget"]["clock_now"]
        for m in (clock, clock - 1, clock - 2):
            self._j(self.client.post("/api/reports", json={"minute": m}))
        st = self._j(self.client.get("/api/state"))
        self.assertTrue(st["budget"]["exhausted"])

        # 预算用完仍可提交
        r = self._j(self.client.post("/api/builds",
                                     json={"version": "web-9.9.9", "prep_minutes": 2}))
        self.assertEqual(r["promoted"], [])
        self.assertEqual(self.gw.get("/version").status_code, 503)

        # 推进到就绪，仍因预算不足而等待
        self._j(self.client.post("/api/clock/advance", json={"minutes": 2}))
        self.assertEqual(self.gw.get("/version").status_code, 503)

        # 撤回最新分钟的报告 → 续办
        reports = self._j(self.client.get("/api/state"))["reports"]
        rid = next(x["id"] for x in reports if x["minute"] == clock)
        self._j(self.client.delete(f"/api/reports/{rid}"))
        self.assertEqual(self.gw.get("/version").get_json()["live_version"],
                         "web-9.9.9")

    def test_validation_errors(self):
        self._j(self.client.post("/api/reports", json={"minute": "nope"}), 400)
        self._j(self.client.post("/api/clock/advance", json={"minutes": 0}), 400)
        self._j(self.client.post("/api/budget", json={"budget": -1}), 400)
        self._j(self.client.post("/api/builds",
                                 json={"version": "x", "prep_minutes": -1}), 400)
        # 重复版本号
        self._j(self.client.post("/api/builds",
                                 json={"version": "dup", "prep_minutes": 0}))
        self._j(self.client.post("/api/builds",
                                 json={"version": "dup", "prep_minutes": 0}), 400)

    def test_index_and_health(self):
        self.assertEqual(self.client.get("/").status_code, 200)
        self.assertEqual(self.client.get("/healthz").status_code, 200)
        self.assertEqual(self.gw.get("/healthz").status_code, 200)

    def test_multipart_submit_with_image_via_web(self):
        png = make_png()
        resp = self.client.post(
            "/api/builds",
            data={"version": "api-img-1.0", "prep_minutes": "0",
                  "image": (io.BytesIO(png), "badge.png", "image/png")},
            content_type="multipart/form-data",
        )
        data = self._j(resp)
        self.assertTrue(data["has_image"])
        build_id = data["build_id"]
        gw_img = self.gw.get(f"/builds/{build_id}/badge.png")
        self.assertEqual(gw_img.status_code, 200)
        self.assertEqual(gw_img.data, png)

    def test_multipart_submit_without_file_keeps_original_flow(self):
        resp = self.client.post(
            "/api/builds",
            data={"version": "api-noimg-1.0", "prep_minutes": "0",
                  "image": (io.BytesIO(b""), "")},
            content_type="multipart/form-data",
        )
        data = self._j(resp)
        self.assertFalse(data["has_image"])
        self.assertIn("api-noimg-1.0",
                      [b["version"] for b in data["state"]["builds"]])
        self.assertEqual(self.gw.get("/version").get_json()["live_version"],
                         "api-noimg-1.0")

    def test_oversize_upload_via_web_returns_json_and_no_build(self):
        big = make_png(note=b"x" * (engine.IMAGE_MAX_BYTES + 1))
        resp = self.client.post(
            "/api/builds",
            data={"version": "api-big-1.0", "prep_minutes": "0",
                  "image": (io.BytesIO(big), "big.png", "image/png")},
            content_type="multipart/form-data",
        )
        self.assertIn(resp.status_code, (400, 413))
        self.assertIn("error", resp.get_json())
        state = self._j(self.client.get("/api/state"))
        self.assertEqual(state["builds"], [])

    def test_bad_png_type_via_web_rejected(self):
        resp = self.client.post(
            "/api/builds",
            data={"version": "api-jpeg-1.0", "prep_minutes": "0",
                  "image": (io.BytesIO(b"\xff\xd8\xff\xe0garbage"), "x.png",
                            "image/png")},
            content_type="multipart/form-data",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("PNG", resp.get_json()["error"])
        self.assertEqual(self._j(self.client.get("/api/state"))["builds"], [])

    def test_reset_via_web_deletes_image_file(self):
        png = make_png()
        data = self._j(self.client.post(
            "/api/builds",
            data={"version": "reset-img-1.0", "prep_minutes": "0",
                  "image": (io.BytesIO(png), "b.png", "image/png")},
            content_type="multipart/form-data",
        ))
        build_id = data["build_id"]
        path = engine.image_path(self.image_dir, build_id)
        self.assertTrue(os.path.isfile(path))
        self._j(self.client.post("/api/reset", json={}))
        self.assertFalse(os.path.isfile(path))
        self.assertEqual(self.gw.get(f"/builds/{build_id}/badge.png").status_code,
                         404)


if __name__ == "__main__":
    unittest.main(verbosity=2)
