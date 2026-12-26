# Link viewer — specification

A desktop Python app for plotting per-link LoRa measurements from
`sensor_data.db` as line charts.

## Requirements

1. **Plot all links as a line chart.** Every directed link (sender → receiver)
   found in the `measurement` table is drawn as one line over time on a single
   chart.
2. **Choose which links are visible.** The user can show or hide each link
   individually, show or hide both directions of a node pair at once
   (e.g. *Nodes 1 ↔ 2* = 1 → 2 and 2 → 1), and select
   all or none.
3. **Choose the time range.** The user can set the displayed time range by
   - a preset (last 1 h, 6 h, 24 h, 7 days, 30 days, all data), measured back
     from the newest row in the database;
   - explicit start and end date/time fields. The data reloads 0.7 s after the
     last edit, or immediately on **Apply**;
   - zooming or panning the plot with the toolbar. The chosen range is
     reloaded at a matching resolution, and the start and end fields update.

## Additional behaviour

- **Metric selector.** The chart shows one of these metrics:
  - RSSI (dBm)
  - SNR (dB)
  - end-to-end latency `e2e_ms` (ms)
  - delivery success rate, which is the mean of `ok_match` × 100 (%)

  Switching the metric does not re-query the database.
- **Aggregation.** Points are bucket averages, aiming for about 1000 points per
  line. The bucket size is a round step (1 min … 7 days) and is shown in the
  title and status bar. Empty buckets break the line rather than being
  interpolated.
- **Hover tooltip.** Hovering near a line shows the link, the bucket time and
  the value.
- **Link identity encoding.** Line colour shows the sender node, using a fixed
  8-hue colour-blind-checked palette. Dash pattern shows the receiver node.
  Each entry in the link list has a matching line swatch. The in-plot legend
  appears when 16 or fewer links are visible. Otherwise the link list is the
  legend.
- **Stable colours.** A link keeps its colour and dash pattern when other links
  are shown or hidden.
- **Y-axis.** The y-axis rescales to the visible links. The success rate is
  always fixed to 0–100 %.
- **Refresh.** "Refresh from database" picks up rows written since launch and
  keeps the current link selection.
- **Responsiveness.** All database work runs in a background thread. Controls
  are disabled while a query runs, and a stale result never overwrites a newer
  one.
- **Console log.** The app logs each action to the console: cache
  build/update, each range request, the query source, the bucket size, the
  row count and duration, and each redraw. Use `-v` for debug-level output.

## Data handling

- The database is about 19 M rows (about 1 sample per minute per link, 56
  links). It is opened **read-only**.
- **Hourly cache.** The app keeps a sidecar file
  `sensor_data.hourly_cache.sqlite`, stored next to the DB and git-ignored. It
  holds per-hour, per-link sums and counts of each metric.
  - The first build is one full scan and takes about 30 s.
  - Later launches only re-aggregate from the last cached hour onward, which
    takes milliseconds.
  - Deleting the file forces a rebuild. So does bumping `CACHE_VERSION` in
    `data.py`.
- **Query routing.**
  - Ranges longer than 14 days are served from the hourly cache in memory,
    with buckets of at least 1 hour.
  - Shorter ranges are aggregated in SQL from the raw table, using the
    `pc_ts` index. A one-week query takes about 1 s.
- **Timestamps.** `pc_ts` values are naive and are displayed as stored. No
  timezone conversion is applied.
- **Missing values.** Averages ignore NULL values, for example RSSI on
  timeouts. The success rate counts every attempt.

## Running

```bash
python3 src/main.py                             # uses sensor_data.db in the repo root
python3 src/main.py --db path/to.db --cache path/to/cache.sqlite
python3 -m src.link_viewer                      # alternative, from the repo root
```

Dependencies: Python ≥ 3.10, plus `pip install -r requirements.txt` (PySide6,
matplotlib, pandas, numpy).

## Code layout

| File | Purpose |
|---|---|
| `data.py` | `LinkData`: cache build/update, time bounds, link list, `query(start, end)` → long DataFrame + bucket size |
| `app.py` | `MainWindow` (PySide6 + matplotlib `QtAgg`): controls, plotting, hover, zoom-to-reload |
| `__main__.py` | Entry point for `python -m` |
