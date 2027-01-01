# coding=utf-8
"""
集合看板 HTTP 服务

基于标准库 http.server：
- /api/*     只读 JSON API
- /board/*   看板前端静态资源
- 其余路径   回退到 output/ 静态文件（兼容原 HTML 报告托管）
"""

from __future__ import annotations

import json
import mimetypes
import os
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, unquote, urlparse

from trendradar.web.service import BoardService, _project_root
from trendradar.web.config_edit import ConfigEditError


def _json_bytes(data, status: int = 200) -> tuple[int, bytes, str]:
    body = json.dumps(data, ensure_ascii=False, default=str).encode("utf-8")
    return status, body, "application/json; charset=utf-8"


class BoardRequestHandler(BaseHTTPRequestHandler):
    """请求处理器（由 create_handler 工厂注入依赖）"""

    service: BoardService
    board_dir: Path
    output_dir: Path
    board_enabled: bool = True

    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args) -> None:
        # 精简访问日志
        print(f"[board] {self.address_string()} {fmt % args}")

    def _send(self, status: int, body: bytes, content_type: str, extra_headers=None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_file(self, path: Path, download_name: Optional[str] = None) -> None:
        if not path.exists() or not path.is_file():
            self._send(404, b"Not Found", "text/plain; charset=utf-8")
            return
        # 路径穿越防护
        try:
            path.resolve().relative_to(path.parent.resolve())
        except ValueError:
            self._send(403, b"Forbidden", "text/plain; charset=utf-8")
            return

        data = path.read_bytes()
        ctype, _ = mimetypes.guess_type(str(path))
        if not ctype:
            ctype = "application/octet-stream"
        if ctype.startswith("text/") or ctype in (
            "application/javascript",
            "application/json",
            "image/svg+xml",
        ):
            if "charset" not in ctype:
                ctype = f"{ctype}; charset=utf-8"
        headers = {}
        if download_name:
            headers["Content-Disposition"] = f'inline; filename="{download_name}"'
        self._send(200, data, ctype, headers)

    def _safe_join(self, base: Path, rel: str) -> Optional[Path]:
        rel = unquote(rel).lstrip("/")
        if not rel or ".." in rel.split("/"):
            candidate = base
        else:
            candidate = (base / rel).resolve()
        try:
            candidate.relative_to(base.resolve())
        except ValueError:
            return None
        return candidate

    def do_HEAD(self) -> None:
        self.do_GET()

    def _read_json_body(self) -> dict:
        length = int(self.headers.get("Content-Length", 0) or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError as e:
            raise ValueError(f"无效 JSON: {e}") from e

    def do_PUT(self) -> None:
        self._handle_write("PUT")

    def do_POST(self) -> None:
        self._handle_write("POST")

    def _handle_write(self, method: str) -> None:
        parsed = urlparse(self.path)
        path = parsed.path or "/"
        if not path.startswith("/api/"):
            self._send(405, b"Method Not Allowed", "text/plain; charset=utf-8")
            return
        try:
            self._handle_api_write(path, method)
        except ConfigEditError as e:
            status, body, ctype = _json_bytes(
                {"success": False, "error": str(e)}, status=e.status
            )
            self._send(status, body, ctype)
        except ValueError as e:
            status, body, ctype = _json_bytes(
                {"success": False, "error": str(e)}, status=400
            )
            self._send(status, body, ctype)
        except Exception as e:
            traceback.print_exc()
            status, body, ctype = _json_bytes(
                {"success": False, "error": str(e)}, status=500
            )
            self._send(status, body, ctype)

    def _handle_api_write(self, path: str, method: str) -> None:
        route = path[len("/api/") :].rstrip("/")

        if route == "config/patch" and method == "POST":
            body = self._read_json_body()
            patch = body.get("patch") if isinstance(body.get("patch"), dict) else body
            data = {"success": True, "data": self.service.patch_config(patch)}
            status, body_bytes, ctype = _json_bytes(data)
            self._send(status, body_bytes, ctype)
            return

        if route.startswith("config/files/") and method == "PUT":
            file_id = unquote(route[len("config/files/") :])
            payload = self._read_json_body()
            content = payload.get("content")
            if content is None:
                raise ValueError("缺少 content 字段")
            data = {
                "success": True,
                "data": self.service.save_config_file(file_id, str(content)),
            }
            status, body_bytes, ctype = _json_bytes(data)
            self._send(status, body_bytes, ctype)
            return

        status, body_bytes, ctype = _json_bytes(
            {"success": False, "error": f"不支持: {method} {route}"}, status=404
        )
        self._send(status, body_bytes, ctype)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path or "/"

        try:
            if path.startswith("/api/"):
                self._handle_api(path, parsed)
                return

            if path == "/board" or path.startswith("/board/"):
                if not self.board_enabled:
                    self._send(404, b"Board disabled", "text/plain; charset=utf-8")
                    return
                self._handle_board(path)
                return

            # 静态报告：output/
            self._handle_output(path)
        except Exception as e:
            traceback.print_exc()
            status, body, ctype = _json_bytes(
                {"success": False, "error": str(e)}, status=500
            )
            self._send(status, body, ctype)

    def _handle_api(self, path: str, parsed) -> None:
        qs = parse_qs(parsed.query)
        def one(name: str, default: str = "") -> str:
            vals = qs.get(name)
            return vals[0] if vals else default

        def flag(name: str) -> bool:
            v = one(name, "").lower()
            return v in ("1", "true", "yes", "on")

        route = path[len("/api/") :].rstrip("/")

        if route == "health":
            data = {"success": True, **self.service.health()}
            status, body, ctype = _json_bytes(data)
            self._send(status, body, ctype)
            return

        if route == "collection":
            data = {"success": True, "data": self.service.get_collection()}
            status, body, ctype = _json_bytes(data)
            self._send(status, body, ctype)
            return

        if route == "config":
            data = {"success": True, "data": self.service.get_config_view()}
            status, body, ctype = _json_bytes(data)
            self._send(status, body, ctype)
            return

        if route == "config/files":
            data = {
                "success": True,
                "edit_enabled": self.service.config_edit_enabled(),
                "files": self.service.list_config_files(),
            }
            status, body, ctype = _json_bytes(data)
            self._send(status, body, ctype)
            return

        if route.startswith("config/files/"):
            file_id = unquote(route[len("config/files/") :])
            data = {"success": True, "data": self.service.get_config_file(file_id)}
            status, body, ctype = _json_bytes(data)
            self._send(status, body, ctype)
            return

        if route == "dates":
            data = {"success": True, "dates": self.service.list_dates(), "today": self.service._today()}
            status, body, ctype = _json_bytes(data)
            self._send(status, body, ctype)
            return

        if route == "runtime":
            data = {
                "success": True,
                "data": self.service.get_runtime(one("date") or None),
            }
            status, body, ctype = _json_bytes(data)
            self._send(status, body, ctype)
            return

        if route == "schedule/today":
            data = {"success": True, "data": self.service.get_schedule_today()}
            status, body, ctype = _json_bytes(data)
            self._send(status, body, ctype)
            return

        if route == "content":
            platforms = one("platforms")
            platform_list = (
                [p.strip() for p in platforms.split(",") if p.strip()]
                if platforms
                else None
            )
            data = {
                "success": True,
                "data": self.service.get_content(
                    date=one("date") or None,
                    region=one("region", "hotlist"),
                    group_by=one("group_by", "keyword"),
                    q=one("q"),
                    platforms=platform_list,
                    new_only=flag("new_only"),
                    limit=int(one("limit", "100") or 100),
                    offset=int(one("offset", "0") or 0),
                ),
            }
            status, body, ctype = _json_bytes(data)
            self._send(status, body, ctype)
            return

        status, body, ctype = _json_bytes(
            {"success": False, "error": f"Unknown API: {route}"}, status=404
        )
        self._send(status, body, ctype)

    def _handle_board(self, path: str) -> None:
        rel = path[len("/board") :].lstrip("/")
        if not rel or rel.endswith("/"):
            rel = (rel or "") + "index.html"
        # SPA：未知路径回退 index.html（hash 路由其实不需要，但保留）
        target = self._safe_join(self.board_dir, rel)
        if target is None:
            self._send(403, b"Forbidden", "text/plain; charset=utf-8")
            return
        if not target.exists() or not target.is_file():
            # 非资源请求回退到 index
            if "." not in Path(rel).name:
                target = self.board_dir / "index.html"
            else:
                self._send(404, b"Not Found", "text/plain; charset=utf-8")
                return
        self._send_file(target)

    def _handle_output(self, path: str) -> None:
        if path == "/":
            # 优先最新报告，否则引导到看板
            index = self.output_dir / "index.html"
            if index.exists():
                self._send_file(index)
                return
            # 重定向到看板
            body = b""
            self.send_response(302)
            self.send_header("Location", "/board/")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        rel = path.lstrip("/")
        target = self._safe_join(self.output_dir, rel)
        if target is None:
            self._send(403, b"Forbidden", "text/plain; charset=utf-8")
            return
        if target.is_dir():
            index = target / "index.html"
            if index.exists():
                self._send_file(index)
                return
            # 简单目录列表（只列文件名）
            names = sorted(p.name for p in target.iterdir())
            html = "<html><body><h1>Index of {}</h1><ul>{}</ul></body></html>".format(
                path,
                "".join(f'<li><a href="{n}">{n}</a></li>' for n in names),
            ).encode("utf-8")
            self._send(200, html, "text/html; charset=utf-8")
            return
        self._send_file(target)


def create_handler(service: BoardService, board_dir: Path, output_dir: Path, board_enabled: bool):
    class BoundHandler(BoardRequestHandler):
        pass

    BoundHandler.service = service
    BoundHandler.board_dir = board_dir
    BoundHandler.output_dir = output_dir
    BoundHandler.board_enabled = board_enabled
    return BoundHandler


def run_server(
    host: str = "0.0.0.0",
    port: Optional[int] = None,
    project_root: Optional[Path] = None,
) -> None:
    root = Path(project_root) if project_root else _project_root()
    port = int(port or os.environ.get("WEBSERVER_PORT", "8080"))
    board_enabled = os.environ.get("BOARD_ENABLED", "true").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )

    service = BoardService(root)
    board_dir = root / "board"
    output_dir = service._data_dir()
    output_dir.mkdir(parents=True, exist_ok=True)

    if board_enabled and not (board_dir / "index.html").exists():
        print(f"[board] 警告: 看板前端不存在: {board_dir / 'index.html'}")

    handler = create_handler(service, board_dir, output_dir, board_enabled)

    # Windows 上默认 allow_reuse_address=True 会让多个进程同时绑同一端口，
    # Ctrl+C 残留旧进程时新服务仍能“启动”，请求却打到读库异常的僵尸进程。
    class BoardHTTPServer(ThreadingHTTPServer):
        allow_reuse_address = False

    try:
        server = BoardHTTPServer((host, port), handler)
    except OSError as e:
        raise SystemExit(
            f"[board] 无法绑定 {host}:{port}（{e}）。\n"
            f"[board] 请先结束占用该端口的旧 python -m trendradar.web 进程后再启动。"
        ) from e

    def _log(msg: str) -> None:
        print(msg, flush=True)

    _log(f"[board] TrendRadar Web 服务已启动")
    _log(f"[board] 端口: {port}")
    _log(f"[board] 项目根目录: {root}")
    _log(f"[board] 报告目录: {output_dir}")
    _log(f"[board] 看板: http://127.0.0.1:{port}/board/")
    _log(f"[board] API:  http://127.0.0.1:{port}/api/health")
    _log(f"[board] 报告: http://127.0.0.1:{port}/")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[board] 正在关闭...")
    finally:
        server.server_close()
