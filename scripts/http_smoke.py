#!/usr/bin/env python3
"""真实 HTTP 实测脚本：对运行中的 web(:8000)/gateway(:8001) 走完整流程。

三个点名场景：
  A. 重叠撤回：同分钟 3 份报告只扣 1，撤回 2 份后仍扣，撤回最后 1 份才释放
  B. 准备时耗尽：预算打满后提交构建，准备期结束仍等待，线上照常服务
  C. 预算恢复：撤回报告 → 自动续办；再覆盖“时钟滚动滑出窗口”恢复路径
"""
import json
import sys
import urllib.error
import urllib.request

WEB = "http://127.0.0.1:8000"
GW = "http://127.0.0.1:8001"

PASS, FAIL = 0, 0


def call(method, url, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ✅ {name}")
    else:
        FAIL += 1
        print(f"  ❌ {name} {detail}")


def state():
    _, s = call("GET", WEB + "/api/state")
    return s


def main():
    print("== 前置：健康检查与重置 ==")
    check("web /healthz", call("GET", WEB + "/healthz")[0] == 200)
    check("gateway /healthz", call("GET", GW + "/healthz")[0] == 200)
    call("POST", WEB + "/api/reset", {})
    s = state()
    clock = s["budget"]["clock_now"]
    budget = s["budget"]["budget"]
    print(f"  初始时钟={clock} 预算={budget}")

    print("== 场景 A：重叠报告与撤回 ==")
    ids = []
    for _ in range(3):
        _, r = call("POST", WEB + "/api/reports", {"minute": clock})
        ids.append(r["report_id"])
    s = state()
    check("同分钟 3 份报告只扣 1 分钟", s["budget"]["used"] == 1, str(s["budget"]))
    call("DELETE", f"{WEB}/api/reports/{ids[0]}")
    check("撤回 1 份后仍有报告 → 继续扣", state()["budget"]["used"] == 1)
    call("DELETE", f"{WEB}/api/reports/{ids[1]}")
    check("撤回 2 份后仍有 1 份 → 继续扣", state()["budget"]["used"] == 1)
    call("DELETE", f"{WEB}/api/reports/{ids[2]}")
    check("撤回最后 1 份 → 分钟释放", state()["budget"]["used"] == 0)
    code, err = call("DELETE", f"{WEB}/api/reports/{ids[2]}")
    check("重复撤回被拒(400)", code == 400, err)

    print("== 场景 B：准备期间预算耗尽 ==")
    # 先在预算有余时上线一个稳定老版本，供后续验证“线上照常服务”
    call("POST", WEB + "/api/builds", {"version": "order-svc-1.9.0", "prep_minutes": 0})
    check("老版本先上线", call("GET", GW + "/version")[1]["live_version"]
          == "order-svc-1.9.0")
    # 打满预算：budget 个不同分钟
    for i in range(budget):
        call("POST", WEB + "/api/reports", {"minute": clock - i})
    s = state()
    check("预算已打满", s["budget"]["exhausted"], str(s["budget"]))
    code, r = call("POST", WEB + "/api/builds",
                   {"version": "order-svc-2.1.0", "prep_minutes": 3})
    check("预算用完仍可提交构建", code == 200 and r["promoted"] == [])
    check("线上仍是老版本", call("GET", GW + "/version")[1]["live_version"]
          == "order-svc-1.9.0")
    # 再提交一个 2 分钟准备的候选，推进时钟跨过两个构建的准备期
    call("POST", WEB + "/api/builds", {"version": "order-svc-2.2.0", "prep_minutes": 2})
    call("POST", WEB + "/api/clock/advance", {"minutes": 3})
    s = state()
    waiting = [b for b in s["builds"] if b["status"] == "waiting" and b["ready"]]
    check("准备期结束候选仍等待",
          {b["version"] for b in waiting} == {"order-svc-2.1.0", "order-svc-2.2.0"},
          str(waiting))
    check("线上照常服务旧版本",
          call("GET", GW + "/version")[1]["live_version"] == "order-svc-1.9.0")

    print("== 场景 C：预算恢复自动续办 ==")
    # C1：撤回恢复
    reps = state()["reports"]
    rid = next(x["id"] for x in reps if x["minute"] == clock and x["active"])
    _, r = call("DELETE", f"{WEB}/api/reports/{rid}")
    promoted = [p["version"] for p in r["promoted"]]
    check("撤回后自动续办（含 2.1.0 与 2.2.0，FIFO）",
          promoted == ["order-svc-2.1.0", "order-svc-2.2.0"], str(promoted))
    check("网关服务最新版本 2.2.0",
          call("GET", GW + "/version")[1]["live_version"] == "order-svc-2.2.0")

    # C2：滚动窗口自然滑出恢复（重置得到干净状态，再重建线上版本）
    call("POST", WEB + "/api/reset", {})
    call("POST", WEB + "/api/builds", {"version": "order-svc-2.2.0", "prep_minutes": 0})
    s = state()
    c0 = s["budget"]["clock_now"]
    win_start = s["budget"]["window_start"]   # c0 - 29，窗口前缘
    for m in (win_start, win_start + 1, win_start + 2):
        call("POST", WEB + "/api/reports", {"minute": m})
    check("预算被前缘 3 份报告打满", state()["budget"]["exhausted"])
    call("POST", WEB + "/api/builds", {"version": "order-svc-3.0.0", "prep_minutes": 0})
    check("新版本等待中，线上照常",
          call("GET", GW + "/version")[1]["live_version"] == "order-svc-2.2.0")
    _, r = call("POST", WEB + "/api/clock/advance", {"minutes": 1})
    check("前缘报告滑出窗口 → 预算恢复并自动续办",
          [p["version"] for p in r["promoted"]] == ["order-svc-3.0.0"],
          str(r.get("promoted")))
    check("网关服务 3.0.0",
          call("GET", GW + "/version")[1]["live_version"] == "order-svc-3.0.0")

    print(f"\n结果：{PASS} 通过 / {FAIL} 失败")
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
