# app.py — いちご収穫データの記録サーバ（デモ機3 → LTE-M → このサーバ → Web 画面）
#
# Required packages:
#   pip install flask flask_sqlalchemy psycopg2-binary python-dotenv
#
# Environment variable:
#   DATABASE_URL="postgresql://..."   （手元で試すときは sqlite:///preview.db でも動く）
#
# デバイスとのやり取り（/update の JSON）は前の版と同じ。変えたのは Web 画面と規格の判定だけ:
#   - Web 画面を日本語のダッシュボードにした（日付ごとに 件数・平均値・規格ごとの果数・指の間隔と果重のグラフ・表）
#   - 規格を 5 段階（S / M / L / 2L / 3L）にした。前の版は 21 g 以上も 2L だった。
#     表示のときも果重から判定し直すので、前に 2L で保存した 21 g 以上の記録も 3L と表示される
#   - 画面の自動更新は、新しいデータが届いたときだけ再読み込みする（前は 5 秒ごとに必ず再読み込み）

from flask import Flask, request, render_template_string, redirect, url_for, jsonify
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import func
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from dotenv import load_dotenv
from collections import OrderedDict
import os
import json

load_dotenv()

app = Flask(__name__)

# --- Database connection setting ---
db_url = os.environ.get("DATABASE_URL")
if not db_url:
    raise RuntimeError("DATABASE_URL is not set")

# SQLAlchemy 2.1 から "postgresql://" の既定のドライバが psycopg (v3) になった。
# requirements.txt は psycopg2-binary なので，ドライバを psycopg2 と明示する
for prefix in ("postgres://", "postgresql://"):
    if db_url.startswith(prefix):
        db_url = "postgresql+psycopg2://" + db_url[len(prefix):]
        break

app.config["SQLALCHEMY_DATABASE_URI"] = db_url
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False

db = SQLAlchemy(app)


# --- Size classification (5 grades, the same thresholds as the wearable device firmware) ---
GRADES = [
    # (name, lower bound [g] inclusive, upper bound [g] exclusive)
    ("S", None, 8.0),
    ("M", 8.0, 10.0),
    ("L", 10.0, 14.0),
    ("2L", 14.0, 21.0),
    ("3L", 21.0, None),
]
GRADE_NAMES = [g[0] for g in GRADES]


# 表示の桁（有効数字）: 指の間隔 0.1 cm（処理部の検量線の表が 0.1 cm 刻み）,
# 果重 1 g（指の間隔から推定した値で, 推定の誤差は約 2.6 g）, 温度 1 °C（処理部が整数に丸めて送る）
DIGITS = {"distance": 1, "mass": 0, "temp": 0}


def round_half_up(v, nd):
    """四捨五入（Python の round は偶数丸めなので使わない）."""
    if v is None:
        return None
    return float(Decimal(str(v)).quantize(Decimal(1).scaleb(-nd), rounding=ROUND_HALF_UP))


def get_size_class(mass):
    """規格は表示と同じ 1 g 単位に丸めた果重で判定する（表の果重と規格が食い違わないように）."""
    if mass is None:
        return None
    mass = round_half_up(mass, DIGITS["mass"])
    for name, lo, hi in GRADES:
        if (lo is None or mass >= lo) and (hi is None or mass < hi):
            return name
    return None


def grade_range_label(name):
    for n, lo, hi in GRADES:
        if n == name:
            if lo is None:
                return f"{hi:g} g 未満"
            if hi is None:
                return f"{lo:g} g 以上"
            return f"{lo:g}〜{hi:g} g"
    return ""


# --- Database table definition (unchanged) ---
class HarvestData(db.Model):
    __tablename__ = "harvest_data"

    id = db.Column(db.Integer, primary_key=True)

    # Timestamp sent from the device
    timestamp = db.Column(db.DateTime, index=True)

    # Device power-on event flag
    device_on = db.Column(db.Boolean, default=False)

    # Measurement data
    mass = db.Column(db.Float, nullable=True)
    distance = db.Column(db.Float, nullable=True)
    size = db.Column(db.String(8), nullable=True)

    # Optional temperature data
    temp = db.Column(db.Float, nullable=True)

    # Server-side registration time
    created_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)


with app.app_context():
    db.create_all()


# --- Utility functions ---
WEEKDAYS_JA = ["月", "火", "水", "木", "金", "土", "日"]


def parse_datetime(value):
    """Convert timestamp value to datetime if possible."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value

    s = str(value).strip().replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        pass

    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M",
                "%Y-%m-%d", "%Y/%m/%d"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def get_record_datetime(row):
    """Use device timestamp first, then server created_at."""
    return parse_datetime(row.timestamp) or parse_datetime(row.created_at)


def avg(values):
    values = [v for v in values if v is not None]
    return sum(values) / len(values) if values else None


def fmt(v, key):
    """DIGITS の桁で四捨五入して表示する."""
    if v is None:
        return "–"
    nd = DIGITS[key]
    return f"{round_half_up(v, nd):.{nd}f}"


def date_labels(dt):
    if dt is None:
        return {"long": "日付不明", "short": "日付不明"}
    wd = WEEKDAYS_JA[dt.weekday()]
    return {
        "long": f"{dt.year}年{dt.month}月{dt.day}日（{wd}）",
        "short": f"{dt.year}/{dt.month:02d}/{dt.day:02d}",
    }


def build_groups(rows):
    """Group records by date (newest date first); records in each group run from old to new."""
    groups = {}
    for row in rows:
        dt = get_record_datetime(row)
        key = dt.strftime("%Y-%m-%d") if dt else "unknown"
        g = groups.setdefault(key, {"key": key, "dt": dt, "items": []})
        g["items"].append((dt, row))

    known = sorted((g for g in groups.values() if g["dt"] is not None), key=lambda g: g["key"], reverse=True)
    unknown = [g for g in groups.values() if g["dt"] is None]

    out = OrderedDict()
    for g in known + unknown:
        g["items"].sort(key=lambda it: (it[0] is None, it[0] or datetime.min, it[1].id))
        g["count"] = len([1 for _, r in g["items"] if not r.device_on])
        g["labels"] = date_labels(g["dt"])
        out[g["key"]] = g
    return out


def summarize(group):
    harvest = [(dt, r) for dt, r in group["items"] if not r.device_on]
    masses = [r.mass for _, r in harvest]
    dists = [r.distance for _, r in harvest]
    temps = [r.temp for _, r in harvest]
    times = [dt for dt, _ in harvest if dt is not None]

    grade_counts = OrderedDict((n, 0) for n in GRADE_NAMES)
    for _, r in harvest:
        g = get_size_class(r.mass)
        if g in grade_counts:
            grade_counts[g] += 1

    records = []
    for dt, r in group["items"]:
        records.append({
            "id": r.id,
            "device_on": bool(r.device_on),
            "time": dt.strftime("%H:%M:%S") if dt else "–",
            "mass": r.mass,
            "distance": r.distance,
            "temp": r.temp,
            "grade": get_size_class(r.mass),
        })

    return {
        "count": len(harvest),
        "avg_mass": avg(masses),
        "avg_distance": avg(dists),
        "avg_temp": avg(temps),
        "first_time": min(times).strftime("%H:%M") if times else None,
        "last_time": max(times).strftime("%H:%M") if times else None,
        "records": records,
        "chart": {
            "grades": GRADE_NAMES,
            "grade_counts": list(grade_counts.values()),
            "grade_ranges": [grade_range_label(n) for n in GRADE_NAMES],
            "points": [{"x": r.distance, "y": r.mass, "t": dt.strftime("%H:%M:%S") if dt else ""}
                       for dt, r in harvest if r.distance is not None and r.mass is not None],
            "temp_times": [dt.strftime("%H:%M:%S") if dt else "" for dt, r in harvest],
            "temps": temps,
        },
    }


def latest_state():
    count = db.session.query(func.count(HarvestData.id)).scalar() or 0
    max_id = db.session.query(func.max(HarvestData.id)).scalar() or 0
    return {"count": int(count), "max_id": int(max_id)}


# --- Dashboard page ---
@app.route("/")
def index():
    rows = (
        HarvestData.query
        .order_by(HarvestData.created_at.desc())
        .limit(2000)
        .all()
    )
    groups = build_groups(rows)

    selected_key = request.args.get("date")
    if selected_key not in groups:
        selected_key = next(iter(groups), None)

    selected = groups.get(selected_key)
    summary = summarize(selected) if selected else None

    last_dt = None
    for row in rows:
        dt = get_record_datetime(row)
        if dt and (last_dt is None or dt > last_dt):
            last_dt = dt

    return render_template_string(
        PAGE,
        groups=list(groups.values()),
        selected=selected,
        summary=summary,
        chart_json=json.dumps(summary["chart"] if summary else None, ensure_ascii=False),
        state_json=json.dumps(latest_state()),
        last_received=(f"{last_dt.month}/{last_dt.day} {last_dt.strftime('%H:%M')}" if last_dt else "–"),
        grade_ranges={n: grade_range_label(n) for n in GRADE_NAMES},
        fmt=fmt,
    )


# --- Small JSON endpoint for the page's auto refresh (reload only when new data has arrived) ---
@app.route("/api/state")
def api_state():
    return jsonify(latest_state())


# --- Endpoint for ESP/T-SIM data update (unchanged JSON) ---
@app.route("/update", methods=["POST"])
def update():
    """
    Measurement data:
      {"timestamp": "2026-05-12T10:00:00", "mass": 12.3, "distance": 4.5, "temp": 24.8}
    Device power-on event:
      {"timestamp": "2026-05-12T10:05:00", "device_on": true}
    """
    data = request.get_json(silent=True)
    if not data:
        return "Invalid", 400

    ts = parse_datetime(data.get("timestamp")) or datetime.utcnow()

    if "mass" in data and "distance" in data:
        try:
            mass = float(data["mass"])
            distance = float(data["distance"])
            temp = float(data["temp"]) if data.get("temp") is not None else None
        except (TypeError, ValueError):
            return "Invalid mass, distance, or temperature", 400

        row = HarvestData(timestamp=ts, device_on=False, mass=mass, distance=distance, temp=temp,
                          size=get_size_class(mass), created_at=datetime.utcnow())
    elif "device_on" in data:
        row = HarvestData(timestamp=ts, device_on=True, created_at=datetime.utcnow())
    else:
        return "Invalid structure", 400

    db.session.add(row)
    db.session.commit()
    return "OK", 200


# --- Delete all records ---
@app.route("/clear", methods=["POST"])
def clear():
    HarvestData.query.delete()
    db.session.commit()
    return redirect(url_for("index"))


# --- Delete selected record ---
@app.route("/delete", methods=["POST"])
def delete():
    entry_id = request.form.get("id")
    back_date = request.form.get("date")
    if entry_id is not None:
        try:
            row = db.session.get(HarvestData, int(entry_id))
        except ValueError:
            row = None
        if row:
            db.session.delete(row)
            db.session.commit()
    return redirect(url_for("index", date=back_date) if back_date else url_for("index"))


PAGE = r"""
<!DOCTYPE html>
<html lang="ja">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>いちご収穫データ</title>
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'%3E%3Crect width='32' height='32' rx='7' fill='%230072B2'/%3E%3Cpath d='M16 26c-5 0-8-5-8-9.5 0-3 2.4-4.5 4.5-4.5 1.4 0 2.5.5 3.5.5s2.1-.5 3.5-.5c2.1 0 4.5 1.5 4.5 4.5C24 21 21 26 16 26z' fill='white'/%3E%3Cpath d='M16 12V7M12 9l4 3 4-3' stroke='white' stroke-width='1.8' fill='none' stroke-linecap='round'/%3E%3C/svg%3E">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Noto+Sans+JP:wght@400;500;700&display=swap" rel="stylesheet">
<script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.1/dist/chart.umd.min.js"></script>
<style>
  :root {
    color-scheme: light;
    --page: #f4f6f8;
    --surface-1: #ffffff;
    --surface-2: #f8f9fb;
    --border: #e2e6eb;
    --grid: #eceff2;
    --text-primary: #1b1f24;
    --text-secondary: #5c6570;
    --accent: #0072B2;            /* 論文の図と同じ青 */
    --accent-soft: #e6f1f8;
    --danger: #b3261e;
    /* 規格 S→3L：青の濃淡（順序のある段階） */
    --g1: #84b9f3; --g2: #519ced; --g3: #257de0; --g4: #1b64be; --g5: #0e3d7e;
    --g1-ink: #1b1f24; --g2-ink: #1b1f24; --g3-ink: #ffffff; --g4-ink: #ffffff; --g5-ink: #ffffff;
  }
  @media (prefers-color-scheme: dark) {
    :root:where(:not([data-theme="light"])) {
      color-scheme: dark;
      --page: #111315; --surface-1: #191b1e; --surface-2: #202327; --border: #2c3036; --grid: #2a2e33;
      --text-primary: #eceef0; --text-secondary: #9aa3ad; --accent: #56b4e9; --accent-soft: #17303f;
      --danger: #f2b8b5;
      --g1: #1757ac; --g2: #2370cd; --g3: #338ced; --g4: #6aabf1; --g5: #9dc8f7;
      --g1-ink: #ffffff; --g2-ink: #ffffff; --g3-ink: #ffffff; --g4-ink: #111315; --g5-ink: #111315;
    }
  }
  * { box-sizing: border-box; }
  html, body { margin: 0; }
  body {
    font-family: "Noto Sans JP", "Hiragino Sans", "Yu Gothic UI", "Meiryo", sans-serif;
    background: var(--page); color: var(--text-primary); font-size: 15px; line-height: 1.5;
  }

  /* ---- top bar ---- */
  .topbar {
    display: flex; align-items: center; gap: 16px; padding: 10px 24px;
    background: var(--surface-1); border-bottom: 1px solid var(--border);
  }
  .brand { display: flex; align-items: center; gap: 10px; }
  .brand-mark { width: 30px; height: 30px; border-radius: 8px; background: var(--accent);
                display: grid; place-items: center; }
  .brand-title { font-size: 20px; font-weight: 700; letter-spacing: .02em; }
  .brand-sub { font-size: 13px; color: var(--text-secondary); }
  .topbar .spacer { flex: 1; }
  .status { display: flex; align-items: center; gap: 8px; font-size: 13px; color: var(--text-secondary); }
  .status .dot { width: 8px; height: 8px; border-radius: 50%; background: #2e9e5b; }
  .btn {
    font: inherit; font-size: 13px; padding: 6px 12px; border-radius: 8px; cursor: pointer;
    background: var(--surface-1); color: var(--text-primary); border: 1px solid var(--border);
  }
  .btn:hover { background: var(--surface-2); }
  .btn-danger { color: var(--danger); }

  /* ---- layout ---- */
  .layout { display: grid; grid-template-columns: 180px 1fr; gap: 18px; padding: 16px 24px; }
  .sidebar {
    background: var(--surface-1); border: 1px solid var(--border); border-radius: 12px;
    padding: 12px 8px; align-self: start; position: sticky; top: 16px;
  }
  .sidebar-title { font-size: 13px; font-weight: 700; color: var(--text-secondary); padding: 0 10px 8px; }
  .date-link {
    display: flex; justify-content: space-between; align-items: center; gap: 8px;
    padding: 8px 10px; border-radius: 8px; color: var(--text-primary); text-decoration: none; font-size: 14px;
    font-variant-numeric: tabular-nums;
  }
  .date-link:hover { background: var(--surface-2); }
  .date-link.active { background: var(--accent-soft); font-weight: 700; }
  .date-link .n { font-size: 12px; color: var(--text-secondary); font-weight: 500; }

  .main { min-width: 0; }
  .day-head { display: flex; flex-wrap: wrap; align-items: baseline; column-gap: 14px; row-gap: 2px; margin: 0 0 12px; }
  .day-head h1 { font-size: 22px; margin: 0; font-weight: 700; white-space: nowrap; }
  .day-head .meta { color: var(--text-secondary); font-size: 14px; }

  /* ---- stat tiles ---- */
  .tiles { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 12px; margin-bottom: 12px; }
  .tile {
    background: var(--surface-1); border: 1px solid var(--border); border-radius: 12px; padding: 10px 16px;
    display: flex; justify-content: space-between; align-items: flex-end; gap: 8px; min-height: 76px;
  }
  .tile .label { font-size: 13px; color: var(--text-secondary); font-weight: 500; }
  .tile .value { font-size: 28px; font-weight: 700; line-height: 1.15; margin-top: 4px; }
  .tile .unit { font-size: 15px; font-weight: 500; color: var(--text-secondary); margin-left: 3px; }
  .tile canvas { width: 96px !important; height: 36px !important; }

  /* ---- cards ---- */
  .grid { display: grid; grid-template-columns: 1fr 1fr 1.3fr; gap: 12px; }
  .card { background: var(--surface-1); border: 1px solid var(--border); border-radius: 12px; padding: 14px 16px; min-width: 0; }
  .card h2 { font-size: 15px; margin: 0 0 2px; font-weight: 700; }
  .card .note { font-size: 12px; color: var(--text-secondary); margin: 0 0 8px; }
  .chart-wrap { position: relative; height: 282px; }

  /* ---- table ---- */
  .table-wrap { overflow: auto; max-height: 330px; }
  table { width: 100%; border-collapse: collapse; font-size: 13.5px; font-variant-numeric: tabular-nums; }
  thead th {
    position: sticky; top: 0; background: var(--surface-1); text-align: right; font-weight: 500;
    color: var(--text-secondary); font-size: 12px; padding: 4px 6px 6px; border-bottom: 1px solid var(--border);
    white-space: nowrap;
  }
  tbody td { text-align: right; padding: 3px 6px; border-bottom: 1px solid var(--grid); height: 28px; }
  th.l, td.l { text-align: left; }
  th.c, td.c { text-align: center; }
  tr.device-on td { color: var(--text-secondary); font-size: 12px; text-align: left; background: var(--surface-2); }
  .badge {
    display: inline-block; min-width: 30px; padding: 1px 6px; border-radius: 6px; font-size: 12px;
    font-weight: 700; text-align: center;
  }
  .g-S { background: var(--g1); color: var(--g1-ink); }
  .g-M { background: var(--g2); color: var(--g2-ink); }
  .g-L { background: var(--g3); color: var(--g3-ink); }
  .g-2L { background: var(--g4); color: var(--g4-ink); }
  .g-3L { background: var(--g5); color: var(--g5-ink); }
  .icon-btn {
    border: none; background: none; cursor: pointer; padding: 2px 4px; border-radius: 6px;
    color: var(--text-secondary); line-height: 0;
  }
  .icon-btn:hover { background: var(--surface-2); color: var(--danger); }

  .empty { background: var(--surface-1); border: 1px dashed var(--border); border-radius: 12px; padding: 40px;
           text-align: center; color: var(--text-secondary); }

  @media (max-width: 1180px) {
    .grid { grid-template-columns: 1fr 1fr; }
    .grid .card-table { grid-column: 1 / -1; }
    .table-wrap { max-height: none; }
  }
  @media (max-width: 760px) {
    .topbar { flex-wrap: wrap; padding: 10px 14px; }
    .brand-sub { display: none; }
    .layout { grid-template-columns: 1fr; padding: 12px; gap: 12px; }
    .sidebar { position: static; display: flex; gap: 6px; overflow-x: auto; padding: 8px; }
    .sidebar-title { display: none; }
    .date-link { white-space: nowrap; }
    .tiles { grid-template-columns: 1fr 1fr; }
    .grid { grid-template-columns: 1fr; }
    .tile canvas { display: none; }
  }
</style>
</head>
<body>
<header class="topbar">
  <div class="brand">
    <div class="brand-mark" aria-hidden="true">
      <svg width="18" height="18" viewBox="0 0 24 24" fill="none">
        <path d="M12 7c4.5 0 7 2.3 7 5.6C19 17 15.3 21 12 21s-7-4-7-8.4C5 9.3 7.5 7 12 7z" fill="#fff"/>
        <path d="M12 7.2c-.6-1.8-2-2.9-3.8-3.2M12 7.2c.6-1.8 2-2.9 3.8-3.2M12 7.2V3" stroke="#fff" stroke-width="1.6" stroke-linecap="round"/>
      </svg>
    </div>
    <div>
      <div class="brand-title">いちご収穫データ</div>
      <div class="brand-sub">指装着型デバイスで記録した果実の大きさ・果重・温度</div>
    </div>
  </div>
  <div class="spacer"></div>
  <div class="status"><span class="dot" aria-hidden="true"></span>最終受信 {{ last_received }}</div>
  <form method="post" action="/clear" onsubmit="return confirm('すべてのデータを削除します。よろしいですか？');">
    <button class="btn btn-danger" type="submit">全件削除</button>
  </form>
</header>

<div class="layout">
  <nav class="sidebar" aria-label="収穫日">
    <div class="sidebar-title">収穫日</div>
    {% for g in groups %}
      <a class="date-link {% if selected and g.key == selected.key %}active{% endif %}" href="/?date={{ g.key }}">
        <span>{{ g.labels.short }}</span><span class="n">{{ g.count }} 件</span>
      </a>
    {% else %}
      <div class="date-link">データなし</div>
    {% endfor %}
  </nav>

  <main class="main">
  {% if not summary %}
    <div class="empty">まだ収穫データがありません。デバイスから送信すると、ここに表示されます。</div>
  {% else %}
    <div class="day-head">
      <h1>{{ selected.labels.long }}</h1>
      <div class="meta">
        {{ summary.count }} 件の収穫データ
        {% if summary.first_time %}（{{ summary.first_time }}〜{{ summary.last_time }}）{% endif %}
      </div>
    </div>

    <section class="tiles" aria-label="この日のまとめ">
      <div class="tile"><div><div class="label">収穫数</div>
        <div class="value">{{ summary.count }}<span class="unit">件</span></div></div></div>
      <div class="tile"><div><div class="label">平均果重</div>
        <div class="value">{{ fmt(summary.avg_mass, 'mass') }}<span class="unit">g</span></div></div></div>
      <div class="tile"><div><div class="label">平均の指の間隔（果径）</div>
        <div class="value">{{ fmt(summary.avg_distance, 'distance') }}<span class="unit">cm</span></div></div></div>
      <div class="tile"><div><div class="label">平均温度</div>
        <div class="value">{{ fmt(summary.avg_temp, 'temp') }}<span class="unit">°C</span></div></div>
        <canvas id="tempSpark" aria-label="温度の推移" role="img"></canvas></div>
    </section>

    <section class="grid">
      <div class="card">
        <h2>規格ごとの果数</h2>
        <p class="note">果重から判定（境界 8・10・14・21 g）</p>
        <div class="chart-wrap"><canvas id="gradeChart" role="img" aria-label="規格ごとの果数"></canvas></div>
      </div>
      <div class="card">
        <h2>指の間隔と果重</h2>
        <p class="note">1 点が 1 個の果実</p>
        <div class="chart-wrap"><canvas id="scatterChart" role="img" aria-label="指の間隔と果重の散布図"></canvas></div>
      </div>
      <div class="card card-table">
        <h2>収穫データ</h2>
        <p class="note">新しいデータが届くと自動で更新</p>
        <div class="table-wrap">
          <table>
            <thead><tr>
              <th class="l">時刻</th><th>指の間隔 [cm]</th><th>果重 [g]</th><th class="c">規格</th><th>温度 [°C]</th><th></th>
            </tr></thead>
            <tbody>
            {% for r in summary.records %}
              {% if r.device_on %}
                <tr class="device-on"><td colspan="6">電源オン {{ r.time }}</td></tr>
              {% else %}
                <tr>
                  <td class="l">{{ r.time }}</td>
                  <td>{{ fmt(r.distance, 'distance') }}</td>
                  <td>{{ fmt(r.mass, 'mass') }}</td>
                  <td class="c">{% if r.grade %}<span class="badge g-{{ r.grade }}" title="{{ grade_ranges[r.grade] }}">{{ r.grade }}</span>{% else %}–{% endif %}</td>
                  <td>{{ fmt(r.temp, 'temp') }}</td>
                  <td class="c">
                    <form method="post" action="/delete" style="display:inline" onsubmit="return confirm('この記録を削除しますか？');">
                      <input type="hidden" name="id" value="{{ r.id }}">
                      <input type="hidden" name="date" value="{{ selected.key }}">
                      <button class="icon-btn" type="submit" aria-label="この記録を削除" title="削除">
                        <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M4 7h16M10 11v6M14 11v6M6 7l1 13h10l1-13M9 7V4h6v3"/></svg>
                      </button>
                    </form>
                  </td>
                </tr>
              {% endif %}
            {% endfor %}
            </tbody>
          </table>
        </div>
      </div>
    </section>
  {% endif %}
  </main>
</div>

<script>
const chart = {{ chart_json|safe }};
let state = {{ state_json|safe }};

function css(name) { return getComputedStyle(document.documentElement).getPropertyValue(name).trim(); }

if (chart && window.Chart) {
  const text2 = css("--text-secondary"), grid = css("--grid"), surface = css("--surface-1"), accent = css("--accent");
  const gradeColors = ["--g1", "--g2", "--g3", "--g4", "--g5"].map(css);
  Chart.defaults.font.family = getComputedStyle(document.body).fontFamily;
  Chart.defaults.font.size = 13;
  Chart.defaults.color = text2;

  const axis = (title) => ({
    title: { display: !!title, text: title, color: text2, font: { size: 13 } },
    grid: { color: grid, lineWidth: 1, drawTicks: false },
    border: { display: false },
    ticks: { color: text2, padding: 6 },
  });

  // 棒の上に果数を書く（棒の先端の値ラベル）
  const capLabels = {
    id: "capLabels",
    afterDatasetsDraw(c) {
      const { ctx } = c;
      const meta = c.getDatasetMeta(0);
      ctx.save();
      ctx.fillStyle = css("--text-primary");
      ctx.font = "700 14px " + Chart.defaults.font.family;
      ctx.textAlign = "center"; ctx.textBaseline = "bottom";
      meta.data.forEach((bar, i) => {
        const v = c.data.datasets[0].data[i];
        ctx.fillText(String(v), bar.x, bar.y - 4);
      });
      ctx.restore();
    },
  };

  const maxCount = Math.max(1, ...chart.grade_counts);
  new Chart(document.getElementById("gradeChart"), {
    type: "bar",
    data: { labels: chart.grades, datasets: [{
      data: chart.grade_counts, backgroundColor: gradeColors,
      maxBarThickness: 24, borderRadius: { topLeft: 4, topRight: 4 }, borderSkipped: "bottom",
    }]},
    options: {
      maintainAspectRatio: false, animation: false,
      layout: { padding: { top: 18 } },
      plugins: { legend: { display: false },
        tooltip: { callbacks: {
          title: (it) => it[0].label + "（" + chart.grade_ranges[it[0].dataIndex] + "）",
          label: (it) => it.raw + " 個" } } },
      scales: {
        x: { ...axis("規格"), grid: { display: false } },
        y: { ...axis("果数 [個]"), beginAtZero: true, suggestedMax: maxCount,
             ticks: { color: text2, precision: 0, stepSize: maxCount > 10 ? undefined : 1, padding: 6 } },
      },
    },
    plugins: [capLabels],
  });

  new Chart(document.getElementById("scatterChart"), {
    type: "scatter",
    data: { datasets: [{
      data: chart.points, backgroundColor: accent, borderColor: surface, borderWidth: 2,
      pointRadius: 5, pointHoverRadius: 7, pointHitRadius: 10,
    }]},
    options: {
      maintainAspectRatio: false, animation: false,
      plugins: { legend: { display: false },
        tooltip: { callbacks: {
          label: (it) => (it.raw.t ? it.raw.t + "  " : "") + it.raw.x.toFixed(1) + " cm, " + Math.round(it.raw.y) + " g" } } },
      scales: {
        x: { ...axis("指の間隔 [cm]"), suggestedMin: 2, suggestedMax: 5 },
        y: { ...axis("果重 [g]"), suggestedMin: 0, suggestedMax: 35 },
      },
    },
  });

  const spark = document.getElementById("tempSpark");
  const temps = chart.temps.filter((v) => v !== null);
  if (spark && temps.length > 1 && Math.max(...temps) - Math.min(...temps) >= 0.5) {   // 変化がほぼない日は出さない
    new Chart(spark, {
      type: "line",
      data: { labels: chart.temp_times, datasets: [{
        data: chart.temps, borderColor: text2, borderWidth: 2, pointRadius: 0, tension: 0.3, spanGaps: true }]},
      options: {
        maintainAspectRatio: false, animation: false, events: [],
        plugins: { legend: { display: false }, tooltip: { enabled: false } },
        scales: { x: { display: false }, y: { display: false,
          suggestedMin: Math.min(...temps) - 1, suggestedMax: Math.max(...temps) + 1 } },
      },
    });
  } else if (spark) { spark.remove(); }
}

// 新しいデータが届いたときだけ再読み込みする
setInterval(async () => {
  try {
    const r = await fetch("/api/state", { cache: "no-store" });
    if (!r.ok) return;
    const s = await r.json();
    if (s.count !== state.count || s.max_id !== state.max_id) location.reload();
  } catch (e) { /* ignore network errors */ }
}, 5000);
</script>
</body>
</html>
"""


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 10000)), debug=True)
