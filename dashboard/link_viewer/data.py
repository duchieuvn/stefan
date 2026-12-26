"""Data access for the link viewer.

The measurement table holds ~1 sample per minute per link (tens of millions of
rows), so nothing is plotted raw:

* long ranges are served from an hourly aggregate cache (a small sidecar SQLite
  file next to the database, built once and updated incrementally);
* short ranges are aggregated on the fly from the raw table, using the
  ``pc_ts`` index.

All timestamps are naive (as stored in ``pc_ts``) and handled consistently as
"seconds since epoch, interpreted as UTC", so no timezone shift is applied.
"""

from __future__ import annotations

import logging
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

log = logging.getLogger("link_viewer.data")

CACHE_VERSION = "1"

# Ranges longer than this are served from the hourly cache.
RAW_MAX_SPAN_S = 14 * 86400
# Approximate number of points per line the plot aims for.
TARGET_POINTS = 1000
# Candidate bucket sizes in seconds ("nice" steps).
BUCKET_STEPS = [60, 120, 300, 600, 900, 1800, 3600, 2 * 3600, 3 * 3600,
                6 * 3600, 12 * 3600, 86400, 2 * 86400, 7 * 86400]


@dataclass(frozen=True)
class Metric:
    key: str          # column name in query results
    label: str        # human-readable name
    unit: str


METRICS = [
    Metric("rssi", "RSSI", "dBm"),
    Metric("snr", "SNR", "dB"),
    Metric("e2e_ms", "End-to-end latency", "ms"),
    Metric("success_pct", "Delivery success rate", "%"),
]
METRICS_BY_KEY = {m.key: m for m in METRICS}

RESULT_COLUMNS = ["t", "sender", "receiver", "n", "rssi", "snr", "e2e_ms",
                  "success_pct"]


def format_bucket(seconds: int) -> str:
    if seconds % 86400 == 0:
        d = seconds // 86400
        return f"{d} day" + ("s" if d > 1 else "")
    if seconds % 3600 == 0:
        h = seconds // 3600
        return f"{h} hour" + ("s" if h > 1 else "")
    return f"{seconds // 60} min"


def choose_bucket(span_s: float) -> int:
    wanted = span_s / TARGET_POINTS
    if span_s > RAW_MAX_SPAN_S:
        wanted = max(wanted, 3600)
    for step in BUCKET_STEPS:
        if step >= wanted:
            return step
    return BUCKET_STEPS[-1]


def _ts(dt: datetime) -> str:
    """Format a datetime the way pc_ts is stored (ISO, 'T' separator)."""
    return dt.strftime("%Y-%m-%dT%H:%M:%S")


def epoch(dt: datetime) -> int:
    """Naive datetime -> seconds since epoch, read as UTC (matches SQLite strftime('%s'))."""
    return int(dt.replace(tzinfo=timezone.utc).timestamp())


class LinkData:
    def __init__(self, db_path: str | Path, cache_path: str | Path | None = None):
        self.db_path = Path(db_path).resolve()
        if not self.db_path.exists():
            raise FileNotFoundError(self.db_path)
        self.cache_path = (Path(cache_path) if cache_path else
                           self.db_path.with_name(self.db_path.stem + ".hourly_cache.sqlite"))
        self._hourly: pd.DataFrame | None = None

    # -- connections (one per call, so they are safe to use from worker threads)

    def _raw(self) -> sqlite3.Connection:
        return sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True)

    def _cache(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.cache_path)
        con.executescript("""
            CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE IF NOT EXISTS hourly (
                hour TEXT, sender INTEGER, receiver INTEGER,
                n INTEGER, s_ok REAL,
                n_rssi INTEGER, s_rssi REAL,
                n_snr INTEGER, s_snr REAL,
                n_e2e INTEGER, s_e2e REAL,
                PRIMARY KEY (hour, sender, receiver)
            );
        """)
        return con

    # -- hourly cache

    def cache_exists(self) -> bool:
        if not self.cache_path.exists():
            return False
        with self._cache() as con:
            row = con.execute("SELECT value FROM meta WHERE key='version'").fetchone()
            has_rows = con.execute("SELECT 1 FROM hourly LIMIT 1").fetchone()
        return bool(row and row[0] == CACHE_VERSION and has_rows)

    def update_cache(self) -> None:
        """Build the hourly cache, or extend it with rows newer than its last hour.

        The last cached hour is always recomputed, since it may have been
        incomplete when it was cached.
        """
        con = self._cache()
        try:
            row = con.execute("SELECT value FROM meta WHERE key='version'").fetchone()
            if not row or row[0] != CACHE_VERSION:
                con.execute("DELETE FROM hourly")
                con.execute("INSERT OR REPLACE INTO meta VALUES ('version', ?)",
                            (CACHE_VERSION,))
            last_hour = con.execute("SELECT MAX(hour) FROM hourly").fetchone()[0]
            t0 = time.perf_counter()
            if last_hour:
                log.info("Updating hourly cache %s from %s", self.cache_path, last_hour)
            else:
                log.info("Building hourly cache %s (full scan of %s)…",
                         self.cache_path, self.db_path)

            sql = """
                SELECT substr(pc_ts, 1, 13) AS hour, sender_id, receiver_id,
                       COUNT(*), SUM(ok_match),
                       COUNT(rssi), SUM(rssi),
                       COUNT(snr), SUM(snr),
                       COUNT(e2e_ms), SUM(e2e_ms)
                FROM measurement
                {where}
                GROUP BY 1, 2, 3
            """
            with self._raw() as raw:
                if last_hour:
                    rows = raw.execute(sql.format(where="WHERE pc_ts >= ?"),
                                       (last_hour,)).fetchall()
                else:
                    rows = raw.execute(sql.format(where="")).fetchall()

            if last_hour:
                con.execute("DELETE FROM hourly WHERE hour >= ?", (last_hour,))
            con.executemany("INSERT OR REPLACE INTO hourly VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                            rows)
            con.commit()
            log.info("Hourly cache: %d hour-rows written in %.2f s", len(rows),
                     time.perf_counter() - t0)
        finally:
            con.close()
        self._hourly = None  # force reload

    def _hourly_df(self) -> pd.DataFrame:
        if self._hourly is None:
            with self._cache() as con:
                df = pd.read_sql_query("SELECT * FROM hourly", con)
            # Cast to seconds explicitly: pandas 2 parses to ns, pandas 3 to us.
            df["t"] = (pd.to_datetime(df.pop("hour"), format="%Y-%m-%dT%H")
                       .astype("datetime64[s]").astype("int64"))
            self._hourly = df.sort_values("t", ignore_index=True)
        return self._hourly

    # -- metadata

    def time_bounds(self) -> tuple[datetime, datetime]:
        with self._raw() as con:
            lo, hi = con.execute(
                "SELECT MIN(pc_ts), MAX(pc_ts) FROM measurement").fetchone()
        return datetime.fromisoformat(lo), datetime.fromisoformat(hi)

    def links(self) -> list[tuple[int, int]]:
        df = self._hourly_df()
        pairs = df[["sender", "receiver"]].drop_duplicates()
        return sorted(map(tuple, pairs.astype(int).to_numpy()))

    # -- queries

    def query(self, start: datetime, end: datetime) -> tuple[pd.DataFrame, int]:
        """Aggregate all links over [start, end).

        Returns a long DataFrame with RESULT_COLUMNS (``t`` as datetime64) and
        the bucket size in seconds.
        """
        t0 = time.perf_counter()
        span = (end - start).total_seconds()
        bucket = choose_bucket(span)
        source = "hourly cache" if bucket >= 3600 and span > RAW_MAX_SPAN_S else "raw table"
        log.info("Query %s – %s (bucket %s, from %s)", start, end,
                 format_bucket(bucket), source)
        if source == "hourly cache":
            df = self._query_hourly(start, end, bucket)
        else:
            df = self._query_raw(start, end, bucket)
        df["t"] = pd.to_datetime(df["t"], unit="s")
        log.info("Query returned %d rows (%d links) in %.2f s", len(df),
                 df.groupby(["sender", "receiver"]).ngroups if len(df) else 0,
                 time.perf_counter() - t0)
        return df[RESULT_COLUMNS], bucket

    def _query_raw(self, start: datetime, end: datetime, bucket: int) -> pd.DataFrame:
        sql = """
            SELECT (CAST(strftime('%s', pc_ts) AS INTEGER) / :b) * :b AS t,
                   sender_id AS sender, receiver_id AS receiver,
                   COUNT(*) AS n,
                   AVG(rssi) AS rssi, AVG(snr) AS snr, AVG(e2e_ms) AS e2e_ms,
                   AVG(ok_match) * 100.0 AS success_pct
            FROM measurement
            WHERE pc_ts >= :s AND pc_ts < :e
            GROUP BY 1, 2, 3
        """
        with self._raw() as con:
            return pd.read_sql_query(sql, con, params={"b": bucket, "s": _ts(start),
                                                       "e": _ts(end)})

    def _query_hourly(self, start: datetime, end: datetime, bucket: int) -> pd.DataFrame:
        h = self._hourly_df()
        s = epoch(start) // 3600 * 3600
        e = epoch(end)
        lo, hi = np.searchsorted(h["t"].to_numpy(), [s, e], side="left")
        sub = h.iloc[lo:hi].copy()
        sub["t"] = sub["t"] // bucket * bucket
        g = sub.groupby(["t", "sender", "receiver"], as_index=False).sum()
        with np.errstate(invalid="ignore", divide="ignore"):
            g["rssi"] = g["s_rssi"] / g["n_rssi"].replace(0, np.nan)
            g["snr"] = g["s_snr"] / g["n_snr"].replace(0, np.nan)
            g["e2e_ms"] = g["s_e2e"] / g["n_e2e"].replace(0, np.nan)
            g["success_pct"] = g["s_ok"] / g["n"].replace(0, np.nan) * 100.0
        return g
