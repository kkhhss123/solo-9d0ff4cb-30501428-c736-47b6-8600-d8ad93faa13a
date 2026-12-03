"""进程入口：MODE=web 启动演练控制台，MODE=gateway 启动服务入口。"""

import os

from .gateway import create_gateway
from .web import create_app


def main() -> None:
    mode = os.environ.get("MODE", "web")
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8000"))
    if mode == "gateway":
        app = create_gateway()
    elif mode == "web":
        app = create_app()
    else:
        raise SystemExit(f"未知 MODE={mode!r}，应为 web 或 gateway")
    app.run(host=host, port=port)


if __name__ == "__main__":
    main()
