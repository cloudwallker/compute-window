"""HTTP entry point for the single-day Compute Window planning workspace."""
import argparse
import json
import logging
import re
import sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from compute_window import CapacityStore, DomainError
from planning_agent import propose

STATIC = Path(__file__).resolve().parent / "static"
ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/static/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/static/maintenance.js": ("maintenance.js", "text/javascript; charset=utf-8"),
    "/static/styles.css": ("styles.css", "text/css; charset=utf-8"),
}
MAX_BODY = 16 * 1024


class RequestError(Exception):
    def __init__(self, status, message):
        self.status = status
        super().__init__(message)


class CapacityServer(ThreadingHTTPServer):
    request_queue_size = 64

    def __init__(self, address, store):
        self.store = store
        super().__init__(address, Handler)


class Handler(BaseHTTPRequestHandler):
    server_version = "ComputeWindow/1"

    def log_request(self, code="-", size="-"):
        logging.getLogger("compute_window.http").info("%s %s %s", self.command, self.path, code)

    def setup(self):
        super().setup()
        self.connection.settimeout(15)

    def send_content(self, status, content_type, body):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, status, payload):
        self.send_content(status, "application/json; charset=utf-8",
                          json.dumps(payload, ensure_ascii=False).encode("utf-8"))

    def read_object(self):
        if self.headers.get("Transfer-Encoding"):
            raise RequestError(400, "请求需提供固定正文长度。")
        raw_length = self.headers.get("Content-Length")
        if raw_length is None or raw_length == "0":
            raise RequestError(400, "请提交 JSON 对象。")
        try:
            length = int(raw_length)
        except ValueError:
            raise RequestError(400, "正文长度无效。") from None
        if length < 0 or length > MAX_BODY:
            raise RequestError(413, "请求正文超出允许范围。")
        # Consume the bounded body before replying. Closing a socket with unread
        # request data can discard the error response on some TCP stacks.
        try:
            body = self.rfile.read(length)
        except TimeoutError:
            raise RequestError(408, "接收请求正文超时。") from None
        if len(body) != length:
            raise RequestError(400, "请求正文不完整。")
        if self.headers.get_content_type() != "application/json":
            raise RequestError(415, "请求需使用 application/json。")
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeError, ValueError, RecursionError):
            raise RequestError(400, "正文不是有效的 UTF-8 JSON。") from None
        if not isinstance(payload, dict):
            raise RequestError(400, "请求正文应为 JSON 对象。")
        return payload

    def do_GET(self):
        self.handle_route("GET")

    def do_POST(self):
        self.handle_route("POST")

    def handle_route(self, method):
        try:
            self.route(method, urlsplit(self.path).path)
        except (RequestError, DomainError) as exc:
            self.send_json(exc.status, {"error": str(exc)})
        except sqlite3.OperationalError:
            logging.exception("Database operation failed")
            self.send_json(503, {"error": "暂时无法读取或写入容量数据，请稍后再试。"})

    def route(self, method, path):
        if method == "GET":
            if path in ASSETS:
                filename, mime = ASSETS[path]
                self.send_content(200, mime, (STATIC / filename).read_bytes())
                return
            receipt = re.fullmatch(r"/api/reservations/([\w-]+)", path, re.ASCII)
            if receipt:
                self.send_json(200, self.server.store.reservation(receipt.group(1)))
                return
            if path == "/api/board":
                self.send_json(200, self.server.store.board())
                return
        if method == "POST":
            if path == "/api/maintenance/preview":
                self.send_json(200, self.server.store.preview_maintenance(self.read_object()))
                return
            if path == "/api/maintenance":
                result = self.server.store.schedule_maintenance(self.read_object())
                self.send_json(200 if result["replayed"] else 201, result)
                return
            finish = re.fullmatch(r"/api/maintenance/([\w-]+)/finish", path, re.ASCII)
            if finish:
                if self.read_object():
                    raise RequestError(400, "结束维护请提交空 JSON 对象。")
                self.send_json(200, self.server.store.finish_maintenance(finish.group(1)))
                return
            if path == "/api/plans":
                self.send_json(200, propose(self.server.store, self.read_object()))
                return
            if path == "/api/reservations":
                result = self.server.store.confirm(self.read_object())
                self.send_json(200 if result["replayed"] else 201, result)
                return
            if path == "/api/waitlist":
                result = self.server.store.join_waitlist(self.read_object())
                self.send_json(200 if result["replayed"] else 201, result)
                return
            cancel = re.fullmatch(r"/api/waitlist/([\w-]+)/cancel", path, re.ASCII)
            if cancel:
                if self.read_object():
                    raise RequestError(400, "撤回候补请提交空 JSON 对象。")
                self.send_json(200, self.server.store.cancel_waitlist(cancel.group(1)))
                return
            release = re.fullmatch(r"/api/reservations/([\w-]+)/release", path, re.ASCII)
            if release:
                if self.read_object():
                    raise RequestError(400, "释放预约请提交空 JSON 对象。")
                self.send_json(200, self.server.store.release(release.group(1)))
                return
        raise RequestError(404, "未找到该接口或页面。")


def make_server(database, host="127.0.0.1", port=8080):
    return CapacityServer((host, port), CapacityStore(database))


def main():
    parser = argparse.ArgumentParser(description="算窗 GPU 算力预约工作台")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--db", type=Path, default=Path("data/compute-window.sqlite3"))
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    args.db.parent.mkdir(parents=True, exist_ok=True)
    with make_server(args.db, args.host, args.port) as server:
        print(f"Compute Window: http://{args.host}:{server.server_port}/", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
