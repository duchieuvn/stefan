"""Read-only data access for the link dashboard.

A database holds one or more *modes* (radio technologies). Each mode is a table
named ``<mode>_measurement`` (or a plain ``measurement`` table), with optional
companions ``<mode>_rounds`` and ``<mode>_setting``. Required columns are
``pc_ts``, ``sender_id`` and ``receiver_id``; the metrics offered for a mode
follow from the columns it actually has:

    rssi      -> RSSI (dBm)
    snr       -> SNR (dB)
    e2e_ms    -> latency (ms)
    ok_match  -> delivery success (%)

Nothing is written to disk. Every query works on per-bucket *sums and counts*,
so averages over larger buckets, over links, and over the whole range are exact.
Buckets of one hour or more are served from an in-memory hourly aggregate
(built with one scan per mode, then extended incrementally on refresh);
smaller buckets are aggregated in SQL from the raw table.

Timestamps in ``pc_ts`` are naive. They are handled as "seconds since epoch,
read as UTC" throughout, so values are displayed exactly as stored.
"""

from __future__ import annotations

import logging
import math
import sqlite3
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

log = logging.getLogger("webdash.data")

TARGET_POINTS = 700
BUCKET_STEPS = [60, 120, 300, 600, 900, 1800, 3600, 2 * 3600, 3 * 3600,
                6 * 3600, 12 * 3600, 86400, 2 * 86400, 7 * 86400]
HOUR = 3600

MODE_LABELS = {"lora": "LoRa", "fsk": "FSK", "cw": "CW", "": "Measurements"}


@dataclass(frozen=True)
class Metric:
    key: str       # name in API results
    column: str    # source column in the measurement table
    label: str
    unit: str
    decimals: int


ALL_METRICS = [
    Metric("rssi", "rssi", "RSSI", "dBm", 1),
    Metric("snr", "snr", "SNR", "dB", 2),
    Metric("success_pct", "ok_match", "Delivery success", "%", 1),
    Metric("e2e_ms", "e2e_ms", "Latency", "ms", 1),
]
# Columns aggregated as sum + count (ok_match feeds success_pct).
VALUE_COLUMNS = ["ok_match", "rssi", "snr", "e2e_ms"]
ROUND_STD_COLUMNS = {"round_id", "pc_start", "pc_end", "duration_s", "ok_links",
                     "total_links", "timeouts", "setting_id"}
SETTING_HIDDEN = {"setting_id", "created_at"}
DB_SUFFIXES = {".db", ".sqlite", ".sqlite3", ".db3"}


class DataError(Exception):
    """A problem the user can fix (bad path, wrong schema, ...)."""


# ---------------------------------------------------------------- helpers

def choose_bucket(span_s: float) -> int:
    wanted = span_s / TARGET_POINTS
    for step in BUCKET_STEPS:
        if step >= wanted:
            return step
    return BUCKET_STEPS[-1]


def epoch(dt: datetime) -> int:
    return int(dt.replace(tzinfo=timezone.utc).timestamp())


def iso(t: float) -> str:
    return datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


def parse_ts(s: str) -> datetime:
    try:
        return datetime.fromisoformat(s.strip().replace(" ", "T")).replace(tzinfo=None)
    except ValueError as exc:
        raise DataError(f"Invalid timestamp: {s!r}") from exc


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _clean(values: np.ndarray, decimals: int) -> list:
    """Round a float array and turn NaN into None (JSON null)."""
    out = np.round(values.astype(float), decimals).astype(object)
    out[pd.isna(values)] = None
    return out.tolist()


def _num(x, decimals: int = 2):
    if x is None or (isinstance(x, float) and math.isnan(x)):
        return None
    return round(float(x), decimals)


# ---------------------------------------------------------------- one mode

@dataclass
class Mode:
    db: "Database"
    key: str
    table: str
    columns: set[str]
    rounds_table: str | None
    setting_table: str | None
    has_ts_index: bool
    _hourly: pd.DataFrame | None = None
    _lock: threading.Lock = field(default_factory=threading.Lock)

    @property
    def label(self) -> str:
        return MODE_LABELS.get(self.key, self.key.upper())

    @property
    def value_columns(self) -> list[str]:
        return [c for c in VALUE_COLUMNS if c in self.columns]

    @property
    def metrics(self) -> list[Metric]:
        return [m for m in ALL_METRICS if m.column in self.columns]

    # -- aggregation SQL: per bucket and link, count + sum of every value column

    def _agg_sql(self, bucket: int, where: str) -> str:
        parts = ["COUNT(*) AS n"]
        for c in self.value_columns:
            parts += [f"COUNT({_q(c)}) AS n_{c}", f"SUM({_q(c)}) AS s_{c}"]
        if "rssi" in self.columns:
            parts.append('SUM("rssi" * "rssi") AS q_rssi')
        return f"""
            SELECT (CAST(strftime('%s', pc_ts) AS INTEGER) / {int(bucket)}) * {int(bucket)} AS t,
                   sender_id AS sender, receiver_id AS receiver, {", ".join(parts)}
            FROM {_q(self.table)}
            {where}
            GROUP BY 1, 2, 3
        """

    def _read_agg(self, bucket: int, start: str | None, end: str | None) -> pd.DataFrame:
        conds, params = [], []
        if start:
            conds.append("pc_ts >= ?")
            params.append(start)
        if end:
            conds.append("pc_ts < ?")
            params.append(end)
        where = ("WHERE " + " AND ".join(conds)) if conds else ""
        with self.db.connect() as con:
            df = pd.read_sql_query(self._agg_sql(bucket, where), con, params=params)
        return df.dropna(subset=["t"]).astype({"t": "int64", "sender": "int64",
                                               "receiver": "int64"})

    # -- hourly aggregate (in memory)

    def hourly(self) -> pd.DataFrame:
        with self._lock:
            if self._hourly is None:
                t0 = time.perf_counter()
                self._hourly = self._read_agg(HOUR, None, None).sort_values(
                    "t", ignore_index=True)
                log.info("%s: hourly aggregate built, %d rows in %.2f s", self.table,
                         len(self._hourly), time.perf_counter() - t0)
            return self._hourly

    def refresh(self) -> None:
        """Extend the hourly aggregate with rows written since it was built."""
        with self._lock:
            if self._hourly is None or self._hourly.empty:
                self._hourly = None
                return
            last = int(self._hourly["t"].max())
            fresh = self._read_agg(HOUR, iso(last), None)
            keep = self._hourly[self._hourly["t"] < last]
            self._hourly = pd.concat([keep, fresh], ignore_index=True).sort_values(
                "t", ignore_index=True)
            log.info("%s: hourly aggregate refreshed from %s (%d new rows)",
                     self.table, iso(last), len(fresh))

    # -- metadata

    def bounds(self) -> tuple[str | None, str | None]:
        with self.db.connect() as con:
            lo, hi = con.execute(f"SELECT MIN(pc_ts), MAX(pc_ts) FROM {_q(self.table)}"
                                 ).fetchone()
        return lo, hi

    def info(self) -> dict:
        h = self.hourly()
        lo, hi = self.bounds()
        links = h[["sender", "receiver"]].drop_duplicates().sort_values(["sender", "receiver"])
        nodes = sorted(set(links["sender"]).union(links["receiver"]))
        return {
            "key": self.key,
            "label": self.label,
            "table": self.table,
            "rows": int(h["n"].sum()) if len(h) else 0,
            "first": lo,
            "last": hi,
            "nodes": [int(n) for n in nodes],
            "links": [[int(s), int(r)] for s, r in links.to_numpy()],
            "metrics": [{"key": m.key, "label": m.label, "unit": m.unit}
                        for m in self.metrics],
            "has_rounds": self.rounds_table is not None,
            "configs": self.config_periods(),
        }

    def config_periods(self) -> list[dict]:
        """Consecutive runs of rounds that share the same radio configuration."""
        if not self.rounds_table:
            return []
        rcols = self.db.table_columns(self.rounds_table)
        if "pc_start" not in rcols:
            return []
        if self.setting_table and "setting_id" in rcols:
            scols = [c for c in self.db.table_columns(self.setting_table)
                     if c not in SETTING_HIDDEN]
            fields = scols
            sql = (f"SELECT r.pc_start, r.pc_end, "
                   + ", ".join(f"s.{_q(c)}" for c in scols)
                   + f" FROM {_q(self.rounds_table)} r LEFT JOIN {_q(self.setting_table)} s"
                   f" USING (setting_id) ORDER BY r.pc_start")
        else:
            fields = [c for c in rcols if c not in ROUND_STD_COLUMNS]
            sql = (f"SELECT pc_start, pc_end"
                   + "".join(f", {_q(c)}" for c in fields)
                   + f" FROM {_q(self.rounds_table)} ORDER BY pc_start")
        if "pc_end" not in rcols:
            sql = sql.replace("r.pc_end", "r.pc_start").replace("pc_start, pc_end",
                                                                "pc_start, pc_start")
        with self.db.connect() as con:
            rows = con.execute(sql).fetchall()

        periods: list[dict] = []
        starts: list[str] = []
        for row in rows:
            start, end, cfg = row[0], row[1], tuple(row[2:])
            if periods and periods[-1]["_cfg"] == cfg:
                p = periods[-1]
                p["end"] = end or start
                p["rounds"] += 1
            else:
                periods.append({"_cfg": cfg, "start": start, "end": end or start,
                                "rounds": 1, "_starts": []})
            periods[-1]["_starts"].append(start)
        for p in periods:
            cfg = p.pop("_cfg")
            starts = p.pop("_starts")
            p["fields"] = {f: v for f, v in zip(fields, cfg)}
            p["round_interval_s"] = None
            if len(starts) > 2:
                ts = pd.to_datetime(pd.Series(starts), format="ISO8601")
                p["round_interval_s"] = _num(ts.diff().dt.total_seconds().median(), 1)
        return periods

    # -- queries

    def query(self, start: datetime, end: datetime) -> dict:
        t0 = time.perf_counter()
        s_ep, e_ep = epoch(start), epoch(end)
        if e_ep <= s_ep:
            raise DataError("The end of the range must be after its start.")
        bucket = choose_bucket(e_ep - s_ep)
        if bucket % HOUR == 0:
            source = "hourly aggregate"
            h = self.hourly()
            lo, hi = np.searchsorted(h["t"].to_numpy(), [s_ep // HOUR * HOUR, e_ep])
            df = h.iloc[lo:hi].copy()
            df["t"] = df["t"] // bucket * bucket
            df = df.groupby(["t", "sender", "receiver"], as_index=False).sum()
        else:
            source = "raw table"
            df = self._read_agg(bucket, iso(s_ep), iso(e_ep))

        result = self._shape(df, bucket)
        result.update({
            "start": iso(s_ep), "end": iso(e_ep), "bucket": bucket, "source": source,
            "rounds": self.round_stats(iso(s_ep), iso(e_ep)),
        })
        log.info("%s: %s – %s, bucket %ss from %s, %d rows, %.2f s", self.table,
                 iso(s_ep), iso(e_ep), bucket, source, len(df),
                 time.perf_counter() - t0)
        return result

    @staticmethod
    def _means(g: pd.DataFrame, col: str) -> pd.Series:
        if col == "ok_match":
            return g["s_ok_match"] / g["n_ok_match"].replace(0, np.nan) * 100.0
        return g[f"s_{col}"] / g[f"n_{col}"].replace(0, np.nan)

    def _shape(self, df: pd.DataFrame, bucket: int) -> dict:
        metrics = self.metrics
        times = np.sort(df["t"].unique()) if len(df) else np.array([], dtype="int64")
        links = (df[["sender", "receiver"]].drop_duplicates()
                 .sort_values(["sender", "receiver"]).to_numpy())
        link_keys = [(int(s), int(r)) for s, r in links]

        # Per link, a value array aligned to `times` for every metric.
        series: dict[str, dict[str, list]] = {m.key: {} for m in metrics}
        if len(df):
            idx = df.set_index(["t", "sender", "receiver"])
            for m in metrics:
                vals = self._means(idx, m.column).unstack(["sender", "receiver"])
                vals = vals.reindex(index=times)
                for key in link_keys:
                    col = vals[key].to_numpy() if key in vals.columns else \
                        np.full(len(times), np.nan)
                    series[m.key][f"{key[0]}-{key[1]}"] = _clean(col, m.decimals)

        # Network mean per bucket (weighted by sample counts, so exact).
        sum_cols = [c for c in df.columns if c not in ("t", "sender", "receiver")]
        by_t = df.groupby("t")[sum_cols].sum().reindex(times) if len(df) else None
        mean = {m.key: (_clean(self._means(by_t, m.column).to_numpy(), m.decimals)
                        if by_t is not None else []) for m in metrics}

        # Per-link summary over the whole range.
        summary = []
        if len(df):
            per = df.groupby(["sender", "receiver"])[sum_cols].sum()
            cols = {m.key: (self._means(per, m.column), m.decimals) for m in metrics}
            if "rssi" in self.columns:
                n = per["n_rssi"].where(per["n_rssi"] > 1)
                mu = per["s_rssi"] / n
                cols["rssi_std"] = (np.sqrt((per["q_rssi"] / n - mu * mu).clip(lower=0)), 2)
            for i, (s, r) in enumerate(per.index):
                item = {"link": f"{s}-{r}", "sender": int(s), "receiver": int(r),
                        "n": int(per["n"].iloc[i])}
                for key, (vals, dec) in cols.items():
                    item[key] = _num(vals.iloc[i], dec)
                summary.append(item)

        # Totals over the whole range.
        totals = {"n": int(df["n"].sum()) if len(df) else 0,
                  "active_links": len(link_keys)}
        if len(df):
            tot = df[sum_cols].sum().to_frame().T
            for m in metrics:
                totals[m.key] = _num(self._means(tot, m.column).iloc[0], m.decimals)
            if "ok_match" in self.columns:
                totals["failed"] = int(tot["n_ok_match"].iloc[0] - tot["s_ok_match"].iloc[0])

        return {"times": times.tolist(), "links": [f"{s}-{r}" for s, r in link_keys],
                "series": series, "mean": mean, "summary": summary, "totals": totals}

    def round_stats(self, start: str, end: str) -> dict | None:
        if not self.rounds_table:
            return None
        cols = self.db.table_columns(self.rounds_table)
        if "pc_start" not in cols:
            return None
        parts = ["COUNT(*)"]
        parts.append("AVG(duration_s)" if "duration_s" in cols else "NULL")
        parts.append("SUM(ok_links)" if "ok_links" in cols else "NULL")
        parts.append("SUM(total_links)" if "total_links" in cols else "NULL")
        parts.append("SUM(timeouts)" if "timeouts" in cols else "NULL")
        with self.db.connect() as con:
            n, dur, ok, total, timeouts = con.execute(
                f"SELECT {', '.join(parts)} FROM {_q(self.rounds_table)} "
                "WHERE pc_start >= ? AND pc_start < ?", (start, end)).fetchone()
        return {"count": n, "avg_duration_s": _num(dur, 1),
                "ok_links": ok, "total_links": total, "timeouts": timeouts}


# ---------------------------------------------------------------- database

class Database:
    def __init__(self, path: str | Path):
        self.path = Path(path).expanduser().resolve()
        if not self.path.exists():
            raise DataError(f"File not found: {self.path}")
        if not self.path.is_file():
            raise DataError(f"Not a file: {self.path}")
        with open(self.path, "rb") as fh:
            if fh.read(16) != b"SQLite format 3\x00":
                raise DataError(f"Not an SQLite database: {self.path.name}")
        self._columns: dict[str, list[str]] = {}
        self.modes: dict[str, Mode] = self._discover()
        if not self.modes:
            raise DataError(
                "No measurement tables found. Expected a table named 'measurement' or "
                "'<mode>_measurement' with columns pc_ts, sender_id and receiver_id.")
        log.info("Opened %s: modes %s", self.path, ", ".join(self.modes))

    def connect(self) -> sqlite3.Connection:
        return sqlite3.connect(f"{self.path.as_uri()}?mode=ro", uri=True,
                               check_same_thread=False)

    def table_columns(self, table: str) -> list[str]:
        if table not in self._columns:
            with self.connect() as con:
                self._columns[table] = [r[1] for r in con.execute(
                    f"PRAGMA table_info({_q(table)})")]
        return self._columns[table]

    def _discover(self) -> dict[str, Mode]:
        with self.connect() as con:
            tables = [r[0] for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table', 'view') "
                "ORDER BY name")]
            indexes = con.execute(
                "SELECT tbl_name, sql FROM sqlite_master WHERE type='index'").fetchall()
        names = set(tables)
        found: dict[str, Mode] = {}
        for t in tables:
            if t == "measurement":
                key = ""
            elif t.endswith("_measurement"):
                key = t[: -len("_measurement")]
            else:
                continue
            cols = set(self.table_columns(t))
            if not {"pc_ts", "sender_id", "receiver_id"} <= cols:
                continue
            prefix = f"{key}_" if key else ""
            rounds = f"{prefix}rounds" if f"{prefix}rounds" in names else None
            setting = f"{prefix}setting" if f"{prefix}setting" in names else None
            ts_index = any(tbl == t and sql and "pc_ts" in sql.split("(", 1)[-1][:40]
                           for tbl, sql in indexes)
            found[key] = Mode(self, key, t, cols, rounds, setting, ts_index)
        order = {"lora": 0, "fsk": 1, "cw": 2}
        return dict(sorted(found.items(), key=lambda kv: (order.get(kv[0], 9), kv[0])))

    def mode(self, key: str) -> Mode:
        if key not in self.modes:
            raise DataError(f"Unknown mode {key!r}")
        return self.modes[key]

    def info(self) -> dict:
        st = self.path.stat()
        with ThreadPoolExecutor(max_workers=len(self.modes)) as pool:
            modes = list(pool.map(Mode.info, self.modes.values()))
        return {"path": str(self.path), "name": self.path.name, "size": st.st_size,
                "modified": iso(st.st_mtime), "modes": modes}

    def refresh(self) -> None:
        for m in self.modes.values():
            m.refresh()


class Registry:
    """Keeps a few opened databases (and their hourly aggregates) in memory."""

    def __init__(self, size: int = 4):
        self.size = size
        self._dbs: OrderedDict[Path, Database] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, path: str) -> Database:
        if not path:
            raise DataError("No database selected.")
        key = Path(path).expanduser().resolve()
        with self._lock:
            db = self._dbs.get(key)
            if db is not None:
                self._dbs.move_to_end(key)
                return db
        db = Database(key)
        with self._lock:
            self._dbs[key] = db
            while len(self._dbs) > self.size:
                self._dbs.popitem(last=False)
        return db


def browse(directory: str | None, fallback: Path) -> dict:
    """List sub-folders and SQLite-looking files of a directory."""
    d = Path(directory).expanduser() if directory else fallback
    d = d.resolve()
    if d.is_file():
        d = d.parent
    if not d.is_dir():
        raise DataError(f"Folder not found: {d}")
    dirs, files = [], []
    try:
        entries = sorted(d.iterdir(), key=lambda p: p.name.lower())
    except PermissionError as exc:
        raise DataError(f"Permission denied: {d}") from exc
    for p in entries:
        if p.name.startswith("."):
            continue
        try:
            if p.is_dir():
                dirs.append({"name": p.name, "path": str(p)})
            elif p.suffix.lower() in DB_SUFFIXES and ".hourly_cache." not in p.name:
                st = p.stat()
                files.append({"name": p.name, "path": str(p), "size": st.st_size,
                              "modified": iso(st.st_mtime)})
        except OSError:
            continue
    return {"dir": str(d), "parent": str(d.parent) if d.parent != d else None,
            "dirs": dirs, "files": files}
