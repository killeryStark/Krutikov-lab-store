#!/usr/bin/env python3
"""Krutikov Lab — pixel office.

Tiny stdlib HTTP server: serves the pixel office page and /api/state built from
Hermes Agent's SQLite state databases (read-only).

Hermes home is mounted at $HERMES_MOUNT (default /hermes):
  /hermes/state.db                    — default profile (Donna)
  /hermes/profiles/<profile>/state.db — named agent profiles

Layout of the isometric office picture (see static/index.html):
  left corner   harvey · then mike · katrina · rachel · donna along the top row
  right corner  louis
  bottom left   server room (benjamin)
  center        interns = delegated sub-agents (children of any session)
  bottom right  meeting room — active when a group chat is live (chat_type group…)
  bottom        reception (office manager seat is still vacant)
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
MEETING_S = 900      # a live group chat pulls everybody to the meeting room
MAX_INTERNS = 8      # seats at the intern desks in the middle of the office

AGENTS = [
    {"id": "harvey",   "profile": "harvey-spektr",  "name": "Харви Спектер",  "role": "Стратегия и продажи"},
    {"id": "mike",     "profile": "mike",           "name": "Майк Росс",      "role": "Ассоциированный юрист"},
    {"id": "katrina",  "profile": "katrina-bennet", "name": "Катрина Беннет", "role": "SMM и контент"},
    {"id": "rachel",   "profile": "rachel-zain",    "name": "Рэйчел Зейн",    "role": "ТЗ и сметы"},
    {"id": "donna",    "profile": "default",        "name": "Донна Полсен",   "role": "COO · Chief of Staff"},
    {"id": "louis",    "profile": "louis-litt",     "name": "Луис Литт",      "role": "Финансы и NocoDB"},
    {"id": "benjamin", "profile": "benjamin",       "name": "Бенджамин",      "role": "CTO · серверная"},
    {"id": "office",   "profile": None,             "name": "Офис-менеджер",  "role": "вакансия"},
]

# chat_type values that mean "общий чат" (a group conversation, not a DM)
GROUP_TYPES = ("group", "supergroup", "guild", "forum", "topic", "room", "thread")

_cache = {"t": 0.0, "v": None}


def db_path(profile: str) -> Path:
    if profile == "default":
        return HERMES / "state.db"
    return HERMES / "profiles" / profile / "state.db"


def _resolve_profile(name):
    """Find a profile dir for an agent id/name ('mike' -> 'mike-ross' if exists)."""
    if not name:
        return None
    if name == "default":
        return "default"
    if (HERMES / "profiles" / name).is_dir():
        return name
    parent = HERMES / "profiles"
    try:
        if parent.is_dir():
            for d in sorted(parent.iterdir()):
                if d.is_dir() and d.name.lower().startswith(name.lower()):
                    return d.name
    except OSError:
        pass
    return name


def _connect(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=1.5)
    con.row_factory = sqlite3.Row
    return con


def _dbs():
    """All profile DBs referenced by AGENTS (tag, path)."""
    out, seen = [], set()
    for a in AGENTS:
        prof = _resolve_profile(a.get("profile"))
        if not prof:
            continue
        p = db_path(prof)
        if p in seen:
            continue
        seen.add(p)
        out.append((prof, p))
    return out


def _latest_session(profile):
    """Latest root-level session of a profile (or None)."""
    if not profile:
        return None
    path = db_path(profile)
    if not path.is_file():
        return None
    try:
        con = _connect(path)
        try:
            row = con.execute(
                "SELECT id, title, source, chat_type, last_activity_at, last_activity_description, "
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
        "chat_type": row["chat_type"] or "",
        "ts": float(ts),
        "activity": row["last_activity_description"] or "",
        "active": bool(active),
        "ended": row["ended_at"] is not None,
    }


def _child_sessions():
    """Recent delegated / child sessions across all profile DBs (=> interns)."""
    out = []
    seen = set()
    for tag, path in _dbs():
        if not path.is_file():
            continue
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


def _meeting(now):
    """A live group chat gathers everybody in the meeting room."""
    best = None
    marks = ",".join("?" * len(GROUP_TYPES))
    for tag, path in _dbs():
        if not path.is_file():
            continue
        try:
            con = _connect(path)
            try:
                row = con.execute(
                    "SELECT id, title, display_name, chat_type, source, last_activity_at, started_at "
                    "FROM sessions WHERE archived = 0 AND chat_type IN (%s) "
                    "ORDER BY COALESCE(last_activity_at, started_at, 0) DESC LIMIT 1" % marks,
                    GROUP_TYPES,
                ).fetchone()
            finally:
                con.close()
        except sqlite3.Error:
            continue
        if row is None:
            continue
        ts = float(row["last_activity_at"] or row["started_at"] or 0)
        if best is None or ts > best["ts"]:
            best = {
                "ts": ts,
                "title": row["title"] or row["display_name"] or "общий чат",
                "source": row["source"] or "",
                "profile": tag,
            }
    if best is None:
        return {"active": False, "title": "", "source": "", "ago": None}
    age = max(0.0, now - best["ts"])
    return {
        "active": age < MEETING_S,
        "title": best["title"],
        "source": best["source"],
        "ago": round(age, 1),
    }


def _status(age, active):
    if active or age < WORKING_S:
        return "working"
    if age < WAITING_S:
        return "waiting"
    return "offline"


def _counts(profile, now):
    """Живые метрики кабинета: активные чаты за сутки, задачи в работе, когда закрыта последняя."""
    out = {"chats": 0, "tasks": 0, "done_ago": None}
    if not profile:
        return out
    path = db_path(profile)
    if not path.is_file():
        return out
    try:
        con = _connect(path)
        try:
            out["chats"] = int(
                con.execute(
                    "SELECT COUNT(*) FROM sessions WHERE archived = 0 "
                    "AND COALESCE(last_activity_at, started_at, 0) > ?",
                    (now - 86400,),
                ).fetchone()[0]
            )
            out["tasks"] = int(
                con.execute(
                    "SELECT COUNT(*) FROM sessions WHERE archived = 0 "
                    "AND ended_at IS NULL "
                    "AND COALESCE(last_activity_at, started_at, 0) > ?",
                    (now - 86400,),
                ).fetchone()[0]
            )
            row = con.execute("SELECT MAX(ended_at) FROM sessions WHERE ended_at IS NOT NULL").fetchone()
            if row and row[0]:
                out["done_ago"] = round(max(0.0, now - float(row[0])), 1)
        finally:
            con.close()
    except sqlite3.Error:
        pass
    return out


def _demo():
    """PO_DEMO=1 — локальная визуальная проверка (в продакшене не выставляется)."""
    return os.environ.get("PO_DEMO") == "1"


def build_state():
    now = time.time()
    agents = []
    for a in AGENTS:
        profile = a.get("profile")
        if profile is None:
            agents.append(
                {
                    **a,
                    "status": "vacant",
                    "title": "место свободно",
                    "activity": "",
                    "source": "",
                    "ago": None,
                    "active": False,
                    "chats": 0,
                    "tasks": 0,
                    "done_ago": None,
                }
            )
            continue
        prof = _resolve_profile(profile)
        s = _latest_session(prof)
        if s is None:
            has_db = bool(prof) and db_path(prof).is_file()
            agents.append(
                {**a, "status": "offline", "title": "", "activity": "", "source": "", "ago": None, "active": False, "nodb": not has_db, **_counts(prof, now)}
            )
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
                "nodb": False,
                **_counts(prof, now),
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

    meeting = _meeting(now)
    if _demo():
        interns = interns or [
            {"id": "d1", "title": "Спарсить вакансии", "source": "cli", "status": "working", "ago": 4.0, "active": True},
            {"id": "d2", "title": "Смета для клиента", "source": "cli", "status": "working", "ago": 12.0, "active": True},
            {"id": "d3", "title": "Промпты для Reels", "source": "cli", "status": "waiting", "ago": 300.0, "active": False},
            {"id": "d4", "title": "Проверить договор", "source": "cli", "status": "waiting", "ago": 620.0, "active": False},
        ]
        meeting = {"active": True, "title": "Общий чат: запуск недели", "source": "demo", "ago": 25.0}

    return {
        "now": now,
        "hermes_ok": HERMES.is_dir(),
        "agents": agents,
        "interns": interns,
        "meeting": meeting,
    }


def get_state():
    t = time.time()
    if _cache["v"] is not None and t - _cache["t"] < 1.2:
        return _cache["v"]
    v = build_state()
    _cache.update(t=t, v=v)
    return v


class Handler(BaseHTTPRequestHandler):
    server_version = "KrutikovOffice/1.1"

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
        if path in ("/health", "/api/health"):
            return self._send(200, json.dumps({"ok": True}), "application/json")
        if path == "/api/state":
            try:
                payload = json.dumps(get_state(), ensure_ascii=False)
            except Exception as exc:  # never kill the dashboard
                payload = json.dumps(
                    {
                        "now": time.time(),
                        "hermes_ok": False,
                        "agents": [],
                        "interns": [],
                        "meeting": {"active": False},
                        "error": str(exc),
                    }
                )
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
                ".jpg": "image/jpeg",
                ".jpeg": "image/jpeg",
                ".webp": "image/webp",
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
