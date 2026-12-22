"""Flask app: serves the single-page dashboard and a small JSON API.

    GET  /api/browse?dir=...                     folders + SQLite files in a folder
    GET  /api/open?db=...                        database summary (modes, links, configs)
    GET  /api/query?db=&mode=&start=&end=        bucketed series + per-link summary
    POST /api/refresh?db=...                     pick up rows written since opening

The API is stateless: every call names the database file, so several browser
tabs can look at different databases at once.
"""

from __future__ import annotations

import gzip
import logging
from pathlib import Path

from flask import Flask, jsonify, request, send_from_directory

from .data import DataError, Registry, browse, parse_ts

log = logging.getLogger("webdash.server")
STATIC = Path(__file__).parent / "static"


def create_app(default_db: str | None = None, browse_root: Path | None = None) -> Flask:
    app = Flask(__name__, static_folder=None)
    app.json.sort_keys = False
    registry = Registry()
    root = (browse_root or Path.cwd()).resolve()

    @app.errorhandler(DataError)
    def _data_error(exc: DataError):
        return jsonify(error=str(exc)), 400

    @app.errorhandler(Exception)
    def _error(exc: Exception):
        if hasattr(exc, "code") and hasattr(exc, "get_response"):  # HTTP errors
            return exc
        log.exception("Request failed")
        return jsonify(error=f"{type(exc).__name__}: {exc}"), 500

    @app.after_request
    def _compress(resp):
        if (resp.mimetype == "application/json" and resp.status_code == 200
                and "gzip" in request.headers.get("Accept-Encoding", "")
                and not resp.direct_passthrough
                and resp.content_length and resp.content_length > 2048):
            resp.set_data(gzip.compress(resp.get_data(), compresslevel=5))
            resp.headers["Content-Encoding"] = "gzip"
            resp.headers["Vary"] = "Accept-Encoding"
        return resp

    @app.get("/")
    def index():
        return send_from_directory(STATIC, "index.html", max_age=0)

    @app.get("/static/<path:name>")
    def static_file(name: str):
        return send_from_directory(STATIC, name, max_age=0)

    @app.get("/api/config")
    def config():
        return jsonify(default_db=default_db, browse_root=str(root))

    @app.get("/api/browse")
    def api_browse():
        return jsonify(browse(request.args.get("dir"), root))

    @app.get("/api/open")
    def api_open():
        db = registry.get(request.args.get("db", ""))
        return jsonify(db.info())

    @app.get("/api/query")
    def api_query():
        args = request.args
        db = registry.get(args.get("db", ""))
        mode = db.mode(args.get("mode", ""))
        return jsonify(mode.query(parse_ts(args.get("start", "")),
                                  parse_ts(args.get("end", ""))))

    @app.post("/api/refresh")
    def api_refresh():
        db = registry.get(request.args.get("db", ""))
        db.refresh()
        return jsonify(db.info())

    return app
