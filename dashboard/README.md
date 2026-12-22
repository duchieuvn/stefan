# Link Dashboard

Local web dashboard for the per-link radio measurements (LoRa, FSK, CW) in the
SQLite databases written by the backend.

```bash
conda activate stefan
cd dashboard
python main.py                                          # choose the database in the browser
python main.py --db ../backend/data/sensor_data_sdf.db  # open one straight away
python main.py --port 8060 --no-browser -v
```

It opens <http://localhost:8050>. The top-left chip shows the open database;
click it to pick another one (path field, recent files, folder browser).

## Database layout it understands

Any table named `measurement` or `<mode>_measurement` with columns `pc_ts`,
`sender_id` and `receiver_id` becomes a mode tab. Optional companions:
`<mode>_rounds` (round counts, durations, timeouts, configuration history) and
`<mode>_setting` (joined via `setting_id`). Metrics follow the columns present:
`rssi` → RSSI, `snr` → SNR, `ok_match` → delivery success, `e2e_ms` → latency.

The file is opened read-only and nothing is written next to it. Hourly
aggregates are kept in memory (built in about a second per mode, extended
incrementally on refresh). Ranges with buckets of one hour or more use them;
shorter ones aggregate the raw table in SQL.

## Layout

| File | Purpose |
|---|---|
| `main.py` | CLI entry point, starts the Flask server |
| `webdash/data.py` | schema discovery, aggregation, queries |
| `webdash/server.py` | JSON API + static files |
| `webdash/static/` | single-page front end (vanilla JS, ECharts 5.6 vendored) |
| `link_viewer/` | the previous PySide6 desktop viewer (`python -m link_viewer`), expects a single `measurement` table |

The server binds to 127.0.0.1. Its file browser lists folders on this machine,
so only pass `--host 0.0.0.0` on a trusted network.
