#!/usr/bin/env python3
"""Krutikov Lab — pixel office.

Tiny stdlib HTTP server: serves the static pixel office page and a JSON
`/api/state` built from Hermes Agent's SQLite state databases (read-only).

Hermes home is mounted at $HERMES_MOUNT (default /hermes):
  /hermes/state.db                    — default profile (Donna)
  /hermes/profiles/<profile>/state.db — named agent profiles
"""
import json
import os
import sqlite3
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERMES = Path(os.environ.get("HERMES_MOUNT", "/hermes"))
STATIC = Path(__file__).resolve().parent / "static"
PORT = int(os.environ.get("PORT", "3000"))

WORKING_S = 180      # activity newer than this => "working"
WAITING_S = 1800     # activity newer than this => "waiting", otherwise "offline"
MAX_INTERNS = 3

AGENTS = [
    {"id": "harvey", "profile": "harvey-spektr", "name": "Харви Спектер", "role": "Стратегия и продажи"},
    {"id": "donna", "profile": "default", "name": "Донна Полсен", "role": "COO · Chief of Staff"},
    {"id": "louis", "profile": "louis-litt", "name": "Луис Литт", "role": "Финансы и NocoDB"},
    {"id": "rachel", "profile": "rachel-zain", "name": "Рэйчел Зейн", "role": "ТЗ и сметы"},
    {"id": "benjamin", "profile": "benjamin", "name": "Бенджамин", "role": "CTO, разработка"},
    {"id": "katrina", "profile": "katrina-bennet", "name": "Катрина Беннет", "role": "SMM и контент"},
]

_cache = {"t": 0.0, "v": None}


def db_path(profile: str) -> Path:
    if profile == "default":
        return HERMES / "state.db"
    return HERMES / "profiles" / profile / "state.db"


def _connect(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=1.5)
    con.row_factory = sqlite3.Row
    return con


def _latest_session(profile: str):
    """Latest root-level session of a profile (or None)."""
    path = db_path(profile)
    if not path.is_file():
        return None
    try:
        con = _connect(path)
        try:
            row = con.execute(
                "SELECT id, title, source, last_activity_at, last_activity_description, "
                "       started_at, ended_at, message_count, tool_call_count "
                "FROM sessions "
                "WHERE archived = 0 AND parent_session_id IS NULL "
                "ORDER BY COALESCE(last_activity_at, started_at, 0) DESC LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            active = con.execute(
                "SELECT 1 FROM session_admissions "
                "WHERE target_session_id = ? AND status = 'started' LIMIT 1",
                (row["id"],),
            ).fetchone() is not None
        finally:
            con.close()
    except sqlite3.Error:
        return None
    ts = row["last_activity_at"] or row["started_at"] or 0
    return {
        "id": row["id"],
        "title": row["title"] or "",
        "source": row["source"] or "",
        "ts": float(ts),
        "activity": row["last_activity_description"] or "",
        "active": bool(active),
        "ended": row["ended_at"] is not None,
    }


def _child_sessions():
    """Recent delegated / child sessions across all profile DBs."""
    out = []
    paths = [db_path("default")] + [db_path(a["profile"]) for a in AGENTS if a["profile"] != "default"]
    seen = set()
    for path in paths:
        if not path.is_file():
            continue
        tag = "default" if path == db_path("default") else path.parent.name
        try:
            con = _connect(path)
            try:
                rows = con.execute(
                    "SELECT id, title, source, last_activity_at, started_at, parent_session_id "
                    "FROM sessions "
                    "WHERE parent_session_id IS NOT NULL AND archived = 0 AND hidden = 0 "
                    "ORDER BY COALESCE(last_activity_at, started_at) DESC LIMIT 8"
                ).fetchall()
                for row in rows:
                    if row["id"] in seen:
                        continue
                    seen.add(row["id"])
                    ts = row["last_activity_at"] or row["started_at"] or 0
                    active = con.execute(
                        "SELECT 1 FROM session_admissions "
                        "WHERE target_session_id = ? AND status = 'started' LIMIT 1",
                        (row["id"],),
                    ).fetchone() is not None
                    out.append(
                        {
                            "id": row["id"],
                            "title": row["title"] or "",
                            "source": row["source"] or "",
                            "ts": float(ts),
                            "active": bool(active),
                            "profile": tag,
                        }
                    )
            finally:
                con.close()
        except sqlite3.Error:
            continue
    out.sort(key=lambda r: r["ts"], reverse=True)
    return out


def _status(age, active):
    if active or age < WORKING_S:
        return "working"
    if age < WAITING_S:
        return "waiting"
    return "offline"


def build_state():
    now = time.time()
    agents = []
    for a in AGENTS:
        s = _latest_session(a["profile"])
        if s is None:
            agents.append({**a, "status": "offline", "title": "", "activity": "", "source": "", "ago": None, "active": False})
            continue
        age = max(0.0, now - s["ts"])
        agents.append(
            {
                **a,
                "status": _status(age, s["active"]),
                "title": s["title"],
                "activity": s["activity"],
                "source": s["source"],
                "ago": round(age, 1),
                "active": s["active"],
            }
        )

    interns = []
    for c in _child_sessions():
        age = max(0.0, now - c["ts"])
        st = _status(age, c["active"])
        if st == "offline":
            continue
        interns.append(
            {
                "id": c["id"][-8:],
                "title": c["title"],
                "source": c["source"],
                "status": st,
                "ago": round(age, 1),
                "active": c["active"],
            }
        )
        if len(interns) >= MAX_INTERNS:
            break

    return {
        "now": now,
        "hermes_ok": HERMES.is_dir(),
        "agents": agents,
        "interns": interns,
    }


def get_state():
    t = time.time()
    if _cache["v"] is not None and t - _cache["t"] < 1.2:
        return _cache["v"]
    v = build_state()
    _cache.update(t=t, v=v)
    return v


class Handler(BaseHTTPRequestHandler):
    server_version = "KrutikovOffice/1.0"

    def log_message(self, fmt, *args):  # quiet logs
        pass

    def _send(self, code, body, ctype, cache="no-store"):
        data = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", cache)
        self.end_headers()
        try:
            self.wfile.write(data)
        except BrokenPipeError:
            pass

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/health":
            return self._send(200, json.dumps({"ok": True}), "application/json")
        if path == "/api/state":
            try:
                payload = json.dumps(get_state(), ensure_ascii=False)
            except Exception as exc:  # never kill the dashboard
                payload = json.dumps({"now": time.time(), "hermes_ok": False, "agents": [], "interns": [], "error": str(exc)})
            return self._send(200, payload, "application/json")
        if path in ("/", "/index.html"):
            return self._serve_file(STATIC / "index.html", "text/html; charset=utf-8")
        if path.startswith("/static/"):
            name = path[len("/static/"):]
            if "/" in name or "\\" in name or name.startswith("."):
                return self._send(403, "forbidden", "text/plain")
            target = (STATIC / name).resolve()
            if not str(target).startswith(str(STATIC.resolve())):
                return self._send(403, "forbidden", "text/plain")
            return self._serve_file(target, None)
        return self._send(404, "not found", "text/plain")

    def _serve_file(self, target: Path, ctype):
        if not target.is_file():
            return self._send(404, "not found", "text/plain")
        if ctype is None:
            ext = target.suffix.lower()
            ctype = {
                ".html": "text/html; charset=utf-8",
                ".js": "application/javascript; charset=utf-8",
                ".css": "text/css; charset=utf-8",
                ".png": "image/png",
                ".svg": "image/svg+xml",
                ".json": "application/json",
            }.get(ext, "application/octet-stream")
        data = target.read_bytes()
        cache = "no-store" if target.suffix == ".html" else "public, max-age=3600"
        return self._send(200, data, ctype, cache)


if __name__ == "__main__":
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    srv.daemon_threads = True
    print(f"pixel-office listening on :{PORT}  hermes={HERMES}", flush=True)
    srv.serve_forever()
