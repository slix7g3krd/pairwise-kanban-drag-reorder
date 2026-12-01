"""密码管理器修复演示的零依赖本地服务器。

用法（仓库根目录）::

    python3 -m web.serve_login [--host 127.0.0.1] [--port 8765]

- ``GET  /login.html``        六项修复演示页面（web/static 为静态根）
- ``POST /api/login``         演示鉴权：按 form_id 校验演示账号，
                              成功返回 200 + {"ok": true}，失败 401。
- ``GET  /api/health``        健康检查。

前端在没有服务器（直接 file:// 打开）时会自动降级到内置模拟鉴权。
"""

from __future__ import annotations

import argparse
import json
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

STATIC_DIR = Path(__file__).resolve().parent / "static"

# 与 web/static/login.js 中 MockAuth.accounts 保持一致。
DEMO_ACCOUNTS: dict[str, dict[str, str]] = {
    "app-a-login": {
        "demo@example.com": "kanban-demo-2026",
    },
    "app-b-login": {
        "demo@example.com": "workbench-demo-2026",
    },
}


class LoginDemoHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(STATIC_DIR), **kwargs)

    # 静默默认访问日志（需要时可注释掉下面这行恢复日志）。
    def log_message(self, fmt, *args):  # noqa: D401
        return

    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path == "/api/health":
            self._send_json(200, {"ok": True, "static": str(STATIC_DIR)})
            return
        if path == "/" or path == "/index.html":
            # 根路径直接落到演示页。
            self.path = "/login.html"
        return super().do_GET()

    def do_POST(self):  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path != "/api/login":
            self._send_json(404, {"ok": False, "error": "not_found"})
            return

        try:
            length = int(self.headers.get("Content-Length", 0) or 0)
            raw = self.rfile.read(length) if length > 0 else b"{}"
            payload = json.loads(raw.decode("utf-8") or "{}")
            if not isinstance(payload, dict):
                raise ValueError("payload not object")
        except (ValueError, UnicodeDecodeError):
            self._send_json(400, {"ok": False, "error": "invalid_json"})
            return

        form_id = str(payload.get("form_id") or "")
        username = str(payload.get("username") or "")
        password = str(payload.get("password") or "")
        accounts = DEMO_ACCOUNTS.get(form_id)
        ok = bool(accounts and accounts.get(username) == password)

        self._send_json(200 if ok else 401, {
            "ok": ok,
            "form_id": form_id,
            "username": username,
            "app": form_id.removesuffix("-login") if form_id.endswith("-login") else None,
            "saved_by_gate": ok,  # 只有成功时前端才会走保存判定
        })


def main() -> int:
    parser = argparse.ArgumentParser(description="密码管理器修复演示服务器")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()

    if not STATIC_DIR.is_dir():
        raise SystemExit(f"静态目录不存在: {STATIC_DIR}")

    server = ThreadingHTTPServer((args.host, args.port), LoginDemoHandler)
    url = f"http://{args.host}:{args.port}/login.html"
    print(f"密码管理器修复演示已启动: {url}")
    print("按 Ctrl+C 停止。")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止。")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
