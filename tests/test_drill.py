"""端到端验收测试（标准库 unittest + Flask 测试客户端，无需 Docker）。

覆盖需求点名的三个实测场景：
  1. 重叠报告撤回（同分钟多份只扣一次，撤回一份仍有报告则继续扣）
  2. 准备期间预算耗尽（构建继续等，线上照常服务）
  3. 预算恢复后自动续办（FIFO、切换前再核对预算）
另含：滚动 30 分钟窗口、FIFO 阻塞、API 层与服务入口行为。

运行：PYTHONPATH=. python3 -I -m unittest -v tests.test_drill
"""

import os
import tempfile
import unittest

os.environ.setdefault("PYTHONPATH", os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import engine  # noqa: E402
from app.gateway import create_gateway  # noqa: E402
from app.web import create_app  # noqa: E402


class EngineTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "test.db")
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


class TestFlaskApi(unittest.TestCase):
    """API 层端到端（含校验与状态返回）。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "api.db")
        self.client = create_app(self.db).test_client()
        self.gw = create_gateway(self.db).test_client()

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


if __name__ == "__main__":
    unittest.main(verbosity=2)
