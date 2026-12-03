"""Serve the local daily task console, or supervise a single detached task."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

KIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(KIT / "template"))
from evaluation.control import daily_console as tasks
from evaluation.control import console_explorer as explorer
from evaluation.sut.explorer_backends import BackendError, local_url
from daily_report import DATASET_LABELS, TASK_FAMILY_LABELS
from daily_summary import build_task_comparison, render_daily_summary_html

ASSETS = Path(__file__).with_name("console-ui")
STATIC = {"/": ("index.html", "text/html"), "/console.css": ("console.css", "text/css"),
          "/console.js": ("console.js", "text/javascript"),
          "/plugin-canvas.js": ("plugin-canvas.js", "text/javascript"),
          "/plugin-canvas.css": ("plugin-canvas.css", "text/css"),
          "/sample-editor.js": ("sample-editor.js", "text/javascript"),
          "/memory-editor.js": ("memory-editor.js", "text/javascript")}
STATIC.update({"/explorer": ("explorer/index.html", "text/html"),
               "/explorer/app.js": ("explorer/app.js", "text/javascript"),
               "/explorer/style.css": ("explorer/style.css", "text/css")})


class Handler(BaseHTTPRequestHandler):
    def respond(self, code, content, content_type="application/json", *, report=False, explorer_page=False):
        data = content if isinstance(content, bytes) else json.dumps(content, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", content_type + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        csp = ("sandbox allow-scripts; default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; img-src data:; frame-ancestors 'self'"
               if report else "default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'")
        if explorer_page:
            csp = "default-src 'self'; object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'self'"
        self.send_header("Content-Security-Policy", csp)
        self.end_headers()
        self.wfile.write(data)

    def dispatch(self, post=False):
        try:
            host = self.headers.get("Host", "")
            port = self.server.server_port
            if host not in {f"127.0.0.1:{port}", f"localhost:{port}"}:
                return self.respond(403, {"error": "仅限本机访问"})
            url = urlsplit(self.path)
            path = url.path
            if path.startswith(("/explorer", "/api/explorer")) and self.headers.get("Origin") not in (None, "http://" + host):
                return self.respond(403, {"error": "仅限本机同源页面"})
            if post:
                if self.headers.get("Origin") != "http://" + host or self.headers.get_content_type() != "application/json":
                    return self.respond(403, {"error": "仅接受本机页面提交的 JSON"})
                length = int(self.headers.get("Content-Length") or 0)
                if not 0 < length <= 32768:
                    return self.respond(413, {"error": "无效的请求长度"})
                body = json.loads(self.rfile.read(length))
                if not isinstance(body, dict):
                    raise ValueError("请求必须为对象")
            if not post and path in STATIC:
                name, mime = STATIC[path]
                return self.respond(200, (ASSETS / name).read_bytes(), mime, explorer_page=path == "/explorer")
            root = self.server.task_root
            if post and path == "/api/memory-profile/convert":
                return self.respond(200, tasks.sdk.convert(body))
            if post and path == "/api/memory-config/validate":
                return self.respond(200, tasks.validate_memory_config(body))
            if path.startswith("/api/explorer"):
                return self.explorer(path, dict(parse_qsl(url.query)), body if post else None)
            if path == "/api/cache-defaults":
                policy = tasks.update_cache_default(root, body) if post else tasks.cache_defaults(root)
                return self.respond(200, policy)
            if not post and path == "/api/cache-usage":
                return self.respond(200, tasks.cache_usage(root, self.server.bench))
            if not post and path == "/api/defaults":
                return self.respond(200, {**tasks.defaults(self.server.bench, cache=tasks.cache_defaults(root)),
                                         "revision": self.server.revision, "tags": self.server.tags,
                                         "dataset_labels": DATASET_LABELS, "family_labels": TASK_FAMILY_LABELS,
                                         "sdk_profile": tasks.sdk.catalog(), "key_available": bool(self.server.credential)})
            if path == "/api/tasks":
                if post:
                    return self.respond(201, tasks.create(root, body, self.server.bench))
                rows = [tasks.inspect_task(p.parent) for p in root.glob("*/task.json") if tasks.ID.fullmatch(p.parent.name)]
                return self.respond(200, sorted(rows, key=lambda t: (t["created"], t["id"]), reverse=True))
            match = re.fullmatch(r"/comparisons/([a-f0-9]{32})/([a-f0-9]{32})", path)
            if not post and match:
                selected = []
                for ident in match.groups():
                    folder = tasks.task_dir(root, ident)
                    task = tasks.read_task(folder)
                    if not task["has_report"]:
                        raise FileNotFoundError("任务尚未生成报告")
                    selected.append((ident, task["config"]["name"], folder / "run"))
                summary = build_task_comparison(selected)
                return self.respond(200, render_daily_summary_html(summary).encode(), "text/html", report=True)
            match = re.fullmatch(r"/reports/([a-f0-9]{32})(?:/daily_eval_report\.(html|json|md))?", path)
            if not post and match:
                folder = tasks.task_dir(root, match[1])
                ext = match[2] or "html"
                mime = {"html": "text/html", "md": "text/plain", "json": "application/json"}[ext]
                return self.respond(200, (folder / "run" / f"daily_eval_report.{ext}").read_bytes(), mime, report=True)
            match = re.fullmatch(r"/api/tasks/([a-f0-9]{32})(?:/(save|start))?", path)
            if match:
                folder = tasks.task_dir(root, match[1])
                if not post and not match[2]:
                    return self.respond(200, tasks.inspect_task(folder))
                if post and match[2] == "save":
                    return self.respond(200, tasks.save(folder, body, self.server.bench))
                if post and match[2] == "start":
                    config = tasks.config_from_json(body.get("config"), self.server.bench)
                    key = body.get("key") or ""
                    if not isinstance(key, str) or len(key) > 2048 or any(ord(c) < 32 for c in key):
                        raise ValueError("API Key 格式无效")
                    endpoint = (tasks.sdk.llm_endpoint(config["sdk_profile"], config["endpoint"], os.environ)
                                if config.get("sdk_profile") else config["endpoint"])
                    if not key and endpoint == tasks.DEFAULT["endpoint"]:
                        key = self.server.credential
                    keys = body.get("service_keys") or {}
                    if (not isinstance(keys, dict) or set(keys) - {"embedding", "reranker"} or
                        any(not isinstance(v, str) or len(v) > 2048 or any(ord(c) < 32 for c in v) for v in keys.values())):
                        raise ValueError("服务凭据格式无效")
                    return self.respond(202, tasks.start(folder, Path(__file__).resolve(), key,
                                                        self.server.bench, config, self.server.sut, self.server.revision,
                                                        service_keys=keys))
            self.respond(404, {"error": "页面不存在"})
        except FileNotFoundError:
            self.respond(404, {"error": "所选任务、记录或资源尚不存在"})
        except BackendError as exc:
            self.respond(503, {"error": str(exc)})
        except tasks.Conflict as exc:
            self.respond(409, {"error": str(exc)})
        except (ValueError, TypeError, KeyError) as exc:
            self.respond(400, {"error": str(exc)})
        except (OSError, subprocess.CalledProcessError):
            self.respond(500, {"error": "本机任务存储或执行进程不可用"})

    def explorer(self, path, params, body):
        root = self.server.task_root
        mcp = getattr(self.server, "explorer_mcp", "")
        if path == "/api/explorer" and body is None:
            return self.respond(200, {"tasks": explorer.task_catalog(root), "mcp": bool(mcp)})
        match = re.fullmatch(r"/api/explorer/([0-9a-f]{32})/stores", path)
        if match and body is None:
            return self.respond(200, explorer.store_catalog(tasks.task_dir(root, match[1])))
        match = re.fullmatch(r"/api/explorer/(mcp|[0-9a-f]{32}/(?:[0-9a-f]{64}|logs-only))/([a-z]+)", path)
        if not match or (match[2] == "logs") != (body is None):
            return self.respond(404, {"error": "未知的浏览器接口"})
        source, operation = match.groups()
        if source == "mcp":
            status, result = explorer.mcp_read(mcp, operation, body, params, self.headers.get("Authorization"))
            return self.respond(status, result)
        ident, store = source.split("/")
        folder = tasks.task_dir(root, ident)
        if operation == "logs":
            return self.respond(200, explorer.log_page(folder, params))
        return self.respond(200, explorer.task_read(folder, store, operation, body))

    def do_GET(self):
        self.dispatch()

    def do_POST(self):
        self.dispatch(post=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", nargs="?", choices=["serve", "worker"], default="serve")
    parser.add_argument("--port", type=int, default=8744)
    parser.add_argument("--root", type=Path, default=KIT / "work/console-tasks")
    parser.add_argument("--bench", type=Path, default=Path(os.environ.get("DAILY_BENCH_ROOT", "/Volumes/data1/agent-memory-daily-bench")))
    parser.add_argument("--sut", type=Path, required=True, help="Clean Agent Memory source checkout")
    parser.add_argument("--task-dir", type=Path)
    parser.add_argument("--ask-key", action="store_true", help="Read a credential for the default endpoint without echo")
    parser.add_argument("--explorer-mcp-url", help="Optional loopback HTTP origin of an active upstream MCP Explorer")
    args = parser.parse_args()
    bench = args.bench.resolve()
    sut = args.sut.resolve()
    if args.action == "worker":
        return tasks.execute(args.task_dir.resolve(), KIT, bench, sut)
    os.umask(0o077)
    root = args.root.resolve()
    root.mkdir(mode=0o700, exist_ok=True, parents=True)
    revision = tasks.sut_revision(sut)
    key = getpass.getpass("Default provider key: ") if args.ask_key else ""
    with ThreadingHTTPServer(("127.0.0.1", args.port), Handler) as http:
        http.task_root, http.bench, http.sut, http.revision, http.credential = root, bench, sut, revision, key
        http.tags = tasks.sut_tags(sut, revision)
        http.explorer_mcp = local_url(args.explorer_mcp_url, "http") if args.explorer_mcp_url else ""
        print(f"http://127.0.0.1:{http.server_port}/   Agent Memory {revision}", flush=True)
        http.serve_forever()


if __name__ == "__main__":
    raise SystemExit(main())
