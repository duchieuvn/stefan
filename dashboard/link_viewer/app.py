"""PySide6 + matplotlib UI for plotting per-link time series from sensor_data.db."""

from __future__ import annotations

import logging
import sys
from datetime import datetime, timedelta

import matplotlib
matplotlib.use("QtAgg")

import matplotlib.dates as mdates  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402
from matplotlib.backends.backend_qtagg import (  # noqa: E402
    FigureCanvasQTAgg, NavigationToolbar2QT)
from matplotlib.figure import Figure  # noqa: E402
from PySide6.QtCore import QDateTime, QObject, QThread, QTimer, Qt, Signal  # noqa: E402
from PySide6.QtGui import QColor, QIcon, QPainter, QPen, QPixmap  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QApplication, QComboBox, QDateTimeEdit, QFormLayout, QGroupBox, QHBoxLayout,
    QLabel, QMainWindow, QMessageBox, QProgressBar, QPushButton, QSplitter,
    QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget)

from .data import METRICS, METRICS_BY_KEY, LinkData, epoch, format_bucket

# Validated 8-hue categorical palette (fixed order). Colour = sender node.
SENDER_COLORS = ["#2a78d6", "#eb6834", "#1baf7a", "#eda100",
                 "#e87ba4", "#008300", "#6250d6", "#e34948"]
# Dash pattern = receiver node (matplotlib on/off sequences, in points).
RECEIVER_DASHES = [None, (5, 2), (1, 1.5), (6, 2, 1, 2), (3, 1, 1, 1, 1, 1),
                   (10, 3), (2, 3), (8, 2, 2, 2, 2, 2)]

SURFACE = "#fcfcfb"
TEXT_PRIMARY = "#0b0b0b"
TEXT_SECONDARY = "#52514e"
GRID = "#e4e3df"
LEGEND_MAX = 16  # in-plot legend only up to this many visible links

PRESETS = [
    ("Last 1 hour", timedelta(hours=1)),
    ("Last 6 hours", timedelta(hours=6)),
    ("Last 24 hours", timedelta(days=1)),
    ("Last 7 days", timedelta(days=7)),
    ("Last 30 days", timedelta(days=30)),
    ("All data", None),
    ("Custom", None),
]

Link = tuple[int, int]

log = logging.getLogger("link_viewer.app")


class Worker(QObject):
    """Runs one callable in a background thread."""
    done = Signal(object, object)   # (request_id, result)
    failed = Signal(object, str)

    def __init__(self, req_id, fn, *args):
        super().__init__()
        self.req_id, self.fn, self.args = req_id, fn, args

    def run(self):
        try:
            self.done.emit(self.req_id, self.fn(*self.args))
        except Exception as exc:  # noqa: BLE001 - surfaced in the UI
            self.failed.emit(self.req_id, f"{type(exc).__name__}: {exc}")


class MainWindow(QMainWindow):
    def __init__(self, data: LinkData):
        super().__init__()
        self.data = data
        self.setWindowTitle(f"Link viewer — {data.db_path.name}")
        self.resize(1400, 820)

        self.bounds: tuple[datetime, datetime] | None = None
        self.result: pd.DataFrame | None = None
        self.bucket_s = 0
        self.links: list[Link] = []
        self.node_index: dict[int, int] = {}
        self.lines: dict[Link, object] = {}
        self._req = 0
        self._threads: list[tuple[QThread, Worker]] = []
        self._syncing_xlim = False
        self._hover_key = None

        self._build_ui()
        self._set_busy(True, "Preparing hourly cache…")
        cached = data.cache_exists()
        if not cached:
            self.status.setText("Building hourly cache (first run, ~30 s)…")
        self._run(self._init_backend, self._on_init_done)

    # ------------------------------------------------------------------ UI

    def _build_ui(self):
        # --- left panel
        left = QWidget()
        lv = QVBoxLayout(left)

        form = QFormLayout()
        self.metric_box = QComboBox()
        for m in METRICS:
            self.metric_box.addItem(f"{m.label} ({m.unit})", m.key)
        self.metric_box.currentIndexChanged.connect(self._redraw)
        form.addRow("Metric", self.metric_box)
        lv.addLayout(form)

        tgroup = QGroupBox("Time range")
        tf = QFormLayout(tgroup)
        self.preset_box = QComboBox()
        for name, _ in PRESETS:
            self.preset_box.addItem(name)
        self.preset_box.setCurrentText("All data")
        self.preset_box.activated.connect(self._on_preset)
        self.start_edit = QDateTimeEdit(calendarPopup=True)
        self.end_edit = QDateTimeEdit(calendarPopup=True)
        for ed in (self.start_edit, self.end_edit):
            ed.setDisplayFormat("yyyy-MM-dd HH:mm")
            ed.dateTimeChanged.connect(self._on_edit_changed)
        apply_btn = QPushButton("Apply")
        apply_btn.clicked.connect(lambda: self._load())
        tf.addRow("Preset", self.preset_box)
        tf.addRow("Start", self.start_edit)
        tf.addRow("End", self.end_edit)
        tf.addRow(apply_btn)
        lv.addWidget(tgroup)

        lgroup = QGroupBox("Links (grouped by node pair)")
        lgv = QVBoxLayout(lgroup)
        row = QHBoxLayout()
        for text, state in (("All", True), ("None", False)):
            b = QPushButton(text)
            b.clicked.connect(lambda _=False, s=state: self._set_all_links(s))
            row.addWidget(b)
        lgv.addLayout(row)
        self.tree = QTreeWidget()
        self.tree.setHeaderHidden(True)
        self.tree.itemChanged.connect(self._on_item_changed)
        lgv.addWidget(self.tree)
        hint = QLabel("Colour = sender, dash pattern = receiver.\n"
                      "Hover a line for details.")
        hint.setEnabled(True)
        lgv.addWidget(hint)
        lv.addWidget(lgroup, stretch=1)

        refresh_btn = QPushButton("Refresh from database")
        refresh_btn.setToolTip("Pick up rows added to the database since launch")
        refresh_btn.clicked.connect(self._refresh)
        lv.addWidget(refresh_btn)
        self.controls = [self.metric_box, tgroup, lgroup, refresh_btn]

        # --- plot
        right = QWidget()
        rv = QVBoxLayout(right)
        self.fig = Figure(facecolor=SURFACE, layout="constrained")
        self.ax = self.fig.add_subplot()
        self.canvas = FigureCanvasQTAgg(self.fig)
        self.toolbar = NavigationToolbar2QT(self.canvas, self)
        rv.addWidget(self.toolbar)
        rv.addWidget(self.canvas, stretch=1)
        self.canvas.mpl_connect("motion_notify_event", self._on_hover)
        self._style_axes()

        split = QSplitter()
        split.addWidget(left)
        split.addWidget(right)
        split.setStretchFactor(1, 1)
        split.setSizes([320, 1080])
        self.setCentralWidget(split)

        self.status = QLabel()
        self.progress = QProgressBar(maximumWidth=160)
        self.progress.setRange(0, 0)
        self.statusBar().addWidget(self.status, 1)
        self.statusBar().addPermanentWidget(self.progress)

        self._xlim_timer = QTimer(singleShot=True, interval=400)
        # Typing/picking in the start/end fields reloads once the user pauses.
        self._range_timer = QTimer(singleShot=True, interval=700)
        self._range_timer.timeout.connect(lambda: self._load(interactive=False))
        self._xlim_timer.timeout.connect(self._on_xlim_settled)

    def _style_axes(self):
        ax = self.ax
        # ax.clear() resets the axes' callback registry, so (re)connect here.
        ax.callbacks.connect("xlim_changed", self._on_xlim_changed)
        ax.set_facecolor(SURFACE)
        for side in ("top", "right"):
            ax.spines[side].set_visible(False)
        for side in ("left", "bottom"):
            ax.spines[side].set_color(GRID)
        ax.tick_params(colors=TEXT_SECONDARY, labelsize=9)
        ax.grid(True, color=GRID, linewidth=0.8)
        ax.set_axisbelow(True)
        loc = mdates.AutoDateLocator()
        ax.xaxis.set_major_locator(loc)
        ax.xaxis.set_major_formatter(mdates.ConciseDateFormatter(loc))

    def _set_busy(self, busy: bool, msg: str = ""):
        for w in self.controls:
            w.setEnabled(not busy)
        self.progress.setVisible(busy)
        if msg:
            self.status.setText(msg)

    # ------------------------------------------------------------ threading

    def _run(self, fn, on_done, *args):
        self._req += 1
        thread = QThread(self)
        worker = Worker(self._req, fn, *args)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.done.connect(on_done)
        worker.failed.connect(self._on_failed)
        for sig in (worker.done, worker.failed):
            sig.connect(thread.quit)
        thread.finished.connect(lambda: self._threads.remove((thread, worker)))
        self._threads.append((thread, worker))
        thread.start()

    def _on_failed(self, _req, msg):
        log.error("Background task failed: %s", msg)
        self._set_busy(False, "Error")
        QMessageBox.critical(self, "Error", msg)

    # ------------------------------------------------------------- startup

    def _init_backend(self):
        self.data.update_cache()
        return self.data.time_bounds(), self.data.links()

    def _on_init_done(self, _req, result):
        self.bounds, links = result
        log.info("Data spans %s – %s, %d links", *self.bounds, len(links))
        self._populate_links(links)
        lo, hi = self.bounds
        for ed in (self.start_edit, self.end_edit):
            ed.blockSignals(True)
            ed.setDateTimeRange(QDateTime(lo), QDateTime(hi + timedelta(minutes=1)))
            ed.blockSignals(False)
        self._on_preset()

    def _refresh(self):
        self._set_busy(True, "Updating cache from database…")
        self._run(self._init_backend, self._on_refresh_done)

    def _on_refresh_done(self, req, result):
        visible = self._checked_links()
        self._on_init_done(req, result)
        self._set_links_checked(visible)

    # --------------------------------------------------------------- links

    def _populate_links(self, links: list[Link]):
        self.links = links
        nodes = sorted({n for link in links for n in link})
        self.node_index = {n: i for i, n in enumerate(nodes)}
        self.tree.blockSignals(True)
        self.tree.clear()
        # One group per unordered node pair, holding both directions (a→b, b→a).
        for a, b in sorted({tuple(sorted(link)) for link in links}):
            parent = QTreeWidgetItem(self.tree, [f"Nodes {a} ↔ {b}"])
            parent.setFlags(parent.flags() | Qt.ItemIsAutoTristate | Qt.ItemIsUserCheckable)
            parent.setCheckState(0, Qt.Checked)
            for s, r in ((a, b), (b, a)):
                if (s, r) not in links:
                    continue
                child = QTreeWidgetItem(parent, [f"{s} → {r}"])
                child.setData(0, Qt.UserRole, (s, r))
                child.setFlags(child.flags() | Qt.ItemIsUserCheckable)
                child.setCheckState(0, Qt.Checked)
                child.setIcon(0, self._link_icon((s, r)))
        self.tree.blockSignals(False)

    def _style(self, link: Link):
        s, r = link
        color = SENDER_COLORS[self.node_index[s] % len(SENDER_COLORS)]
        dash = RECEIVER_DASHES[self.node_index[r] % len(RECEIVER_DASHES)]
        return color, dash

    def _link_icon(self, link: Link) -> QIcon:
        color, dash = self._style(link)
        pm = QPixmap(36, 12)
        pm.fill(Qt.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.Antialiasing)
        pen = QPen(QColor(color), 2)
        if dash:
            pen.setDashPattern([d / 1.4 for d in dash])  # Qt dashes are in pen widths
        p.setPen(pen)
        p.drawLine(1, 6, 35, 6)
        p.end()
        return QIcon(pm)

    def _iter_link_items(self):
        for i in range(self.tree.topLevelItemCount()):
            parent = self.tree.topLevelItem(i)
            for j in range(parent.childCount()):
                yield parent.child(j)

    def _checked_links(self) -> set[Link]:
        return {it.data(0, Qt.UserRole) for it in self._iter_link_items()
                if it.checkState(0) == Qt.Checked}

    def _set_links_checked(self, links: set[Link]):
        self.tree.blockSignals(True)
        for it in self._iter_link_items():
            it.setCheckState(0, Qt.Checked if it.data(0, Qt.UserRole) in links
                             else Qt.Unchecked)
        self.tree.blockSignals(False)
        self._apply_visibility()

    def _set_all_links(self, state: bool):
        self._set_links_checked(set(self.links) if state else set())

    def _on_item_changed(self, *_):
        # Tristate parents emit several changes; coalesce into one update.
        QTimer.singleShot(0, self._apply_visibility)

    # ---------------------------------------------------------- time range

    def _on_preset(self, *_):
        if not self.bounds:
            return
        lo, hi = self.bounds
        name = self.preset_box.currentText()
        delta = dict(PRESETS)[name]
        log.info("Preset selected: %s", name)
        if name == "Custom":
            return
        start = lo if delta is None else max(lo, hi - delta)
        self._set_range(start, hi + timedelta(minutes=1))
        self._load()

    def _set_range(self, start: datetime, end: datetime):
        """Set the start/end fields without triggering the auto-reload."""
        for ed, value in ((self.start_edit, start), (self.end_edit, end)):
            ed.blockSignals(True)
            ed.setDateTime(QDateTime(value))
            ed.blockSignals(False)

    def _on_edit_changed(self, *_):
        self.preset_box.setCurrentText("Custom")
        self._range_timer.start()

    def _range(self) -> tuple[datetime, datetime]:
        return (self.start_edit.dateTime().toPython(),
                self.end_edit.dateTime().toPython())

    def _load(self, interactive: bool = True):
        self._range_timer.stop()
        start, end = self._range()
        log.info("Load requested: %s – %s", start, end)
        if end <= start:
            log.warning("Rejected range: end %s is not after start %s", end, start)
            self.status.setText("End must be after start.")
            if interactive:
                QMessageBox.warning(self, "Time range", "End must be after start.")
            return
        self._set_busy(True, f"Loading {start:%Y-%m-%d %H:%M} – {end:%Y-%m-%d %H:%M}…")
        self._run(self.data.query, self._on_query_done, start, end)

    def _on_query_done(self, req, result):
        if req != self._req:  # a newer request superseded this one
            log.info("Discarding stale result of request %d (latest is %d)", req, self._req)
            return
        self.result, self.bucket_s = result
        self._set_busy(False)
        self._redraw()

    def _on_xlim_changed(self, _ax):
        if not self._syncing_xlim and self.result is not None:
            self._xlim_timer.start()

    def _on_xlim_settled(self):
        """After a toolbar zoom/pan, reload that range at a matching resolution."""
        lo, hi = (mdates.num2date(x).replace(tzinfo=None) for x in self.ax.get_xlim())
        log.info("Plot zoomed/panned to %s – %s", lo, hi)
        if self.bounds:
            lo = max(lo, self.bounds[0])
            hi = min(hi, self.bounds[1] + timedelta(minutes=1))
        if hi <= lo:
            return
        self._set_range(lo, hi)
        self.preset_box.setCurrentText("Custom")
        self._load()

    # ---------------------------------------------------------------- plot

    def _redraw(self):
        if self.result is None:
            return
        metric = METRICS_BY_KEY[self.metric_box.currentData()]
        start, end = self._range()
        df = self.result

        # Full bucket grid, so missing buckets become NaN and break the line.
        b = self.bucket_s
        s_epoch = epoch(start) // b * b
        e_epoch = epoch(end)
        grid = pd.to_datetime(np.arange(s_epoch, e_epoch, b), unit="s")
        wide = (df.pivot_table(index="t", columns=["sender", "receiver"],
                               values=metric.key, aggfunc="first", dropna=False)
                .reindex(grid)) if not df.empty else pd.DataFrame(index=grid)

        self._syncing_xlim = True
        self.ax.clear()
        self._style_axes()
        self.lines = {}
        x = wide.index.to_numpy()
        for link in self.links:
            y = wide[link].to_numpy(dtype=float) if link in wide.columns else np.full(len(x), np.nan)
            color, dash = self._style(link)
            (line,) = self.ax.plot(x, y, color=color, linewidth=1.4,
                                   label=f"{link[0]} → {link[1]}")
            if dash:
                line.set_dashes(dash)
            self.lines[link] = line

        self.ax.set_xlim(start, end)
        self.ax.set_ylabel(f"{metric.label} ({metric.unit})", color=TEXT_PRIMARY)
        if metric.key == "success_pct":
            self.ax.set_ylim(-2, 102)
        self._hover = self.ax.annotate(
            "", xy=(0, 0), xytext=(12, 12), textcoords="offset points",
            fontsize=9, color=TEXT_PRIMARY,
            bbox=dict(boxstyle="round,pad=0.4", fc="white", ec=GRID))
        self._hover.set_visible(False)
        self._hover_key = None
        self._syncing_xlim = False
        self._apply_visibility()

    def _apply_visibility(self):
        if not self.lines:
            return
        visible = self._checked_links()
        for link, line in self.lines.items():
            line.set_visible(link in visible)

        metric = METRICS_BY_KEY[self.metric_box.currentData()]
        self.ax.set_title(f"{metric.label} per link — {format_bucket(self.bucket_s)} averages",
                          color=TEXT_PRIMARY, loc="left", fontsize=11)

        # Rescale y to visible data only.
        self._syncing_xlim = True
        self.ax.relim(visible_only=True)
        self.ax.autoscale(axis="y")
        if metric.key == "success_pct":
            self.ax.set_ylim(-2, 102)
        self._syncing_xlim = False

        leg = self.ax.get_legend()
        if leg:
            leg.remove()
        shown = [self.lines[link] for link in self.links if link in visible]
        if 0 < len(shown) <= LEGEND_MAX:
            self.ax.legend(handles=shown, loc="upper left", bbox_to_anchor=(1.01, 1),
                           frameon=False, fontsize=9, labelcolor=TEXT_PRIMARY,
                           handlelength=3)
        n_vis = len(shown)
        log.info("Redraw: metric=%s, %d/%d links visible, resolution %s",
                 metric.key, n_vis, len(self.links), format_bucket(self.bucket_s))
        self.status.setText(
            f"{n_vis}/{len(self.links)} links visible · resolution {format_bucket(self.bucket_s)}"
            + ("" if n_vis <= LEGEND_MAX else " · legend: see link list (colour = sender, dashes = receiver)"))
        self.canvas.draw_idle()

    def _on_hover(self, event):
        if event.inaxes is not self.ax or not self.lines or self.toolbar.mode:
            if self._hover_key is not None:
                self._hover.set_visible(False)
                self._hover_key = None
                self.canvas.draw_idle()
            return
        # Nearest visible line, measured in screen pixels.
        best, best_d = None, 25.0
        for link, line in self.lines.items():
            if not line.get_visible():
                continue
            xs = mdates.date2num(line.get_xdata())
            if len(xs) == 0:
                continue
            i = int(np.clip(np.searchsorted(xs, event.xdata), 0, len(xs) - 1))
            for k in (i - 1, i):
                if 0 <= k < len(xs):
                    y = line.get_ydata()[k]
                    if np.isnan(y):
                        continue
                    px, py = self.ax.transData.transform((xs[k], y))
                    d = np.hypot(px - event.x, py - event.y)
                    if d < best_d:
                        best, best_d = (link, k, xs[k], y), d
        key = best[:2] if best else None
        if key == self._hover_key:
            return
        self._hover_key = key
        if best:
            link, _, xv, yv = best
            metric = METRICS_BY_KEY[self.metric_box.currentData()]
            when = mdates.num2date(xv).strftime("%Y-%m-%d %H:%M")
            self._hover.xy = (xv, yv)
            self._hover.set_text(f"Link {link[0]} → {link[1]}\n{when}\n"
                                 f"{metric.label}: {yv:.1f} {metric.unit}")
            self._hover.set_visible(True)
        else:
            self._hover.set_visible(False)
        self.canvas.draw_idle()


def main(argv: list[str] | None = None) -> int:
    import argparse
    from pathlib import Path

    default_db = Path(__file__).resolve().parents[2] / "sensor_data.db"
    ap = argparse.ArgumentParser(description="Plot per-link time series from sensor_data.db")
    ap.add_argument("--db", default=str(default_db), help="path to the SQLite database")
    ap.add_argument("--cache", default=None, help="path to the hourly cache file")
    ap.add_argument("-v", "--verbose", action="store_true", help="debug-level logging")
    args = ap.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S")
    logging.getLogger("matplotlib").setLevel(logging.WARNING)

    app = QApplication(sys.argv[:1])
    win = MainWindow(LinkData(args.db, args.cache))
    win.show()
    return app.exec()
