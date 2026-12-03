#!/usr/bin/env python3
"""极简反向代理，仅用于无 Docker 环境下验证 nginx 的 /gateway/ 前缀拓扑。

不是生产组件，等价复刻 nginx.conf 中“/ 转 web、/gateway/ 去前缀转 gateway”
的路径行为，便于本地演示样例页、带前缀标识图地址和 413 限制。
"""
import http.client
import http.server
import sys

PREFIX = "/gateway/"
WEB = ("127.0.0.1", 8000)
GW = ("127.0.0.1", 8001)


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _target(self):
        if self.path == "/gateway":
            return None, "/gateway/", True
        if self.path.startswith(PREFIX):
            return GW, self.path[len(PREFIX) - 1:], False
        return WEB, self.path, False

    def _proxy(self, method):
        host, path, redirect = self._target()
        if redirect:
            self.send_response(308)
            self.send_header("Location", path)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        length = int(self.headers.get("Content-Length", 0) or 0)
        body = self.rfile.read(length) if length else None
        headers = {k: v for k, v in self.headers.items()
                   if k.lower() != "host"}
        conn = http.client.HTTPConnection(host[0], host[1], timeout=20)
        try:
            conn.request(method, path, body=body, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
        except Exception as exc:
            data = str(exc).encode()
            self.send_response(502)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        self.send_response(resp.status)
        for key, value in resp.getheaders():
            if key.lower() in ("transfer-encoding", "connection", "content-length"):
                continue
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
        conn.close()

    def do_GET(self):
        self._proxy("GET")

    def do_POST(self):
        self._proxy("POST")

    def do_DELETE(self):
        self._proxy("DELETE")

    def log_message(self, fmt, *args):
        sys.stderr.write("proxy: " + (fmt % args) + "\n")


if __name__ == "__main__":
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 8080), Handler)
    print("proxy: http://127.0.0.1:8080/  (gateway: /gateway/)", flush=True)
    server.serve_forever()
