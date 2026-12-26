"""Plot RSSI of LoRa, CW and FSK for every sender -> receiver link and export one HTML report.

Usage:
    python analysis/plot_rssi_links.py [--db backend/data/rotation_test.db] [--out analysis/rssi_report.html]
                                         [--last-date DD.MM.YYYY] [--last-hour 1-24]

Without --last-date the script asks for the last date to include in the plots
(press Enter to use all data), then for the last hour (1-24) of that date.
Hour h includes data up to h:59:59, e.g. 30.10.2026 + 4 -> until 30.10.2026 04:59:59;
24 (or Enter) includes the whole day.

One plot per directed link, with the three techniques overlaid over time.
The HTML is self-contained (plots embedded as base64 PNG).
"""
import argparse
import base64
import html
import io
import sqlite3
from datetime import datetime
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent

# Fixed technique -> (label, color, linestyle); identity never depends on color alone.
TECHNIQUES = {
    "lora": ("LoRa", "#2a78d6", "-"),
    "cw": ("CW", "#eb6834", "--"),
    "fsk": ("FSK", "#1baf7a", ":"),
}
GAP_FACTOR = 5  # a gap is > 5x the median sampling interval
INK, INK_2, GRID = "#0b0b0b", "#52514e", "#e4e3df"


def load(db_path):
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    frames = []
    for tech in TECHNIQUES:
        df = pd.read_sql_query(
            f"SELECT pc_ts, round_id, sender_id, receiver_id, rssi FROM {tech}_measurement "
            "WHERE rssi IS NOT NULL",
            con,
        )
        df["tech"] = tech
        frames.append(df)
    con.close()
    data = pd.concat(frames, ignore_index=True)
    data["pc_ts"] = pd.to_datetime(data["pc_ts"])
    return data


def plot_link(link_df, sender, receiver):
    fig, ax = plt.subplots(figsize=(7.2, 3.0), dpi=110)
    for tech, (label, color, ls) in TECHNIQUES.items():
        d = link_df[link_df["tech"] == tech].sort_values("pc_ts")
        if d.empty:
            continue
        # break the line where collection paused, instead of interpolating across the gap
        gap = d["pc_ts"].diff() > GAP_FACTOR * d["pc_ts"].diff().median()
        d = d.set_index("pc_ts")["rssi"]
        gaps = d.index[gap.values]
        if len(gaps):
            d = pd.concat([d, pd.Series(float("nan"), index=gaps - pd.Timedelta(seconds=1))]).sort_index()
        ax.plot(d.index, d.values, color=color, linestyle=ls, linewidth=1.4, label=label)
        # isolated points (neighbours missing) have no line segment, so mark them
        iso = d.notna() & d.shift(1).isna() & d.shift(-1).isna()
        ax.plot(d.index[iso], d.values[iso], linestyle="none", marker="o", markersize=4, color=color)
    lo, hi = link_df["rssi"].min(), link_df["rssi"].max()
    pad = max(1.0, (6.0 - (hi - lo)) / 2, 0.1 * (hi - lo))  # keep a >= 6 dB span so tiny differences stay readable
    ax.set_ylim(lo - pad, hi + pad)
    ax.set_ylabel("RSSI (dBm)", color=INK_2, fontsize=9)
    ax.set_title(f"Node {sender} → Node {receiver}", loc="left", color=INK, fontsize=11)
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%d %b %H:%M"))
    ax.xaxis.set_major_locator(mdates.AutoDateLocator(minticks=3, maxticks=6))
    ax.tick_params(colors=INK_2, labelsize=8)
    ax.grid(axis="y", color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)
    for side in ("top", "right", "left"):
        ax.spines[side].set_visible(False)
    ax.spines["bottom"].set_color(GRID)
    ax.legend(loc="upper center", bbox_to_anchor=(0.5, -0.18), ncol=3, frameon=False,
              fontsize=9, labelcolor=INK_2)
    fig.tight_layout()
    buf = io.BytesIO()
    fig.savefig(buf, format="png", facecolor="white")
    plt.close(fig)
    return base64.b64encode(buf.getvalue()).decode()


CSS = """
:root { color-scheme: light; --surface:#fcfcfb; --ink:#0b0b0b; --ink-2:#52514e; --line:#e4e3df;
  --lora:#2a78d6; --cw:#eb6834; --fsk:#1baf7a; }
body { margin:0; background:var(--surface); color:var(--ink);
  font:15px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif; }
main { max-width:1180px; margin:0 auto; padding:32px 24px 64px; }
h1 { font-size:26px; margin:0 0 4px; } h2 { font-size:19px; margin:40px 0 12px; }
.sub { color:var(--ink-2); margin:0 0 24px; }
.sw { display:inline-block; width:22px; height:0; border-top:3px solid; vertical-align:middle; margin-right:6px; }
nav a { margin-right:12px; color:var(--ink-2); }
.grid { display:grid; grid-template-columns:repeat(auto-fill,minmax(520px,1fr)); gap:16px; }
.grid img { cursor:zoom-in; width:100%; height:auto; border:1px solid var(--line); border-radius:6px; background:#fff; }
table { border-collapse:collapse; width:100%; font-size:13px; font-variant-numeric:tabular-nums; }
th,td { padding:4px 10px; text-align:right; border-bottom:1px solid var(--line); }
th { color:var(--ink-2); font-weight:600; position:sticky; top:0; background:var(--surface); }
th:first-child, td:first-child { text-align:left; }
.tbl { max-height:520px; overflow:auto; border:1px solid var(--line); border-radius:6px; }
"""

JS = """<script>
// data: URLs can't be opened as top-level pages, so convert the clicked plot to a Blob URL first
document.querySelectorAll(".grid img").forEach(img => img.addEventListener("click", async () => {
  const blob = await (await fetch(img.src)).blob();
  window.open(URL.createObjectURL(blob), "_blank");
}));
</script>
"""


def build_html(data, db_path):
    links = sorted(data[["sender_id", "receiver_id"]].drop_duplicates().itertuples(index=False))
    senders = sorted({s for s, _ in links})

    stats = (data.groupby(["sender_id", "receiver_id", "tech"])["rssi"]
             .agg(["mean", "std", "min", "max", "count"]).round(2))

    rows = []
    for s, r in links:
        cells = [f"{s} → {r}"]
        for tech in TECHNIQUES:
            try:
                st = stats.loc[(s, r, tech)]
                cells.append(f"{st['mean']:.1f} ± {0 if pd.isna(st['std']) else st['std']:.1f}")
            except KeyError:
                cells.append("–")
        rows.append("<tr>" + "".join(f"<td>{c}</td>" for c in cells) + "</tr>")
    head = "".join(f"<th>{TECHNIQUES[t][0]} mean ± std (dBm)</th>" for t in TECHNIQUES)

    sections = []
    for sender in senders:
        figs = []
        for s, r in links:
            if s != sender:
                continue
            sub = data[(data["sender_id"] == s) & (data["receiver_id"] == r)]
            png = plot_link(sub, s, r)
            figs.append(f'<img loading="lazy" title="Click to open full image in a new tab" alt="RSSI of LoRa, CW and FSK, node {s} to node {r}" '
                        f'src="data:image/png;base64,{png}">')
        sections.append(f'<h2 id="s{sender}">Sender node {sender}</h2><div class="grid">{"".join(figs)}</div>')

    legend = " &nbsp; ".join(
        f'<span><span class="sw" style="border-color:{c};border-top-style:{ {"-": "solid", "--": "dashed", ":": "dotted"}[ls] }"></span>{n}</span>'
        for n, c, ls in TECHNIQUES.values())
    nav = "".join(f'<a href="#s{s}">Sender {s}</a>' for s in senders)
    t0, t1 = data["pc_ts"].min(), data["pc_ts"].max()
    counts = ", ".join(f"{TECHNIQUES[t][0]}: {n}" for t, n in data["tech"].value_counts().reindex(TECHNIQUES).items())

    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>RSSI per link: LoRa vs CW vs FSK</title><style>{CSS}</style></head>
<body><main>
<h1>RSSI per link: LoRa vs CW vs FSK</h1>
<p class="sub">Source: {html.escape(Path(db_path).name)} &middot; {len(links)} directed links &middot;
{t0:%d %b %Y %H:%M} to {t1:%d %b %Y %H:%M} &middot; valid measurements ({counts}).
The y-axis is scaled per link (minimum span 6 dB); use the summary table to compare links.</p>
<p>{legend}</p>
<nav>{nav}</nav>
<h2>Summary</h2>
<div class="tbl"><table><thead><tr><th>Link</th>{head}</tr></thead><tbody>{"".join(rows)}</tbody></table></div>
{"".join(sections)}
</main>
{JS}
</body></html>"""


def parse_date(text):
    try:
        return datetime.strptime(text.strip(), "%d.%m.%Y").date()
    except ValueError:
        raise SystemExit(f"Invalid date '{text}', expected DD.MM.YYYY (e.g. 29.10.2026)")


def ask_last_date(first, last):
    """Prompt until a valid DD.MM.YYYY date (or empty = all data) is entered."""
    while True:
        text = input(f"Last date to plot (DD.MM.YYYY, data spans {first:%d.%m.%Y} - {last:%d.%m.%Y}; "
                     "Enter = all): ").strip()
        if not text:
            return None
        try:
            return datetime.strptime(text, "%d.%m.%Y").date()
        except ValueError:
            print("  Invalid date, expected e.g. 29.10.2026")


def parse_hour(text):
    try:
        hour = int(text)
    except ValueError:
        hour = 0
    if not 1 <= hour <= 24:
        raise ValueError(f"Invalid hour '{text}', expected a number from 1 to 24")
    return hour


def ask_last_hour():
    """Prompt until a valid hour 1-24 (or empty = 24, whole day) is entered."""
    while True:
        text = input("Last hour (1-24, hour h includes data until h:59:59; Enter = 24, whole day): ").strip()
        if not text:
            return 24
        try:
            return parse_hour(text)
        except ValueError as e:
            print(f"  {e}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default=ROOT / "backend/data/sensor_data_sdf.db")
    ap.add_argument("--out", default=ROOT / "analysis/rssi_report.html")
    ap.add_argument("--last-date", help="last date to include, DD.MM.YYYY (skips the prompt)")
    ap.add_argument("--last-hour", help="last hour of --last-date to include, 1-24 (skips the prompt)")
    args = ap.parse_args()

    data = load(args.db)
    first, last = data["pc_ts"].min().date(), data["pc_ts"].max().date()
    last_date = parse_date(args.last_date) if args.last_date else ask_last_date(first, last)
    if last_date is not None:
        if args.last_hour is not None:
            try:
                hour = parse_hour(args.last_hour)
            except ValueError as e:
                raise SystemExit(str(e))
        else:
            hour = ask_last_hour()
        # hour h -> up to h:59:59; 24 -> end of the day
        cutoff = datetime.combine(last_date, datetime.min.time()) + pd.Timedelta(hours=min(hour, 23), minutes=59, seconds=59)
        data = data[data["pc_ts"] <= cutoff]
        if data.empty:
            raise SystemExit(f"No measurements until {cutoff:%d.%m.%Y %H:%M:%S} (data starts {first:%d.%m.%Y}).")
    out = Path(args.out)
    out.write_text(build_html(data, args.db), encoding="utf-8")
    print(f"Wrote {out} ({out.stat().st_size / 1e6:.1f} MB)")


if __name__ == "__main__":
    main()
