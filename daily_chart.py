#!/usr/bin/env python3
"""Daily solar report chart for Tesla Solar Bot.

Usage:
    python3 daily_chart.py [--date YYYY-MM-DD] [--config path]

Writes charts/solar-YYYY-MM-DD.png (1200x1000) next to this script and prints
the path. Needs matplotlib (python3 -m pip install matplotlib).

Top panel:    the last 14 days of actual production from production_log.csv
              (written by tesla_fleet.py backfill) as bars, with the clear-sky
              max for each day as a line. If there is no log yet, the clear-sky
              line is shown with a "no production data" note.
Bottom panel: the day's expected output by hour for each roof face in the
              config, plus the total (kW), from the scoring script's own hourly
              weather model (blended sources). The title shows the scores.

Requires: pip install matplotlib
"""
from __future__ import annotations

import argparse
import csv
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import tesla_solar_bot as sb  # noqa: E402  (reuse the scoring model; nothing is duplicated)

# Same file and columns that tesla_fleet.py backfill writes (next to the script).
LOG_PATH = HERE / "production_log.csv"
CHART_DIR = HERE / "charts"
DAYS = 14

C_BAR = "#F2A900"          # actual production
C_BAR_PARTIAL = "#F8D48A"  # not-yet-final day
C_CLEAR = "#3B4A5A"        # clear-sky max line
C_TOTAL = "#222222"
C_CLEAR_HOURLY = "#9AA5B1"
FACE_COLORS = ["#E07B00", "#2F6DB5", "#2E8B57", "#9B3D9B", "#C0392B", "#00838F",
               "#8D6E63", "#7F8C00"]
FACE_STYLES = ["-", "--", "-.", ":"]


def load_log(path: Path = LOG_PATH) -> dict[date, dict]:
    """Read date, total_generated_kwh and is_final from the production log."""
    out: dict[date, dict] = {}
    if not path.exists():
        return out
    try:
        with path.open(newline="", encoding="utf-8-sig") as fh:
            for row in csv.DictReader(fh):
                try:
                    d = date.fromisoformat((row.get("date") or "").strip())
                    kwh = float(row["total_generated_kwh"])
                except (KeyError, ValueError, AttributeError, TypeError):
                    continue
                raw_final = str(row.get("is_final", "")).strip().lower()
                final = raw_final in ("true", "1", "yes") if raw_final else True
                # Later rows for the same date replace earlier ones.
                out[d] = {"kwh": kwh, "final": final}
    except OSError:
        return {}
    return out


def face_labels(cfg) -> list[tuple[str, str]]:
    """Return (model key, display label) for every roof face, in config order."""
    out = []
    seen: dict[str, int] = {}
    for i, p in enumerate(cfg.planes):
        label = (p.name or f"face {i + 1}").strip()
        n = seen.get(label.lower(), 0) + 1
        seen[label.lower()] = n
        if n > 1:
            label = f"{label} ({n})"
        out.append((p.key, label))
    return out


def face_scale(cfg) -> tuple[dict[str, float], str, bool]:
    """Scale per face to turn irradiance into power.

    With panel wattage known: kW (kW per face at 1000 W/m2). Otherwise:
    panel-weighted share, so the total is in 'panel-equivalents' units.
    """
    if all(cfg.plane_kw(p) for p in cfg.planes):
        return {p.key: float(cfg.plane_kw(p)) for p in cfg.planes}, "Power (kW)", True
    total = cfg.total_panels or 1
    return {p.key: p.panels / total for p in cfg.planes}, "Relative output", False


def hourly_expected(day: date, cfg) -> tuple[dict, dict, list]:
    """Return (hourly dict, info, notes) using the scoring script's own functions."""
    notes: list[str] = []
    annual = sb.annual_clearsky(day.year, cfg)
    clear = annual.days.get(day) or sb.clearsky_day(day, cfg)
    max_pot = sb.score_against_peak(clear.combined_kwh_m2, annual.peak_kwh_m2)
    scale, unit, kw_known = face_scale(cfg)
    faces = face_labels(cfg)

    slots = sb.day_slots(day, cfg)
    today = datetime.now(cfg.tz).date()
    weather, results = sb.weather_report(day, cfg, today=today)
    used = [r for r in results if r.status == "ok" and r.weight > 0]
    failed = [r.label for r in results if r.status != "ok"]

    if used:
        blended = used[0].slots if len(used) == 1 else sb.blend_slots(cfg, slots, used)
        mode = "weather"
    else:
        blended = None
        mode = "clear"
        notes.append("All weather sources failed; hourly curve is clear-sky only.")

    hours: list[float] = []
    per_face: dict[str, list[float]] = {key: [] for key, _ in faces}
    total: list[float] = []
    clear_total: list[float] = []
    for s in slots:
        local_start = s.start.astimezone(cfg.tz)
        h = local_start.hour + local_start.minute / 60.0
        # Clear-sky reference (no temperature correction, like max potential).
        c_poa = sb._slot_poa(s, cfg, *s.clear)
        c_kw = sum((max(c_poa[p.key], 0.0) / sb.STF_IRRADIANCE) * scale[p.key] for p in cfg.planes)
        per: dict[str, float] = {}
        if blended is not None and s.start in blended:
            r = blended[s.start]
            temp = sb.STC_TEMP_C if r.get("temp") is None else float(r["temp"])
            wind = 1.0 if r.get("wind") is None else float(r["wind"])
            for p in cfg.planes:
                poa = max(float(r["poa"][p.key]), 0.0)
                tf = sb.temp_factor(sb.cell_temperature_c(poa, temp, wind), cfg.temp_coeff)
                per[p.key] = (poa * tf / sb.STF_IRRADIANCE) * scale[p.key]
        elif blended is None:
            for p in cfg.planes:
                per[p.key] = (max(c_poa[p.key], 0.0) / sb.STF_IRRADIANCE) * scale[p.key]
        # Plot at the middle of the hour.
        hours.append(h + 0.5)
        for key, _ in faces:
            per_face[key].append(per.get(key, 0.0))
        total.append(sum(per.values()))
        clear_total.append(c_kw)

    wx_score = None
    if weather is not None:
        wx_score = sb.score_against_peak(weather.combined_kwh_m2, annual.peak_kwh_m2)

    info = {
        "mode": mode,
        "max_potential": max_pot,
        "weather_score": wx_score,
        "expected": sum(total),
        "unit": unit,
        "kw_known": kw_known,
        "used": [r.label for r in used],
        "failed": failed,
        "annual": annual,
        "faces": faces,
        "scale": scale,
    }
    return {"hours": hours, "faces": per_face, "total": total, "clear": clear_total}, info, notes


def clear_day_value(d: date, day: date, cfg, annual, scale: dict[str, float]) -> float:
    """Clear-sky max for day d in the same units as the hourly panel (kWh if known)."""
    cd = annual.days.get(d) if d.year == day.year else None
    cd = cd or sb.clearsky_day(d, cfg)
    total = 0.0
    for p in cfg.planes:
        pd = cd.planes.get(p.key)
        if pd is not None:
            total += pd.kwh_m2 * scale[p.key]
    return total


def fmt_day(d: date) -> str:
    return d.strftime("%a %b ") + str(d.day)


def build(day: date, cfg, out_path: Path, log_path: Path = LOG_PATH) -> Path:
    try:
        import matplotlib
    except ImportError:
        raise SystemExit("matplotlib is required for the chart: python3 -m pip install matplotlib")
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.lines import Line2D
    from matplotlib.patches import Patch

    log = load_log(log_path)
    hourly, info, notes = hourly_expected(day, cfg)
    annual = info["annual"]
    scale = info["scale"]
    kw_known = info["kw_known"]
    energy_unit = "kWh" if kw_known else "relative"

    plt.rcParams.update({
        "font.size": 15,
        "axes.titlesize": 19,
        "axes.titleweight": "bold",
        "axes.labelsize": 16,
        "xtick.labelsize": 13,
        "ytick.labelsize": 14,
        "legend.fontsize": 14,
        "axes.spines.top": False,
        "axes.spines.right": False,
    })
    fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(12, 10), dpi=100)

    # ---------------- Panel 1: last 14 days ----------------
    days = [day - timedelta(days=i) for i in range(DAYS - 1, -1, -1)]
    xs = list(range(DAYS))
    actual = [log.get(d) for d in days]
    have_any = any(a is not None for a in actual)
    clear_vals = [clear_day_value(d, day, cfg, annual, scale) for d in days]

    heights = [a["kwh"] if a else 0.0 for a in actual]
    colors = [C_BAR if (a and a["final"]) else C_BAR_PARTIAL for a in actual]
    ax1.bar(xs, heights, width=0.68, color=colors, zorder=2)
    if kw_known:
        ax1.plot(xs, clear_vals, color=C_CLEAR, marker="o", markersize=7, linewidth=2.2, zorder=3)
    else:
        # Without panel wattage the clear-sky max is not in kWh, so it cannot
        # be compared with the logged kWh bars.
        clear_vals = [0.0] * len(days)

    top = max(heights + [c for c in clear_vals if c] + [1.0])
    if have_any:
        for x, a, h in zip(xs, actual, heights):
            if a is None:
                ax1.text(x, top * 0.03, "no\ndata", ha="center", va="bottom", fontsize=12, color="#777777")
            else:
                label = f"{h:.1f}" + ("" if a["final"] else "*")
                c = clear_vals[x] or 0.0
                near_line = abs(h - c) < top * 0.09
                if h >= top * 0.22 and not near_line:
                    ax1.text(x, h - top * 0.02, label, ha="center", va="top", fontsize=12,
                             color="#3A2A00", fontweight="bold")
                else:
                    y = max(h, c if near_line else h) + top * 0.02
                    ax1.text(x, y, label, ha="center", va="bottom", fontsize=12)
    else:
        why = "No production log yet" if not log_path.exists() else "No production data for these days"
        ax1.text(0.5, 0.55, f"{why}\n(run tesla_fleet.py backfill to add actual production)",
                 transform=ax1.transAxes, ha="center", va="center", fontsize=15, color="#555555",
                 bbox=dict(boxstyle="round,pad=0.6", facecolor="white", edgecolor="#CCCCCC", alpha=0.9))

    finals = [a["kwh"] for a in actual if a and a["final"]]
    total_txt = f"   |   {sum(finals):.0f} kWh total" if finals else ""
    ax1.set_title(f"Actual production, last {DAYS} days (through {fmt_day(day)}){total_txt}", loc="left", pad=34)
    ax1.set_ylabel("Energy (kWh)")
    ax1.set_xticks(xs)
    ax1.set_xticklabels([d.strftime("%m/%d") for d in days], rotation=45, ha="right")
    ax1.set_xlim(-0.6, DAYS - 0.4)
    ax1.set_ylim(0, top * 1.2)
    ax1.grid(axis="y", color="#E3E3E3", zorder=0)
    handles = []
    if have_any:
        handles.append(Patch(color=C_BAR, label="Actual (kWh)"))
        if any(a and not a["final"] for a in actual):
            handles.append(Patch(color=C_BAR_PARTIAL, label="Actual, not final (*)"))
    if kw_known:
        handles.append(Line2D([], [], color=C_CLEAR, marker="o", linewidth=2.2,
                              label=f"Clear-sky max ({energy_unit})"))
    elif not have_any:
        ax1.text(0.5, 0.3, "Clear-sky max needs panel_watts or system_kw in the config",
                 transform=ax1.transAxes, ha="center", va="center", fontsize=13, color="#777777")
    if handles:
        ax1.legend(handles=handles, loc="lower left", bbox_to_anchor=(0.0, 1.0), ncol=len(handles),
                   frameon=False, borderaxespad=0.2)

    # ---------------- Panel 2: the day's expected output by hour ----------------
    hh = hourly["hours"]
    ax2.plot(hh, hourly["clear"], color=C_CLEAR_HOURLY, linewidth=2, linestyle="--", label="Clear-sky total")
    faces = info["faces"]
    # With a single face, its curve is the total; draw only the total.
    for i, (key, label) in enumerate(faces if len(faces) > 1 else []):
        ax2.plot(hh, hourly["faces"][key], color=FACE_COLORS[i % len(FACE_COLORS)],
                 linestyle=FACE_STYLES[(i // len(FACE_COLORS)) % len(FACE_STYLES)],
                 linewidth=2.6, label=label[:1].upper() + label[1:])
    ax2.plot(hh, hourly["total"], color=C_TOTAL, linewidth=3.2, label="Total (expected)")
    ax2.fill_between(hh, hourly["total"], color=C_TOTAL, alpha=0.06)

    wx = info["weather_score"]
    wx_txt = f"{wx:.0f}" if wx is not None else "n/a"
    word = "Expected" if info["mode"] == "weather" else "Clear-sky"
    unit_txt = " kWh" if kw_known else ""
    kwh_txt = f"   |   {word.lower()} {info['expected']:.1f}{unit_txt}"
    ax2.set_title(
        f"{word} output by hour, {fmt_day(day)}\n"
        f"Weather-adjusted score {wx_txt}   |   Max potential {info['max_potential']:.0f}{kwh_txt}",
        loc="left", pad=12, fontsize=18,
    )
    ax2.set_ylabel(info["unit"])
    ax2.set_xlabel(f"Hour of day ({sb._zone_label(cfg.timezone)})")

    lit = [h for h, c, t in zip(hh, hourly["clear"], hourly["total"]) if c > 0.05 * max(hourly["clear"] + [1e-9]) or t > 0]
    lo = max(0, int(min(lit)) - 1) if lit else 5
    hi = min(24, int(max(lit)) + 2) if lit else 19
    if hi - lo < 4:
        lo, hi = max(0, lo - 2), min(24, hi + 2)
    ax2.set_xlim(lo, hi)
    ticks = list(range(lo, hi + 1))
    ax2.set_xticks(ticks)
    ax2.set_xticklabels([f"{t % 12 or 12}{'am' if t < 12 or t == 24 else 'pm'}" for t in ticks],
                        rotation=0 if len(ticks) <= 15 else 45)
    peak = max(hourly["clear"] + hourly["total"] + [1e-3])
    ax2.set_ylim(0, peak * 1.3)
    n_legend = (len(faces) if len(faces) > 1 else 0) + 2
    ax2.legend(loc="upper left", ncol=min(n_legend, 5), frameon=False,
               fontsize=14 if n_legend <= 5 else 12)

    foot = []
    if info["used"]:
        foot.append("Weather: " + " + ".join(info["used"])
                    + (f" (unavailable: {', '.join(info['failed'])})" if info["failed"] else ""))
    panels = sum(p.panels for p in cfg.planes)
    foot.append(f"Model: {panels} panels ({', '.join(f'{p.panels} {lbl}' for p, (_, lbl) in zip(cfg.planes, faces))})")
    if not kw_known:
        foot.append("No panel wattage: relative units")
    foot.extend(notes)
    fig.text(0.01, 0.005, "   |   ".join(foot), fontsize=11, color="#666666", ha="left", va="bottom")

    fig.tight_layout(rect=(0, 0.02, 1, 1), h_pad=3.0)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path, dpi=100)
    plt.close(fig)
    return out_path


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Make the daily solar report chart PNG.")
    ap.add_argument("--date", help="YYYY-MM-DD (default: today in the configured timezone)")
    ap.add_argument("--config", help="config file (default: config.toml next to this script)")
    args = ap.parse_args(argv)
    try:
        cfg = sb.load_config(sb.find_config_path(args.config))
    except (FileNotFoundError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    try:
        day = date.fromisoformat(args.date) if args.date else datetime.now(cfg.tz).date()
    except ValueError:
        print(f"error: --date must be YYYY-MM-DD, got {args.date!r}", file=sys.stderr)
        return 2
    out = build(day, cfg, CHART_DIR / f"solar-{day.isoformat()}.png")
    print(out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
