#!/usr/bin/env python3
"""真实 HTTP 实测脚本：对运行中的 web(:8000)/gateway(:8001) 走完整流程。

三个点名场景：
  A. 重叠撤回：同分钟 3 份报告只扣 1，撤回 2 份后仍扣，撤回最后 1 份才释放
  B. 准备时耗尽：预算打满后提交构建，准备期结束仍等待，线上照常服务
  C. 预算恢复：撤回报告 → 自动续办；再覆盖“时钟滚动滑出窗口”恢复路径
  D. 构建标识图：样例页锁定构建、换版后旧页地址仍取旧图、重置失效、
     超限/未收齐不入队，以及大图上传期间补报与推进时钟不被阻塞
"""
import json
import re
import socket
import struct
import sys
import threading
import time
import urllib.error
import urllib.request
import zlib

WEB = "http://127.0.0.1:8000"
WEB_HOST, WEB_PORT = "127.0.0.1", 8000
GW = "http://127.0.0.1:8001"
IMAGE_LIMIT = 2 * 1024 * 1024

PASS, FAIL = 0, 0


def call(method, url, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def make_png(rgb=(52, 211, 153), note: bytes = b"") -> bytes:
    """生成结构完整的最小 PNG。"""
    width = height = 4
    raw = b"".join(b"\x00" + bytes(rgb) * width for _ in range(height))

    def chunk(kind, data):
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    out = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
    if note:
        out += chunk(b"tEXt", note)
    return out + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


def multipart_body(version, prep, image=None, boundary=b"----drill-smoke"):
    parts = [
        (b"--" + boundary + b"\r\n"
         b'Content-Disposition: form-data; name="version"\r\n\r\n'
         + version.encode() + b"\r\n"),
        (b"--" + boundary + b"\r\n"
         b'Content-Disposition: form-data; name="prep_minutes"\r\n\r\n'
         + str(prep).encode() + b"\r\n"),
    ]
    if image is not None:
        parts.append(
            b"--" + boundary + b"\r\n"
            b'Content-Disposition: form-data; name="image"; filename="badge.png"\r\n'
            b"Content-Type: image/png\r\n\r\n" + image + b"\r\n"
        )
    parts.append(b"--" + boundary + b"--\r\n")
    return b"".join(parts), boundary


def post_build(version, prep, image=None):
    body, boundary = multipart_body(version, prep, image)
    req = urllib.request.Request(
        WEB + "/api/builds", data=body, method="POST",
        headers={"Content-Type": f"multipart/form-data; boundary={boundary.decode()}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, {"raw": raw[:200].decode("utf-8", "replace")}


def get_bytes(url):
    try:
        with urllib.request.urlopen(url, timeout=10) as resp:
            return resp.status, resp.headers.get("Content-Type", ""), resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers.get("Content-Type", ""), e.read()


def page_badge_src(html: str) -> str | None:
    m = re.search(r'<img[^>]+src="([^"]*badge\.png)"', html)
    return m.group(1) if m else None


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


def slow_upload(image, hold_seconds=1.2):
    """先发送半截 multipart，挂住连接，再发完；返回 (线程, 结果容器)。"""
    body, boundary = multipart_body("slow-upload-1.0", 0, image)
    cut = max(1, len(body) * 2 // 3)
    out = {}
    started = threading.Event()

    def run():
        sock = socket.create_connection((WEB_HOST, WEB_PORT), timeout=15)
        head = (
            "POST /api/builds HTTP/1.1\r\n"
            f"Host: {WEB_HOST}:{WEB_PORT}\r\n"
            f"Content-Type: multipart/form-data; boundary={boundary.decode()}\r\n"
            f"Content-Length: {len(body)}\r\n"
            "Connection: close\r\n\r\n"
        ).encode()
        sock.sendall(head + body[:cut])
        started.set()
        time.sleep(hold_seconds)  # 上传挂起期间，其它请求应能完成
        sock.sendall(body[cut:])
        data = b""
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            data += chunk
        sock.close()
        out["status"] = data.split(b"\r\n", 1)[0]
        try:
            out["json"] = json.loads(data.split(b"\r\n\r\n", 1)[1])
        except (IndexError, ValueError):
            out["json"] = {}

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    started.wait(2)
    return thread, out


def abort_upload(version, image):
    """发一半 multipart 就断开，模拟浏览器上传中断（图片未收齐）。"""
    body, boundary = multipart_body(version, 0, image)
    sock = socket.create_connection((WEB_HOST, WEB_PORT), timeout=10)
    head = (
        "POST /api/builds HTTP/1.1\r\n"
        f"Host: {WEB_HOST}:{WEB_PORT}\r\n"
        f"Content-Type: multipart/form-data; boundary={boundary.decode()}\r\n"
        f"Content-Length: {len(body)}\r\n"
        "Connection: close\r\n\r\n"
    ).encode()
    sock.sendall(head + body[:max(1, len(body) // 3)])
    sock.close()
    time.sleep(1.0)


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

    print("== 场景 D：构建标识图（锁定旧页 → 换版 → 旧地址仍取旧图）==")
    call("POST", WEB + "/api/reset", {})
    old_png = make_png(rgb=(96, 165, 250), note=b"old-page")
    new_png = make_png(rgb=(248, 113, 113), note=b"new-version")
    code, r_old = post_build("img-old-1.0", 0, old_png)
    check("附 PNG 提交构建入队并立即上线", code == 200 and r_old["build_id"], r_old)
    old_id = r_old["build_id"]
    check("新构建记录 has_image", r_old["has_image"] is True)

    # 模拟“浏览器已经打开旧页”：只保留页面里的图片 URL，暂不请求图片
    status, _, page = get_bytes(GW + "/")
    old_src = page_badge_src(page.decode("utf-8"))
    check("样例页显示打开时生效的构建", "img-old-1.0" in page.decode("utf-8"))
    check("样例页把图片地址固定为本次构建 id",
          old_src is not None and f"/builds/{old_id}/badge.png" in old_src,
          str(old_src))

    code, r_new = post_build("img-new-2.0", 0, new_png)
    check("无预算压力时换版成功", code == 200 and [p["version"] for p in r_new["promoted"]]
          == ["img-new-2.0"], str(r_new))
    new_id = r_new["build_id"]
    check("网关当前版本已变为新版",
          call("GET", GW + "/version")[1]["live_version"] == "img-new-2.0")

    # 旧页此时才去请求图片：原地址必须仍返回旧图
    code, ctype, body = get_bytes(GW + old_src)
    check("换版后旧页原地址仍可取回原图",
          code == 200 and ctype == "image/png" and body == old_png,
          f"{code} {ctype} {len(body)}")
    code, _, new_body = get_bytes(GW + f"/builds/{new_id}/badge.png")
    check("新构建图片可分别取回", code == 200 and new_body == new_png, str(code))

    # 待发构建（预算耗尽）的图片不得提前暴露
    call("POST", WEB + "/api/reset", {})
    call("POST", WEB + "/api/builds", {"version": "stable-1.0", "prep_minutes": 0})
    s = state()
    clock, budget = s["budget"]["clock_now"], s["budget"]["budget"]
    for i in range(budget):
        call("POST", WEB + "/api/reports", {"minute": clock - i})
    code, r_wait = post_build("img-waiting-2.0", 0, make_png(note=b"waiting"))
    check("预算耗尽时附图上仍可提交（待发）",
          code == 200 and r_wait["promoted"] == [], str(r_wait))
    waiting_id = r_wait["build_id"]
    check("待发构建的图片从网关取不到(404)",
          get_bytes(GW + f"/builds/{waiting_id}/badge.png")[0] == 404)
    check("待发构建不暴露线上版本",
          call("GET", GW + "/version")[1]["live_version"] == "stable-1.0")
    rid = next(x["id"] for x in state()["reports"] if x["minute"] == clock)
    _, r_rel = call("DELETE", f"{WEB}/api/reports/{rid}")
    check("预算恢复后待发构建上线，其图片可立即取回",
          [p["version"] for p in r_rel["promoted"]] == ["img-waiting-2.0"]
          and get_bytes(GW + f"/builds/{waiting_id}/badge.png")[0] == 200,
          str(r_rel.get("promoted")))

    # 超限与未收齐：构建不入队
    call("POST", WEB + "/api/reset", {})
    too_big = make_png(note=b"x" * IMAGE_LIMIT)  # 明显 > 2 MiB
    code, r_big = post_build("img-too-big-1.0", 0, too_big)
    check("超过 2 MiB 的 PNG 被拒且不入队",
          code in (400, 413) and "error" in r_big, f"{code} {r_big}")
    truncated = make_png(note=b"trunc")[:-12]
    code, r_trunc = post_build("img-trunc-1.0", 0, truncated)
    check("未收齐（缺 IEND）的 PNG 被拒且不入队",
          code == 400 and state()["builds"] == [], f"{code} {r_trunc}")
    abort_upload("img-aborted-1.0", make_png(note=b"x" * 400000))
    check("上传中途断开（未收齐）也不入队", state()["builds"] == [])

    # 大图上传挂起期间，补报停机与推进时钟仍可完成
    call("POST", WEB + "/api/reset", {})
    slow_png = make_png(note=b"x" * (IMAGE_LIMIT - 200))  # 接近 2 MiB
    thread, out = slow_upload(slow_png, hold_seconds=1.5)
    t0 = time.time()
    code_rep, _ = call("POST", WEB + "/api/reports", {"minute": state()["budget"]["clock_now"]})
    code_clk, r_clk = call("POST", WEB + "/api/clock/advance", {"minutes": 1})
    elapsed = time.time() - t0
    check("上传挂起期间补报停机成功", code_rep == 200)
    check("上传挂起期间推进时钟成功", code_clk == 200, f"{code_clk} {r_clk}")
    check("上述操作在慢速上传完成前返回", elapsed < 1.5,
          f"{elapsed:.2f}s")
    thread.join(timeout=10)
    check("挂起的上传最终仍正常完成并入队",
          b"200" in out.get("status", b"") and out.get("json", {}).get("has_image"),
          f"{out.get('status')} {out.get('json')}")

    # 重置后旧图地址失效；同名版本重新提交也不复活旧地址
    live_old = state()["builds"][0]
    old_url = f"/builds/{live_old['id']}/badge.png"
    check("重置前该图可取", get_bytes(GW + old_url)[0] == 200)
    call("POST", WEB + "/api/reset", {})
    check("重置后旧图地址失效(404)", get_bytes(GW + old_url)[0] == 404)
    code, r_same = post_build("slow-upload-1.0", 0, make_png(rgb=(251, 191, 36)))
    check("同名版本可重新提交且 id 不重用",
          code == 200 and r_same["build_id"] != live_old["id"],
          f"{code} {r_same}")
    check("重新提交同名版本后旧图地址仍失效(404)",
          get_bytes(GW + old_url)[0] == 404)
    check("同名新构建自己的新图可取",
          get_bytes(GW + f"/builds/{r_same['build_id']}/badge.png")[0] == 200)

    print(f"\n结果：{PASS} 通过 / {FAIL} 失败")
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
