"""Loopback-only dashboard. GET is read-only; explicit same-origin POSTs draft/enqueue tasks."""

import datetime as dt
import json
import re
import secrets
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from activity import recent_events
from budget import encoding, file_rows
from limits import project_windows
from settings import apply_settings, catalog, get_settings
from usage import rows, totals
from wf import (
    CFG,
    ROOT,
    RT,
    WF,
    add_task,
    draft_task,
    metas,
    read,
    requirements_history,
    return_task,
    revise_task,
    validate_draft,
)

CSRF_TOKEN = secrets.token_urlsafe(32)
MAX_BODY_BYTES = 262144


def snapshot():
    files = file_rows(ROOT, WF, CFG)
    sessions = []
    for p in sorted((RT / "sessions").glob("*.json")):
        try:
            s = read(p)
            if s:
                last = s.get("last_activity_at")
                if last:
                    try:
                        elapsed = max(
                            0,
                            (
                                dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(last)
                            ).total_seconds(),
                        )
                        s["activity_age_seconds"] = int(elapsed)
                        s["inactive_warning"] = bool(
                            s.get("active")
                            and elapsed >= CFG["monitor"]["inactivity_warning_seconds"]
                        )
                    except (ValueError, TypeError):
                        pass
                sessions.append(s)
        except (OSError, ValueError):
            pass
    try:
        windows = project_windows(read(RT / "limits.json", {}), sessions, int(time.time()))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        windows = {}
    for session in sessions:
        for thread in session.get("threads", {}).values():
            thread.pop("token_samples", None)
    records = list(rows(sessions))
    observed = sum(1 for s in sessions for t in s.get("threads", {}).values() if t.get("total"))
    return {
        "project": ROOT.name,
        "limit_windows": windows,
        "tasks": metas(),
        "files": files,
        "sessions": sessions,
        "totals": totals(records),
        "usage_records": records,
        "observed_threads": observed,
        "tokenizer": CFG["monitor"]["encoding"] + " (proxy)"
        if encoding(CFG["monitor"]["encoding"])
        else "UTF-8 bytes / 4 (rough estimate)",
        "context": CFG["context"],
        "warning_percent": CFG["monitor"]["warning_percent"],
        "refresh_seconds": CFG["monitor"]["refresh_seconds"],
        "csrf_token": CSRF_TOKEN,
        "activity_events": recent_events(RT),
        "inactivity_warning_seconds": CFG["monitor"]["inactivity_warning_seconds"],
        "analysis_model": CFG["master"]["model"] or "default",
        "analysis_effort": CFG["master"]["effort"] or "default",
    }


class Handler(BaseHTTPRequestHandler):
    def _local(self):
        return self.headers.get("Host", "").split(":")[0] in {"127.0.0.1", "localhost"}

    def _respond(self, status, body, typ="application/json; charset=utf-8"):
        if isinstance(body, dict):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", typ)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; style-src 'self'; script-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
        )
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        # Host + origin + unguessable same-origin token: no CSRF or DNS-rebinding writes.
        expected = "http://" + self.headers.get("Host", "")
        token = self.headers.get("X-Workflow-CSRF", "")
        if (
            not self._local()
            or self.headers.get("Origin") != expected
            or not secrets.compare_digest(token, CSRF_TOKEN)
            or self.headers.get("Sec-Fetch-Site", "same-origin") != "same-origin"
        ):
            self._respond(403, {"error": "Запрос отклонён: требуется локальная страница дашборда."})
            return
        if self.path not in (
            "/api/analyze",
            "/api/tasks",
            "/api/revise",
            "/api/return",
            "/api/settings",
            "/api/models",
        ):
            self._respond(404, {"error": "Неизвестный адрес."})
            return
        if self.headers.get_content_type() != "application/json":
            self._respond(415, {"error": "Ожидается JSON."})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= MAX_BODY_BYTES:
                raise ValueError("Invalid request size")
            data = json.loads(self.rfile.read(length))
            if not isinstance(data, dict):
                raise ValueError("Expected JSON object")
            if self.path == "/api/analyze":
                draft = draft_task(data.get("request"), data.get("task_id"))
                self._respond(200, {"draft": draft})
            elif self.path == "/api/tasks":
                task = validate_draft(data)
                id_ = add_task(
                    task["title"],
                    task["body"],
                    task["priority"],
                    task["depends_on"],
                    task.get("human_description"),
                )
                self._respond(201, {"id": id_})
            elif self.path == "/api/revise":
                m = revise_task(
                    data.get("task_id"),
                    data,
                    data.get("expected_version"),
                    data.get("clarification"),
                )
                self._respond(200, {"id": m["id"], "version": m["requirements_version"]})
            elif self.path == "/api/return":
                m = return_task(data.get("task_id"), data.get("reason"))
                self._respond(200, {"id": m["id"], "status": m["status"]})
            elif self.path == "/api/settings":
                self._respond(200, apply_settings(data.get("settings"), data.get("revision")))
            elif self.path == "/api/models":
                self._respond(200, {"models": catalog()})
        except (ValueError, TypeError, KeyError) as exc:
            self._respond(400, {"error": str(exc)[:500]})
        except RuntimeError as exc:
            status = 409 if str(exc).startswith("Busy or stale lock") else 502
            self._respond(status, {"error": str(exc)[:500]})
        except OSError:
            self._respond(500, {"error": "Ошибка локальной файловой системы."})

    def do_GET(self):
        if not self._local():
            self.send_error(403)
            return
        routes = {
            "/": ("index.html", "text/html; charset=utf-8"),
            "/style.css": ("style.css", "text/css; charset=utf-8"),
            "/app.js": ("app.js", "text/javascript; charset=utf-8"),
        }
        try:
            if self.path == "/api/settings":
                self._respond(200, get_settings())
                return
            version_match = re.fullmatch(r"/api/tasks/([0-9]{4,8})/versions", self.path)
            if version_match:
                try:
                    self._respond(200, {"versions": requirements_history(version_match.group(1))})
                except ValueError as exc:
                    self._respond(404, {"error": str(exc)})
                return
            if self.path == "/api/status":
                body = json.dumps(snapshot(), ensure_ascii=False).encode("utf-8")
                typ = "application/json; charset=utf-8"
            elif self.path in routes:
                name, typ = routes[self.path]
                body = (WF / "dashboard" / name).read_bytes()
            else:
                self.send_error(404)
                return
            self._respond(200, body, typ)
        except (OSError, ValueError):
            self.send_error(500, "Snapshot temporarily unavailable")

    def log_message(self, *a):
        pass


def serve(port):
    http = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"Dashboard: http://127.0.0.1:{http.server_port}", flush=True)
    try:
        http.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        http.server_close()
