"""Link dashboard: a local web app for per-link radio measurements.

Usage:
    python main.py                       # pick the database in the browser
    python main.py --db ../backend/data/sensor_data_sdf.db
    python main.py --port 8050 --no-browser

The server binds to 127.0.0.1 by default. Its file browser can list folders
on this machine, so only use --host 0.0.0.0 on a network you trust.
"""

from __future__ import annotations

import argparse
import logging
import sys
import threading
import webbrowser
from pathlib import Path

from webdash.server import create_app


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Web dashboard for link measurements")
    ap.add_argument("--db", help="SQLite database to open on start (optional)")
    ap.add_argument("--browse-root", default=str(Path(__file__).resolve().parents[1]),
                    help="folder the file browser starts in (default: repo root)")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8050)
    ap.add_argument("--no-browser", action="store_true", help="don't open a browser tab")
    ap.add_argument("-v", "--verbose", action="store_true", help="debug-level logging")
    args = ap.parse_args(argv)

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
                        datefmt="%H:%M:%S")
    logging.getLogger("werkzeug").setLevel(logging.WARNING)

    db = str(Path(args.db).expanduser().resolve()) if args.db else None
    app = create_app(default_db=db, browse_root=Path(args.browse_root))
    url = f"http://{'localhost' if args.host in ('127.0.0.1', '0.0.0.0') else args.host}:{args.port}/"
    print(f"\n  Link dashboard running at {url}  (Ctrl+C to stop)\n", flush=True)
    if not args.no_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    app.run(host=args.host, port=args.port, threaded=True, debug=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
