#!/usr/bin/env python3
"""Tesla Solar Bot: daily max-potential and weather-adjusted solar scores for a roof.

Reads config.toml next to this script (or --config PATH). Copy config.example.toml
to config.toml and fill in your own location and arrays.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

# ---------------------------------------------------------------------------
# Physical / model constants
# ---------------------------------------------------------------------------

SOLAR_CONSTANT = 1366.1  # W/m², ASTM E490 / typical PV use
STF_IRRADIANCE = 1000.0  # W/m² at STC
STC_TEMP_C = 25.0
DEFAULT_ALBEDO = 0.2
# Sandia open-rack glass/polymer module-temperature coefficients.
SANDIA_A = -3.56
SANDIA_B = -0.075
SANDIA_DELTA_T = 3.0  # °C, cell-to-backsheet at 1000 W/m²
# Perfect-conditions (very clear) Linke turbidity: clean air is ~2.0, with a
# small summer water-vapor bump. Typical haze is left to the weather score.
LINKE_CLEAR_WINTER = 2.0
LINKE_CLEAR_SUMMER = 2.4
DEFAULT_STEP_MINUTES = 10
DEFAULT_PANEL_WATTS = 400  # labeled assumption
DEFAULT_TEMP_COEFF = -0.004  # -0.4 %/°C
DEFAULT_LAT = 40.0  # placeholder; set lat/lon in config.toml
DEFAULT_LON = -75.0
DEFAULT_TZ = "America/New_York"
DEFAULT_ELEVATION_M = 30.0

FORECAST_API = "https://api.open-meteo.com/v1/forecast"
ARCHIVE_API = "https://archive-api.open-meteo.com/v1/archive"


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

@dataclass
class Plane:
    name: str
    azimuth: float  # deg, 0=N, 90=E, 180=S, 270=W
    tilt: float  # deg from horizontal
    panels: int
    watts: float | None = None  # overrides site panel_watts if set

    @property
    def key(self) -> str:
        return self.name.strip().lower()


@dataclass
class Config:
    lat: float = DEFAULT_LAT
    lon: float = DEFAULT_LON
    timezone: str = DEFAULT_TZ
    elevation_m: float = DEFAULT_ELEVATION_M
    albedo: float = DEFAULT_ALBEDO
    temp_coeff: float = DEFAULT_TEMP_COEFF
    panel_watts: float | None = DEFAULT_PANEL_WATTS
    panel_watts_is_assumption: bool = True
    system_kw: float | None = None
    planes: list[Plane] = field(default_factory=list)
    step_minutes: int = DEFAULT_STEP_MINUTES
    weather: dict = field(default_factory=dict)  # optional [weather] table

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    @property
    def total_panels(self) -> int:
        return sum(p.panels for p in self.planes)

    def watts_for(self, plane: Plane) -> float | None:
        if plane.watts is not None:
            return plane.watts
        if self.panel_watts is not None:
            return self.panel_watts
        if self.system_kw is not None and self.total_panels:
            return (self.system_kw * 1000.0) / self.total_panels
        return None

    def plane_kw(self, plane: Plane) -> float | None:
        w = self.watts_for(plane)
        if w is None:
            return None
        return plane.panels * w / 1000.0

    def system_kw_dc(self) -> float | None:
        parts = [self.plane_kw(p) for p in self.planes]
        if any(v is None for v in parts):
            return None
        return sum(parts)  # type: ignore[arg-type]


def _pitch_to_tilt(pitch: str | float | int) -> float:
    if isinstance(pitch, (int, float)):
        return math.degrees(math.atan(float(pitch) / 12.0))
    text = str(pitch).strip().lower().replace(":", "/")
    if "/" in text:
        rise, run = text.split("/", 1)
        return math.degrees(math.atan(float(rise) / float(run)))
    return math.degrees(math.atan(float(text) / 12.0))


def _as_float(value, default=None):
    if value is None:
        return default
    return float(value)


def _load_mapping(path: Path) -> dict:
    data = path.read_bytes()
    if path.suffix.lower() == ".json":
        parsed = json.loads(data.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError(f"{path} must contain a JSON object")
        return parsed
    return tomllib.loads(data.decode("utf-8"))


def _planes_from_mapping(raw_planes, default_watts: float | None) -> list[Plane]:
    planes: list[Plane] = []
    for item in raw_planes:
        name = str(item.get("name") or f"plane{len(planes) + 1}")
        if "tilt" in item and item["tilt"] is not None:
            tilt = float(item["tilt"])
        elif "pitch" in item and item["pitch"] is not None:
            tilt = _pitch_to_tilt(item["pitch"])
        else:
            raise ValueError(f"plane {name!r} needs tilt (degrees) or pitch (e.g. '4/12')")
        watts = item.get("watts") or item.get("panel_watts")
        planes.append(
            Plane(
                name=name,
                azimuth=float(item["azimuth"]),
                tilt=tilt,
                panels=int(item.get("panels") or item.get("panel_count") or 0),
                watts=float(watts) if watts is not None else None,
            )
        )
    if not planes:
        raise ValueError("config must list at least one roof plane")
    if any(p.panels <= 0 for p in planes):
        raise ValueError("each plane needs a positive panel count")
    return planes


def default_planes() -> list[Plane]:
    # Placeholder: one south-facing array at 30°. Real arrays come from config.toml.
    return [Plane(name="south", azimuth=180.0, tilt=30.0, panels=10)]


def find_config_path(explicit: str | None) -> Path | None:
    if explicit:
        path = Path(explicit).expanduser()
        if not path.is_file():
            raise FileNotFoundError(f"config file not found: {path}")
        return path
    script_dir = Path(__file__).resolve().parent
    for name in ("config.toml", "config.json"):
        candidate = script_dir / name
        if candidate.is_file():
            return candidate
    raise FileNotFoundError(
        f"no config.toml in {script_dir}; copy config.example.toml to config.toml "
        "and fill in your site, or pass --config PATH"
    )


def load_config(path: Path | None) -> Config:
    cfg = Config(planes=default_planes())
    if path is None:
        return cfg
    raw = _load_mapping(path)
    cfg.lat = _as_float(raw.get("lat", raw.get("latitude")), cfg.lat)
    cfg.lon = _as_float(raw.get("lon", raw.get("longitude")), cfg.lon)
    cfg.timezone = str(raw.get("timezone", raw.get("tz", cfg.timezone)))
    cfg.elevation_m = _as_float(raw.get("elevation_m", raw.get("elevation")), cfg.elevation_m)
    cfg.albedo = _as_float(raw.get("albedo"), cfg.albedo)
    cfg.temp_coeff = _as_float(raw.get("temp_coeff", raw.get("temperature_coefficient")), cfg.temp_coeff)
    if "panel_watts" in raw or "module_watts" in raw:
        value = raw.get("panel_watts", raw.get("module_watts"))
        cfg.panel_watts = None if value is None else float(value)
        cfg.panel_watts_is_assumption = bool(raw.get("panel_watts_is_assumption", True))
    if raw.get("system_kw") is not None:
        cfg.system_kw = float(raw["system_kw"])
    if raw.get("step_minutes") is not None:
        cfg.step_minutes = int(raw["step_minutes"])
    if isinstance(raw.get("weather"), dict):
        cfg.weather = dict(raw["weather"])
    if raw.get("planes"):
        cfg.planes = _planes_from_mapping(raw["planes"], cfg.panel_watts)
    return cfg


def parse_plane_flag(text: str) -> Plane:
    # name:azimuth:tilt:panels[:watts]
    parts = [p.strip() for p in text.split(":")]
    if len(parts) < 4:
        raise argparse.ArgumentTypeError(
            "plane must be name:azimuth:tilt:panels[:watts] (tilt in degrees, azimuth 0=N 90=E)"
        )
    watts = float(parts[4]) if len(parts) >= 5 and parts[4] else None
    return Plane(
        name=parts[0],
        azimuth=float(parts[1]),
        tilt=float(parts[2]),
        panels=int(parts[3]),
        watts=watts,
    )


# ---------------------------------------------------------------------------
# Solar position — NOAA Solar Calculator (Meeus-based, SPA-style)
# ---------------------------------------------------------------------------

@dataclass
class SunPos:
    zenith: float  # geometric, degrees
    apparent_zenith: float  # refraction-corrected, degrees
    azimuth: float  # 0=N, 90=E, 180=S, 270=W
    declination: float
    hour_angle: float
    elevation: float
    apparent_elevation: float
    dni_extra: float  # W/m², beam at TOA
    equation_of_time: float  # minutes


def _julian_day_utc(dt: datetime) -> float:
    utc = dt.astimezone(timezone.utc)
    # Unix epoch 1970-01-01 is JD 2440587.5
    return utc.timestamp() / 86400.0 + 2440587.5


def _refraction_deg(elevation_deg: float) -> float:
    """NOAA approximate atmospheric refraction, in degrees."""
    el = elevation_deg
    if el > 85.0:
        ref = 0.0
    elif el > 5.0:
        t = math.tan(math.radians(el))
        ref = 58.1 / t - 0.07 / t**3 + 0.000086 / t**5
    elif el > -0.575:
        ref = 1735.0 + el * (-518.2 + el * (103.4 + el * (-12.79 + el * 0.711)))
    else:
        # Very low / below horizon: keep a finite value, don't blow up tan().
        t = math.tan(math.radians(max(el, -89.0)))
        ref = -20.774 / t if t != 0 else 0.0
    return ref / 3600.0


def solar_position(dt: datetime, lat: float, lon: float) -> SunPos:
    """NOAA Solar Calculator position for a timezone-aware datetime.

    Longitude is east-positive (New Jersey is negative). Azimuth is degrees
    clockwise from north. The algorithm follows NOAA's published spreadsheet
    (Jean Meeus, *Astronomical Algorithms*), which is the same family as
    NREL SPA at this precision.
    """
    jd = _julian_day_utc(dt)
    jc = (jd - 2451545.0) / 36525.0

    # Geometric mean longitude and anomaly of the Sun, degrees
    l0 = (280.46646 + jc * (36000.76983 + 0.0003032 * jc)) % 360.0
    m = 357.52911 + jc * (35999.05029 - 0.0001537 * jc)
    e = 0.016708634 - jc * (0.000042037 + 0.0000001267 * jc)

    m_rad = math.radians(m)
    sin_m = math.sin(m_rad)
    sin_2m = math.sin(2 * m_rad)
    sin_3m = math.sin(3 * m_rad)
    c = (
        sin_m * (1.914602 - jc * (0.004817 + 0.000014 * jc))
        + sin_2m * (0.019993 - 0.000101 * jc)
        + sin_3m * 0.000289
    )
    true_long = l0 + c
    true_anom = m + c
    # Earth–Sun distance in AU
    r = (1.000001018 * (1 - e * e)) / (1 + e * math.cos(math.radians(true_anom)))

    omega = 125.04 - 1934.136 * jc
    lambda_app = true_long - 0.00569 - 0.00478 * math.sin(math.radians(omega))

    # Mean obliquity of the ecliptic, then true (corrected) obliquity
    seconds = 21.448 - jc * (46.815 + jc * (0.00059 - jc * 0.001813))
    mean_obliq = 23.0 + (26.0 + seconds / 60.0) / 60.0
    obliq = mean_obliq + 0.00256 * math.cos(math.radians(omega))
    obliq_rad = math.radians(obliq)

    decl = math.degrees(math.asin(math.sin(obliq_rad) * math.sin(math.radians(lambda_app))))
    decl_rad = math.radians(decl)

    y = math.tan(obliq_rad / 2.0) ** 2
    l0_rad = math.radians(l0)
    eqtime = 4.0 * math.degrees(
        y * math.sin(2 * l0_rad)
        - 2 * e * sin_m
        + 4 * e * y * sin_m * math.cos(2 * l0_rad)
        - 0.5 * y * y * math.sin(4 * l0_rad)
        - 1.25 * e * e * sin_2m
    )

    utc = dt.astimezone(timezone.utc)
    utc_minutes = utc.hour * 60.0 + utc.minute + utc.second / 60.0 + utc.microsecond / 6e7
    # True solar time in minutes; longitude east-positive, time is UTC so tz=0.
    tst = (utc_minutes + eqtime + 4.0 * lon) % 1440.0
    if tst < 0:
        tst += 1440.0
    hour_angle = tst / 4.0 + 180.0 if tst / 4.0 < 0 else tst / 4.0 - 180.0
    ha_rad = math.radians(hour_angle)

    lat_rad = math.radians(lat)
    cos_zenith = math.sin(lat_rad) * math.sin(decl_rad) + math.cos(lat_rad) * math.cos(
        decl_rad
    ) * math.cos(ha_rad)
    cos_zenith = max(-1.0, min(1.0, cos_zenith))
    zenith = math.degrees(math.acos(cos_zenith))
    elevation = 90.0 - zenith

    # Azimuth (NOAA): 0 = north, clockwise
    zenith_rad = math.radians(zenith)
    sin_zenith = math.sin(zenith_rad)
    if sin_zenith < 1e-12:
        azimuth = 180.0 if lat >= decl else 0.0
    else:
        arg = ((math.sin(lat_rad) * math.cos(zenith_rad)) - math.sin(decl_rad)) / (
            math.cos(lat_rad) * sin_zenith
        )
        arg = max(-1.0, min(1.0, arg))
        az_offset = math.degrees(math.acos(arg))
        if hour_angle > 0:
            azimuth = (az_offset + 180.0) % 360.0
        else:
            azimuth = (540.0 - az_offset) % 360.0

    refraction = _refraction_deg(elevation)
    apparent_elevation = elevation + refraction
    apparent_zenith = 90.0 - apparent_elevation
    dni_extra = SOLAR_CONSTANT / (r * r)

    return SunPos(
        zenith=zenith,
        apparent_zenith=apparent_zenith,
        azimuth=azimuth,
        declination=decl,
        hour_angle=hour_angle,
        elevation=elevation,
        apparent_elevation=apparent_elevation,
        dni_extra=dni_extra,
        equation_of_time=eqtime,
    )


# ---------------------------------------------------------------------------
# Clear-sky irradiance (Ineichen–Perez) and POA (Hay–Davies)
# ---------------------------------------------------------------------------

def linke_turbidity(d: date) -> float:
    """Perfect-conditions Linke turbidity for the MAX POTENTIAL envelope.

    A very clear atmosphere is about 2.0; extra summer water vapor lifts
    that toward 2.4 around the June solstice. Hazy or humid-aerosol days
    are captured in the weather-adjusted score via Open-Meteo, not here.
    """
    doy = d.timetuple().tm_yday
    # Cosine peaking near day 172 (June 21 in a non-leap year).
    phase = 2.0 * math.pi * (doy - 172) / 365.25
    mid = 0.5 * (LINKE_CLEAR_WINTER + LINKE_CLEAR_SUMMER)
    amp = 0.5 * (LINKE_CLEAR_SUMMER - LINKE_CLEAR_WINTER)
    return mid + amp * math.cos(phase)


def relative_airmass(apparent_zenith_deg: float) -> float:
    """Kasten & Young 1989 relative optical air mass."""
    z = min(max(apparent_zenith_deg, 0.0), 90.0)
    z_rad = math.radians(z)
    return 1.0 / (math.cos(z_rad) + 0.50572 * (96.07995 - z) ** -1.6364)


def absolute_airmass(relative_am: float, elevation_m: float) -> float:
    # Standard scale height ~8435 m; sea-level pressure 1013.25 hPa.
    pressure_ratio = math.exp(-elevation_m / 8435.2)
    return relative_am * pressure_ratio


def clearsky_ineichen(
    apparent_zenith: float, dni_extra: float, turbidity: float, elevation_m: float
) -> tuple[float, float, float]:
    """Ineichen–Perez clear-sky GHI, DNI, DHI in W/m².

    Follows Ineichen & Perez (2002) as implemented in pvlib, without the
    optional Perez enhancement term (which can go unstable near the horizon).
    """
    if apparent_zenith >= 90.0 or dni_extra <= 0:
        return 0.0, 0.0, 0.0
    cos_z = max(math.cos(math.radians(apparent_zenith)), 0.0)
    if cos_z <= 0:
        return 0.0, 0.0, 0.0
    am = absolute_airmass(relative_airmass(apparent_zenith), elevation_m)
    fh1 = math.exp(-elevation_m / 8000.0)
    fh2 = math.exp(-elevation_m / 1250.0)
    cg1 = 5.09e-5 * elevation_m + 0.868
    cg2 = 3.92e-5 * elevation_m + 0.0387
    tl = turbidity
    ghi = cg1 * dni_extra * cos_z * math.exp(-cg2 * am * (fh1 + fh2 * (tl - 1.0)))
    ghi = max(ghi, 0.0)

    b = 0.664 + 0.163 / fh1
    bnci = max(b * math.exp(-0.09 * am * (tl - 1.0)), 0.0) * dni_extra
    # Empirical correction so DNI cannot exceed what GHI allows.
    corr = (1 - (0.1 - 0.2 * math.exp(-tl)) / (0.1 + 0.882 / fh1)) / cos_z
    bnci_2 = ghi * max(corr, 0.0)
    dni = min(bnci, bnci_2)
    dhi = max(ghi - dni * cos_z, 0.0)
    return ghi, dni, dhi


def cos_angle_of_incidence(
    zenith: float, sun_azimuth: float, tilt: float, plane_azimuth: float
) -> float:
    """cos(AOI) for a fixed tilted plane. Negative means the sun is behind it."""
    z = math.radians(zenith)
    beta = math.radians(tilt)
    return math.cos(z) * math.cos(beta) + math.sin(z) * math.sin(beta) * math.cos(
        math.radians(sun_azimuth - plane_azimuth)
    )


def poa_hay_davies(
    ghi: float,
    dni: float,
    dhi: float,
    zenith: float,
    sun_azimuth: float,
    tilt: float,
    plane_azimuth: float,
    albedo: float,
    dni_extra: float,
) -> dict[str, float]:
    """Plane-of-array irradiance with Hay–Davies sky diffuse + ground bounce.

    Returns beam, sky, ground, and total POA in W/m². Beam is zero when the
    sun is behind the plane or below the horizon.
    """
    if zenith >= 90.0 or ghi <= 0 and dni <= 0 and dhi <= 0:
        return {"beam": 0.0, "sky": 0.0, "ground": 0.0, "poa": 0.0}

    cos_aoi = cos_angle_of_incidence(zenith, sun_azimuth, tilt, plane_azimuth)
    cos_inc = max(cos_aoi, 0.0)
    beam = dni * cos_inc

    # Anisotropy index Ai = DNI / extraterrestrial DNI (Hay & Davies 1980).
    ai = 0.0 if dni_extra <= 0 else min(max(dni / dni_extra, 0.0), 1.0)
    cos_z = max(math.cos(math.radians(min(zenith, 89.99))), 1e-3)
    rb = cos_inc / cos_z  # circumsolar view / projection factor
    iso = (1.0 + math.cos(math.radians(tilt))) / 2.0
    sky = dhi * (ai * rb + (1.0 - ai) * iso)

    ground = ghi * albedo * (1.0 - math.cos(math.radians(tilt))) / 2.0
    poa = max(beam + sky + ground, 0.0)
    return {"beam": beam, "sky": sky, "ground": ground, "poa": poa}


# ---------------------------------------------------------------------------
# Day integration and scoring
# ---------------------------------------------------------------------------

@dataclass
class PlaneDay:
    name: str
    kwh_m2: float
    kwh: float | None
    peak_poa: float
    peak_local: datetime | None
    panels: int


@dataclass
class DayClearsky:
    day: date
    planes: dict[str, PlaneDay]
    combined_kwh_m2: float  # panel-weighted mean POA kWh/m²
    combined_kwh: float | None  # DC kWh at STC if wattage is known
    total_panels: int


def iter_timesteps(day: date, tz: ZoneInfo, step_minutes: int):
    """Yield (local_dt, dt_hours) covering the civil day, DST-safe."""
    start_local = datetime(day.year, day.month, day.day, 0, 0, tzinfo=tz)
    end_local = start_local + timedelta(days=1)
    t = start_local.astimezone(timezone.utc)
    end = end_local.astimezone(timezone.utc)
    step = timedelta(minutes=step_minutes)
    dt_hours = step_minutes / 60.0
    while t < end:
        yield t.astimezone(tz), dt_hours
        t += step


def clearsky_day(day: date, cfg: Config) -> DayClearsky:
    tl = linke_turbidity(day)
    energy_m2 = {p.key: 0.0 for p in cfg.planes}
    energy_kwh = {p.key: 0.0 for p in cfg.planes}
    peak_poa = {p.key: 0.0 for p in cfg.planes}
    peak_at: dict[str, datetime | None] = {p.key: None for p in cfg.planes}
    have_kw = all(cfg.plane_kw(p) is not None for p in cfg.planes)

    for local, dt_hours in iter_timesteps(day, cfg.tz, cfg.step_minutes):
        sun = solar_position(local, cfg.lat, cfg.lon)
        ghi, dni, dhi = clearsky_ineichen(
            sun.apparent_zenith, sun.dni_extra, tl, cfg.elevation_m
        )
        # Use geometric zenith for AOI; irradiance is already zero if the
        # apparent sun is down.
        z_for_aoi = sun.zenith
        for p in cfg.planes:
            comp = poa_hay_davies(
                ghi,
                dni,
                dhi,
                z_for_aoi,
                sun.azimuth,
                p.tilt,
                p.azimuth,
                cfg.albedo,
                sun.dni_extra,
            )
            poa = comp["poa"]
            energy_m2[p.key] += poa * dt_hours / 1000.0  # kWh/m²
            if have_kw:
                energy_kwh[p.key] += (poa / STF_IRRADIANCE) * cfg.plane_kw(p) * dt_hours
            if poa > peak_poa[p.key]:
                peak_poa[p.key] = poa
                peak_at[p.key] = local

    total_panels = cfg.total_panels
    combined_m2 = (
        sum(energy_m2[p.key] * p.panels for p in cfg.planes) / total_panels
        if total_panels
        else 0.0
    )
    combined_kwh = sum(energy_kwh[p.key] for p in cfg.planes) if have_kw else None
    planes = {
        p.key: PlaneDay(
            name=p.name,
            kwh_m2=energy_m2[p.key],
            kwh=energy_kwh[p.key] if have_kw else None,
            peak_poa=peak_poa[p.key],
            peak_local=peak_at[p.key],
            panels=p.panels,
        )
        for p in cfg.planes
    }
    return DayClearsky(
        day=day,
        planes=planes,
        combined_kwh_m2=combined_m2,
        combined_kwh=combined_kwh,
        total_panels=total_panels,
    )


def year_days(year: int):
    d = date(year, 1, 1)
    end = date(year + 1, 1, 1)
    while d < end:
        yield d
        d += timedelta(days=1)


@dataclass
class AnnualPeak:
    year: int
    peak_day: date
    peak_kwh_m2: float
    peak_kwh: float | None
    days: dict[date, DayClearsky]


def annual_clearsky(year: int, cfg: Config, progress: bool = False) -> AnnualPeak:
    days: dict[date, DayClearsky] = {}
    peak_day = date(year, 1, 1)
    peak_m2 = -1.0
    for i, d in enumerate(year_days(year), start=1):
        result = clearsky_day(d, cfg)
        days[d] = result
        if result.combined_kwh_m2 > peak_m2:
            peak_m2 = result.combined_kwh_m2
            peak_day = d
        if progress and i % 60 == 0:
            print(f"  ... computed through {d.isoformat()}", file=sys.stderr)
    peak = days[peak_day]
    return AnnualPeak(
        year=year,
        peak_day=peak_day,
        peak_kwh_m2=peak.combined_kwh_m2,
        peak_kwh=peak.combined_kwh,
        days=days,
    )


def score_against_peak(value: float, peak: float) -> float:
    if peak <= 0:
        return 0.0
    return 100.0 * value / peak


# ---------------------------------------------------------------------------
# Cell temperature and weather
# ---------------------------------------------------------------------------

def cell_temperature_c(poa: float, temp_air: float, wind_ms: float) -> float:
    """Simple Sandia open-rack cell temperature, °C."""
    ws = max(wind_ms, 0.0)
    t_module = poa * math.exp(SANDIA_A + SANDIA_B * ws) + temp_air
    return t_module + (poa / STF_IRRADIANCE) * SANDIA_DELTA_T


def temp_factor(t_cell: float, gamma: float) -> float:
    return 1.0 + gamma * (t_cell - STC_TEMP_C)


# ---------------------------------------------------------------------------
# Weather sources: Open-Meteo + NWS + MET Norway, cached, blended
# ---------------------------------------------------------------------------
#
# Each source turns into the same thing: per local-hour slot, a plane-of-array
# irradiance for every roof plane plus air temperature, wind, cloud, rain.
# Slots are blended (weighted mean) and the day is integrated once.
#   * Open-Meteo gives real GHI / DNI / DHI -> transposed with Hay-Davies.
#   * NWS and MET Norway give cloud cover only -> Kasten-Czeplak turns cloud
#     cover into a clear-sky fraction, Erbs splits it into beam/diffuse, then
#     the same Hay-Davies transposition is used.
# One HTTP request per source per run, cached on disk.

SRC_OPEN_METEO = "open-meteo"
SRC_NWS = "nws"
SRC_MET = "met-norway"
SOURCE_LABELS = {SRC_OPEN_METEO: "Open-Meteo", SRC_NWS: "NWS", SRC_MET: "MET Norway"}
SOURCE_ORDER = [SRC_OPEN_METEO, SRC_NWS, SRC_MET]
DEFAULT_WEIGHTS = {SRC_OPEN_METEO: 2.0, SRC_NWS: 1.0, SRC_MET: 1.0}
DEFAULT_WX_USER_AGENT = "TeslaSolarBot/1.0 (personal use)"
CACHE_TTL_MIN = 60
STALE_MAX_HOURS = 36
MAX_RETRIES = 3

NWS_POINTS_API = "https://api.weather.gov/points/{lat:.4f},{lon:.4f}"
MET_API = "https://api.met.no/weatherapi/locationforecast/2.0/compact?lat={lat:.4f}&lon={lon:.4f}"


class WeatherFetchError(RuntimeError):
    """A single weather source could not be fetched or used."""


def pv_to_openmeteo_azimuth(azimuth_pv: float) -> float:
    """PV (0=N) → Open-Meteo (0=south, -90=east, +90=west) in (-180, 180]."""
    om = (azimuth_pv - 180.0 + 180.0) % 360.0 - 180.0
    return om if om != -180.0 else 180.0


def kasten_czeplak(cloud_pct: float) -> float:
    """Clear-sky fraction of GHI from total cloud cover (Kasten & Czeplak 1980)."""
    n = min(max(cloud_pct, 0.0), 100.0) / 100.0
    return 1.0 - 0.75 * n ** 3.4


def erbs_diffuse_fraction(kt: float) -> float:
    """Erbs et al. (1982) diffuse fraction of GHI from clearness index kt."""
    kt = min(max(kt, 0.0), 1.0)
    if kt <= 0.22:
        return 1.0 - 0.09 * kt
    if kt <= 0.8:
        return 0.9511 - 0.1604 * kt + 4.388 * kt**2 - 16.638 * kt**3 + 12.336 * kt**4
    return 0.165


# -- HTTP with retry/backoff -------------------------------------------------

def _wx_user_agent(cfg: "Config") -> str:
    return str((cfg.weather or {}).get("user_agent") or DEFAULT_WX_USER_AGENT)


def _error_reason(exc: urllib.error.HTTPError) -> str:
    try:
        body = exc.read().decode("utf-8", "replace")
        try:
            body = json.loads(body).get("reason") or body
        except (json.JSONDecodeError, AttributeError):
            pass
        return str(body).strip()[:200]
    except Exception:  # noqa: BLE001
        return ""


def _http_json(url: str, user_agent: str, timeout: int = 30, retries: int = MAX_RETRIES) -> dict:
    """GET JSON with retry + exponential backoff on 429 / 5xx / network errors.

    A 429 that says the *daily* quota is gone (or has a long Retry-After) is not
    retried, because waiting a few seconds cannot fix it.
    """
    headers = {"User-Agent": user_agent, "Accept": "application/json"}
    last = "unknown error"
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, headers=headers)
        retry_after = None
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            reason = _error_reason(exc)
            last = f"HTTP {exc.code} {exc.reason}" + (f": {reason}" if reason else "")
            if exc.code not in (429, 500, 502, 503, 504):
                raise WeatherFetchError(last) from exc
            try:
                retry_after = float(exc.headers.get("Retry-After", ""))
            except (TypeError, ValueError):
                retry_after = None
            if exc.code == 429 and (
                "daily" in reason.lower() or (retry_after is not None and retry_after > 90)
            ):
                hrs = f", resets in ~{retry_after/3600:.1f} h" if retry_after else ""
                raise WeatherFetchError(last + hrs) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last = f"network error: {getattr(exc, 'reason', exc)}"
        except json.JSONDecodeError as exc:
            raise WeatherFetchError(f"bad JSON from server: {exc}") from exc
        if attempt < retries:
            delay = min(2.0 * (2 ** attempt), 20.0)
            if retry_after is not None:
                delay = min(max(delay, retry_after), 30.0)
            time.sleep(delay)
    raise WeatherFetchError(f"{last} (gave up after {retries + 1} tries)")


# -- On-disk cache -----------------------------------------------------------

def cache_dir(cfg: "Config") -> Path:
    script_dir = Path(__file__).resolve().parent
    configured = (cfg.weather or {}).get("cache_dir")
    base = Path(configured).expanduser() if configured else script_dir / "weather_cache"
    if not base.is_absolute():
        base = script_dir / base
    base.mkdir(parents=True, exist_ok=True)
    return base


def _cache_read(path: Path) -> tuple[dict | None, float | None]:
    try:
        obj = json.loads(path.read_text())
        return obj["payload"], time.time() - float(obj["fetched_at"])
    except (OSError, ValueError, KeyError, TypeError):
        return None, None


def _cache_write(path: Path, payload: dict) -> None:
    try:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"fetched_at": time.time(), "payload": payload}))
        tmp.replace(path)
    except OSError:
        pass


def cached_fetch(
    cfg: "Config", name: str, url: str, ttl_min: float | None, refresh: bool
) -> tuple[dict, str, float]:
    """Return (payload, origin, age_minutes). origin: live | cache | stale-cache.

    ttl_min=None means the cache never expires (historic data).
    """
    path = cache_dir(cfg) / name
    payload, age_s = _cache_read(path)
    if payload is not None and not refresh:
        if ttl_min is None or age_s <= ttl_min * 60:
            return payload, "cache", age_s / 60.0
    host = urllib.parse.urlparse(url).netloc
    cool = cache_dir(cfg) / f"cooldown_{host}.json"
    try:
        # A known daily-quota 429 means more requests cannot help until it resets.
        until = float(json.loads(cool.read_text())["until"]) if cool.exists() else 0.0
        if time.time() < until and not refresh:
            raise WeatherFetchError(
                f"{host} daily quota is used up (resets in ~{(until - time.time())/3600:.1f} h); not asking again until then"
            )
        try:
            fresh = _http_json(url, _wx_user_agent(cfg))
        except WeatherFetchError as exc:
            m = re.search(r"resets in ~([\d.]+) h", str(exc))
            if m:
                try:
                    cool.write_text(json.dumps({"until": time.time() + float(m.group(1)) * 3600}))
                except OSError:
                    pass
            raise
        if cool.exists():
            cool.unlink()
    except WeatherFetchError:
        if payload is not None and age_s <= STALE_MAX_HOURS * 3600:
            return payload, "stale-cache", age_s / 60.0
        raise
    _cache_write(path, fresh)
    return fresh, "live", 0.0


# -- Hour slots --------------------------------------------------------------

@dataclass
class Slot:
    start: datetime  # UTC, on the hour
    mid_local: datetime
    sun: "SunPos"
    clear: tuple[float, float, float]  # GHI, DNI, DHI (Ineichen–Perez)

    @property
    def daylight(self) -> bool:
        return self.clear[0] > 20.0


def day_slots(day: date, cfg: "Config") -> list[Slot]:
    tl = linke_turbidity(day)
    start = datetime(day.year, day.month, day.day, tzinfo=cfg.tz).astimezone(timezone.utc)
    end = datetime(day.year, day.month, day.day, tzinfo=cfg.tz) + timedelta(days=1)
    end = end.astimezone(timezone.utc)
    slots = []
    t = start
    while t < end:
        mid = (t + timedelta(minutes=30)).astimezone(cfg.tz)
        sun = solar_position(mid, cfg.lat, cfg.lon)
        clear = clearsky_ineichen(sun.apparent_zenith, sun.dni_extra, tl, cfg.elevation_m)
        slots.append(Slot(start=t, mid_local=mid, sun=sun, clear=clear))
        t += timedelta(hours=1)
    return slots


def _slot_poa(slot: Slot, cfg: "Config", ghi: float, dni: float, dhi: float) -> dict[str, float]:
    out = {}
    for p in cfg.planes:
        comp = poa_hay_davies(
            ghi, dni, dhi, slot.sun.zenith, slot.sun.azimuth, p.tilt, p.azimuth,
            cfg.albedo, slot.sun.dni_extra,
        )
        out[p.key] = comp["poa"]
    return out


def irradiance_from_cloud(slot: Slot, cloud_pct: float) -> tuple[float, float, float]:
    """GHI/DNI/DHI for a slot from total cloud cover (Kasten–Czeplak + Erbs)."""
    cg, cn, cd = slot.clear
    if cg <= 0:
        return 0.0, 0.0, 0.0
    ghi = cg * kasten_czeplak(cloud_pct)
    cos_z = max(math.cos(math.radians(slot.sun.apparent_zenith)), 0.05)
    et = max(slot.sun.dni_extra * cos_z, 1.0)
    df_clear = min(max(cd / cg, 0.0), 1.0)
    # Erbs, anchored so a clear sky reproduces the Ineichen–Perez split exactly.
    df = df_clear + erbs_diffuse_fraction(ghi / et) - erbs_diffuse_fraction(cg / et)
    df = min(max(df, df_clear if cloud_pct <= 0 else 0.0), 1.0)
    dhi = ghi * df
    dni = min(max((ghi - dhi) / cos_z, 0.0), cn)
    return ghi, dni, dhi


# -- Source: Open-Meteo ------------------------------------------------------

def _api_base_for(day: date, today: date) -> str:
    # Forecast (and recent past) vs long-term archive.
    if today - timedelta(days=60) <= day <= today + timedelta(days=16):
        return FORECAST_API
    return ARCHIVE_API


def open_meteo_url(day: date, cfg: "Config", today: date) -> str:
    params = {
        "latitude": f"{cfg.lat:.4f}",
        "longitude": f"{cfg.lon:.4f}",
        "timezone": cfg.timezone,
        "wind_speed_unit": "ms",
        "start_date": day.isoformat(),
        "end_date": day.isoformat(),
        "hourly": ",".join(
            ["temperature_2m", "wind_speed_10m", "cloud_cover", "precipitation",
             "shortwave_radiation", "direct_normal_irradiance", "diffuse_radiation"]
        ),
    }
    return _api_base_for(day, today) + "?" + urllib.parse.urlencode(params)


def load_open_meteo(day, cfg, today, slots, refresh):
    url = open_meteo_url(day, cfg, today)
    historic = day < today - timedelta(days=2)
    name = f"open-meteo_{day.isoformat()}_{cfg.lat:.4f}_{cfg.lon:.4f}.json"
    payload, origin, age = cached_fetch(cfg, name, url, None if historic else CACHE_TTL_MIN, refresh)
    hourly = payload.get("hourly") or {}
    times = hourly.get("time") or []
    if not times:
        raise WeatherFetchError("Open-Meteo returned no hourly data")

    def col(key, i):
        arr = hourly.get(key)
        return arr[i] if arr is not None and i < len(arr) else None

    by_start: dict[datetime, dict] = {}
    for i, stamp in enumerate(times):
        try:
            label = datetime.fromisoformat(stamp)
        except ValueError:
            continue
        if label.tzinfo is None:
            label = label.replace(tzinfo=cfg.tz)
        # Radiation is a preceding-hour mean, so label 12:00 covers 11:00–12:00.
        by_start[label.astimezone(timezone.utc) - timedelta(hours=1)] = {
            "ghi": col("shortwave_radiation", i), "dni": col("direct_normal_irradiance", i),
            "dhi": col("diffuse_radiation", i), "cloud": col("cloud_cover", i),
            "temp": col("temperature_2m", i), "wind": col("wind_speed_10m", i),
            "precip": col("precipitation", i),
        }
    if all(r["ghi"] is None for r in by_start.values()):
        raise WeatherFetchError("Open-Meteo returned no irradiance values")
    out = {}
    for s in slots:
        r = by_start.get(s.start)
        if r is None or r["ghi"] is None:
            continue
        ghi = max(float(r["ghi"]), 0.0)
        dni = max(float(r["dni"] or 0.0), 0.0)
        dhi = max(float(r["dhi"] or 0.0), 0.0)
        out[s.start] = {
            "poa": _slot_poa(s, cfg, ghi, dni, dhi),
            "cloud": None if r["cloud"] is None else float(r["cloud"]),
            "temp": r["temp"], "wind": r["wind"], "precip": r["precip"] or 0.0,
        }
    return out, origin, age, 1.0, "GHI/DNI/DHI transposed with Hay–Davies"


# -- Source: NWS (api.weather.gov) -------------------------------------------

_ISO_DUR = re.compile(r"^P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?)?$")


def _nws_series(layer: dict, per_hour: bool = False) -> dict[datetime, float]:
    """Expand NWS validTime 'start/PT3H' periods into hourly (UTC start) values."""
    out: dict[datetime, float] = {}
    for item in (layer or {}).get("values", []):
        val = item.get("value")
        if val is None:
            continue
        try:
            start_s, dur_s = item["validTime"].split("/")
            start = datetime.fromisoformat(start_s).astimezone(timezone.utc)
            m = _ISO_DUR.match(dur_s)
            hours = int(m.group(1) or 0) * 24 + int(m.group(2) or 0) if m else 1
        except (KeyError, ValueError):
            continue
        hours = max(hours, 1)
        v = float(val) / hours if per_hour else float(val)
        for h in range(hours):
            out.setdefault(start + timedelta(hours=h), v)
    return out


def load_nws(day, cfg, today, slots, refresh):
    if not (today <= day <= today + timedelta(days=6)):
        raise WeatherFetchError("NWS only forecasts today through ~6 days ahead")
    pts_name = f"nws_points_{cfg.lat:.4f}_{cfg.lon:.4f}.json"
    pts, _, _ = cached_fetch(cfg, pts_name, NWS_POINTS_API.format(lat=cfg.lat, lon=cfg.lon), 30 * 24 * 60, refresh)
    grid_url = (pts.get("properties") or {}).get("forecastGridData")
    if not grid_url:
        raise WeatherFetchError("NWS points lookup returned no forecast grid")
    grid_name = "nws_grid_" + re.sub(r"[^A-Za-z0-9]+", "_", grid_url.split("/gridpoints/")[-1]) + ".json"
    grid, origin, age = cached_fetch(cfg, grid_name, grid_url, CACHE_TTL_MIN, refresh)
    props = grid.get("properties") or {}
    sky = _nws_series(props.get("skyCover"))
    if not sky:
        raise WeatherFetchError("NWS grid had no skyCover values")
    temp = _nws_series(props.get("temperature"))
    wind = {k: v / 3.6 for k, v in _nws_series(props.get("windSpeed")).items()}  # km/h → m/s
    precip = _nws_series(props.get("quantitativePrecipitation"), per_hour=True)
    return _cloud_source_slots(cfg, slots, sky, temp, wind, precip, step_series=True, origin=origin, age=age)


# -- Source: MET Norway ------------------------------------------------------

def load_met(day, cfg, today, slots, refresh):
    if not (today <= day <= today + timedelta(days=8)):
        raise WeatherFetchError("MET Norway only forecasts today through ~8 days ahead")
    url = MET_API.format(lat=cfg.lat, lon=cfg.lon)
    name = f"met-norway_{cfg.lat:.4f}_{cfg.lon:.4f}.json"
    payload, origin, age = cached_fetch(cfg, name, url, CACHE_TTL_MIN, refresh)
    series = (payload.get("properties") or {}).get("timeseries") or []
    sky, temp, wind, precip = {}, {}, {}, {}
    for e in series:
        try:
            t = datetime.fromisoformat(e["time"].replace("Z", "+00:00")).astimezone(timezone.utc)
        except (KeyError, ValueError):
            continue
        d = (e.get("data") or {}).get("instant", {}).get("details", {})
        if d.get("cloud_area_fraction") is not None:
            sky[t] = float(d["cloud_area_fraction"])
        if d.get("air_temperature") is not None:
            temp[t] = float(d["air_temperature"])
        if d.get("wind_speed") is not None:
            wind[t] = float(d["wind_speed"])
        nxt = e["data"]
        n1 = (nxt.get("next_1_hours") or {}).get("details", {}).get("precipitation_amount")
        n6 = (nxt.get("next_6_hours") or {}).get("details", {}).get("precipitation_amount")
        if n1 is not None:
            precip[t] = float(n1)
        elif n6 is not None:
            for h in range(6):
                precip.setdefault(t + timedelta(hours=h), float(n6) / 6.0)
    if not sky:
        raise WeatherFetchError("MET Norway returned no cloud_area_fraction")
    return _cloud_source_slots(cfg, slots, sky, temp, wind, precip, step_series=False, origin=origin, age=age)


def _interp(series: dict[datetime, float], t: datetime) -> tuple[float | None, bool]:
    """Linear interpolation of an instant series; (value, truly_covered)."""
    if not series:
        return None, False
    keys = sorted(series)
    if t <= keys[0]:
        return series[keys[0]], t >= keys[0] - timedelta(minutes=30)
    if t >= keys[-1]:
        return series[keys[-1]], t <= keys[-1] + timedelta(minutes=30)
    lo = max(k for k in keys if k <= t)
    hi = min(k for k in keys if k >= t)
    if hi == lo:
        return series[lo], True
    f = (t - lo) / (hi - lo)
    return series[lo] + f * (series[hi] - series[lo]), True


def _cloud_source_slots(cfg, slots, sky, temp, wind, precip, step_series, origin, age):
    out = {}
    covered_w = 0.0
    total_w = 0.0
    for s in slots:
        mid_utc = s.start + timedelta(minutes=30)
        if step_series:  # hour-start keyed values
            cloud = sky.get(s.start)
            real = cloud is not None
            if cloud is None and sky:
                nearest = min(sky, key=lambda k: abs(k - s.start))
                cloud = sky[nearest]
            t_air = temp.get(s.start, None)
            if t_air is None and temp:
                t_air = temp[min(temp, key=lambda k: abs(k - s.start))]
            w_ms = wind.get(s.start, None)
            if w_ms is None and wind:
                w_ms = wind[min(wind, key=lambda k: abs(k - s.start))]
            pr = precip.get(s.start, 0.0)
        else:
            cloud, real = _interp(sky, mid_utc)
            t_air, _ = _interp(temp, mid_utc)
            w_ms, _ = _interp(wind, mid_utc)
            pr = precip.get(s.start, 0.0)
        if s.daylight:
            total_w += s.clear[0]
            if real:
                covered_w += s.clear[0]
        if cloud is None:
            continue
        ghi, dni, dhi = irradiance_from_cloud(s, cloud)
        out[s.start] = {"poa": _slot_poa(s, cfg, ghi, dni, dhi), "cloud": cloud,
                        "temp": t_air, "wind": w_ms, "precip": pr}
    coverage = (covered_w / total_w) if total_w else 1.0
    if coverage < 0.25:
        raise WeatherFetchError(f"covers only {coverage*100:.0f}% of the day's daylight")
    return out, origin, age, coverage, "cloud cover → Kasten–Czeplak clear-sky fraction → Erbs split → Hay–Davies"


LOADERS = {SRC_OPEN_METEO: load_open_meteo, SRC_NWS: load_nws, SRC_MET: load_met}


# -- Energy integration ------------------------------------------------------

@dataclass
class WeatherDay:
    planes: dict[str, PlaneDay]
    combined_kwh_m2: float  # panel-weighted, after cell-temp (and used for the score)
    combined_kwh: float | None
    combined_kwh_m2_pre_temp: float
    source: str  # "blend", or a single source's method
    daylight_cloud_pct: float | None
    daylight_precip_mm: float | None
    mean_cell_temp_c: float | None
    mean_temp_factor: float | None
    warnings: list[str] = field(default_factory=list)


@dataclass
class SourceResult:
    name: str
    label: str
    status: str  # ok | failed
    weight: float = 0.0
    origin: str | None = None  # live | cache | stale-cache
    age_min: float | None = None
    coverage: float | None = None
    method: str | None = None
    error: str | None = None
    day: WeatherDay | None = None
    slots: dict | None = field(default=None, repr=False)


def integrate_day(slots: list[Slot], per_slot: dict, cfg: "Config", source: str) -> WeatherDay:
    """Integrate hourly slot data (poa per plane, temp, wind, cloud, precip) into a WeatherDay."""
    energy_m2 = {p.key: 0.0 for p in cfg.planes}
    energy_raw = {p.key: 0.0 for p in cfg.planes}
    energy_kwh = {p.key: 0.0 for p in cfg.planes}
    peak_poa = {p.key: 0.0 for p in cfg.planes}
    peak_at: dict[str, datetime | None] = {p.key: None for p in cfg.planes}
    have_kw = all(cfg.plane_kw(p) is not None for p in cfg.planes)
    cloud_w = cloud_n = precip = cell_w = tf_w = poa_w = 0.0
    for s in slots:
        r = per_slot.get(s.start)
        if r is None:
            continue
        temp = STC_TEMP_C if r.get("temp") is None else float(r["temp"])
        wind = 1.0 if r.get("wind") is None else float(r["wind"])
        slot_poa_total = 0.0
        slot_tcell = []
        for p in cfg.planes:
            poa = max(float(r["poa"][p.key]), 0.0)
            energy_raw[p.key] += poa / 1000.0
            t_cell = cell_temperature_c(poa, temp, wind)
            tf = temp_factor(t_cell, cfg.temp_coeff)
            energy_m2[p.key] += poa * tf / 1000.0
            if have_kw:
                energy_kwh[p.key] += (poa * tf / STF_IRRADIANCE) * cfg.plane_kw(p)
            if poa > peak_poa[p.key]:
                peak_poa[p.key] = poa
                peak_at[p.key] = s.mid_local
            if poa > 20.0:
                cell_w += t_cell * poa
                tf_w += tf * poa
                poa_w += poa
        if s.daylight:
            if r.get("cloud") is not None:
                cloud_w += float(r["cloud"]) * s.clear[0]
                cloud_n += s.clear[0]
            precip += float(r.get("precip") or 0.0)
    tp = cfg.total_panels
    combined = (sum(energy_m2[p.key] * p.panels for p in cfg.planes) / tp) if tp else 0.0
    combined_raw = (sum(energy_raw[p.key] * p.panels for p in cfg.planes) / tp) if tp else 0.0
    return WeatherDay(
        planes={
            p.key: PlaneDay(
                name=p.name, kwh_m2=energy_m2[p.key],
                kwh=energy_kwh[p.key] if have_kw else None,
                peak_poa=peak_poa[p.key], peak_local=peak_at[p.key], panels=p.panels,
            )
            for p in cfg.planes
        },
        combined_kwh_m2=combined,
        combined_kwh=sum(energy_kwh.values()) if have_kw else None,
        combined_kwh_m2_pre_temp=combined_raw,
        source=source,
        daylight_cloud_pct=(cloud_w / cloud_n) if cloud_n else None,
        daylight_precip_mm=precip,
        mean_cell_temp_c=(cell_w / poa_w) if poa_w else None,
        mean_temp_factor=(tf_w / poa_w) if poa_w else None,
    )


def blend_slots(cfg: "Config", slots: list[Slot], used: list[SourceResult]) -> dict:
    """Weighted mean, per slot, of every field across the sources that have that slot."""
    out = {}
    for s in slots:
        parts = [(u.weight, u.slots[s.start]) for u in used if s.start in u.slots]
        if not parts:
            continue
        wsum = sum(w for w, _ in parts)

        def mean(key):
            vals = [(w, r[key]) for w, r in parts if r.get(key) is not None]
            ws = sum(w for w, _ in vals)
            return sum(w * float(v) for w, v in vals) / ws if ws else None

        out[s.start] = {
            "poa": {p.key: sum(w * r["poa"][p.key] for w, r in parts) / wsum for p in cfg.planes},
            "cloud": mean("cloud"), "temp": mean("temp"), "wind": mean("wind"),
            "precip": mean("precip"),
        }
    return out


def _wx_weights(cfg: "Config") -> dict[str, float]:
    w = dict(DEFAULT_WEIGHTS)
    for k, v in ((cfg.weather or {}).get("weights") or {}).items():
        try:
            w[str(k)] = float(v)
        except (TypeError, ValueError):
            pass
    return w


def weather_report(
    day: date,
    cfg: "Config",
    today: date | None = None,
    refresh: bool = False,
    only: list[str] | None = None,
    simulate_fail: list[str] | None = None,
) -> tuple[WeatherDay | None, list[SourceResult]]:
    """Fetch every weather source (one request each), blend, and integrate.

    Returns (blended WeatherDay or None, per-source results). The blend is None
    only when every source failed.
    """
    today = today or datetime.now(cfg.tz).date()
    slots = day_slots(day, cfg)
    weights = _wx_weights(cfg)
    wanted = only or [n for n in SOURCE_ORDER if weights.get(n, 1.0) > 0]
    results: list[SourceResult] = []
    for name in SOURCE_ORDER:
        if name not in wanted:
            continue
        res = SourceResult(name=name, label=SOURCE_LABELS[name], status="failed",
                           weight=weights.get(name, 1.0))
        try:
            if simulate_fail and name in simulate_fail:
                raise WeatherFetchError("simulated failure (--simulate-fail)")
            per_slot, origin, age, coverage, method = LOADERS[name](day, cfg, today, slots, refresh)
            if not per_slot:
                raise WeatherFetchError("no usable hourly data for this date")
            res.status, res.origin, res.age_min = "ok", origin, age
            res.coverage, res.method, res.slots = coverage, method, per_slot
            res.day = integrate_day(slots, per_slot, cfg, "transposed" if name == SRC_OPEN_METEO else "cloud-model")
        except (WeatherFetchError, urllib.error.URLError, TimeoutError, OSError, KeyError,
                ValueError, TypeError, json.JSONDecodeError) as exc:
            res.status = "failed"
            res.error = f"{type(exc).__name__}: {exc}" if not isinstance(exc, WeatherFetchError) else str(exc)
            if "<html" in res.error.lower():
                res.error = res.error[: res.error.lower().index("<html")].strip().rstrip(":")
        results.append(res)

    used = [r for r in results if r.status == "ok" and r.weight > 0]
    if not used:
        return None, results
    if len(used) == 1:
        blended = used[0].day
        blended = WeatherDay(**{**blended.__dict__, "warnings": []})
    else:
        blended = integrate_day(slots, blend_slots(cfg, slots, used), cfg, "blend")
    for r in used:
        if r.origin == "stale-cache":
            blended.warnings.append(
                f"{r.label} is using cached data {r.age_min/60:.1f} h old (live request failed)"
            )
        if r.coverage is not None and r.coverage < 0.999:
            blended.warnings.append(
                f"{r.label} only has data for {r.coverage*100:.0f}% of daylight; the rest is held at its nearest value"
            )
    return blended, results


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------

def _pct(score: float) -> str:
    return f"{score:.1f}"


def _fmt_kwh(value: float | None, suffix: str = " kWh-DC") -> str:
    if value is None:
        return "n/a (set panel_watts or system_kw)"
    return f"{value:.2f}{suffix}"


def _fmt_time(dt: datetime | None, tzname: str) -> str:
    if dt is None:
        return "n/a"
    return dt.strftime("%I:%M %p").lstrip("0") + f" {tzname}"


def _zone_label(tzname: str) -> str:
    # Short label for the common US zones; otherwise the IANA name.
    return {
        "America/New_York": "ET", "America/Chicago": "CT", "America/Denver": "MT",
        "America/Phoenix": "MST", "America/Los_Angeles": "PT", "America/Anchorage": "AKT",
        "Pacific/Honolulu": "HST", "UTC": "UTC",
    }.get(tzname, tzname)


def _plane_share(clear: DayClearsky) -> dict[str, float]:
    total = sum(pd.kwh_m2 * pd.panels for pd in clear.planes.values())
    if total <= 0:
        return {k: 0.0 for k in clear.planes}
    return {k: 100.0 * (pd.kwh_m2 * pd.panels) / total for k, pd in clear.planes.items()}


def _src_stats(res: "SourceResult", clear: DayClearsky, annual: AnnualPeak) -> dict:
    wd = res.day
    factor = 100.0 * wd.combined_kwh_m2 / clear.combined_kwh_m2 if clear.combined_kwh_m2 > 0 else 0.0
    return {
        "score": score_against_peak(wd.combined_kwh_m2, annual.peak_kwh_m2),
        "kwh": wd.combined_kwh,
        "weather_factor_pct": factor,
        "daylight_cloud_pct": wd.daylight_cloud_pct,
        "daylight_precip_mm": wd.daylight_precip_mm,
    }


def source_spread(sources, clear: DayClearsky, annual: AnnualPeak) -> dict:
    """How far apart the working sources are, as a plain confidence note."""
    used = [r for r in sources if r.status == "ok" and r.weight > 0]
    if not used:
        return {"n_used": 0, "confidence": None, "note": "no weather source available"}
    stats = [_src_stats(r, clear, annual) for r in used]
    clouds = [x["daylight_cloud_pct"] for x in stats if x["daylight_cloud_pct"] is not None]
    cloud_pts = (max(clouds) - min(clouds)) if len(clouds) > 1 else None
    scores = [x["score"] for x in stats]
    score_pts = max(scores) - min(scores)
    fac = [x["weather_factor_pct"] for x in stats]
    factor_pts = max(fac) - min(fac)
    if len(used) == 1:
        conf = "single-source"
        note = "only one source answered, so there is no cross-check"
    elif factor_pts <= 10:
        conf = "high"
        note = "sources agree closely"
    elif factor_pts <= 25:
        conf = "medium"
        note = "sources differ moderately; treat the score as approximate"
    else:
        conf = "low"
        note = "sources disagree a lot; treat the score as a rough range"
    return {
        "n_used": len(used),
        "cloud_spread_pts": cloud_pts,
        "score_spread_pts": score_pts if len(used) > 1 else None,
        "weather_factor_spread_pts": factor_pts if len(used) > 1 else None,
        "score_min": min(scores), "score_max": max(scores),
        "confidence": conf,
        "note": note,
    }


def _origin_txt(r: "SourceResult") -> str:
    if r.origin == "live":
        return "live"
    if r.origin == "cache":
        return f"cached {r.age_min:.0f} min ago"
    return f"STALE cache {r.age_min/60:.1f} h old"


def source_lines(sources, clear: DayClearsky, annual: AnnualPeak) -> list[str]:
    ok = [r for r in sources if r.status == "ok" and r.weight > 0]
    lines = []
    head = f"  Weather sources:      {len(ok)} of {len(sources)} used"
    if len(ok) > 1:
        head += " (blended: " + ", ".join(f"{r.label} ×{r.weight:g}" for r in ok) + ")"
    lines.append(head)
    for r in sources:
        if r.status != "ok":
            lines.append(f"    {r.label:<11} unavailable — {r.error}")
            continue
        st = _src_stats(r, clear, annual)
        cloud = f"{st['daylight_cloud_pct']:.0f}%" if st["daylight_cloud_pct"] is not None else "n/a"
        lines.append(
            f"    {r.label:<11} cloud {cloud:>4}   score {st['score']:5.1f}   "
            f"({st['weather_factor_pct']:.0f}% of clear-sky)   [{_origin_txt(r)}]"
        )
    sp = source_spread(sources, clear, annual)
    if sp["n_used"] > 1:
        lines.append(
            f"    Spread: cloud {sp['cloud_spread_pts']:.0f} pts, score {sp['score_spread_pts']:.1f} pts "
            f"({sp['score_min']:.1f}–{sp['score_max']:.1f})  →  confidence {sp['confidence']}: {sp['note']}"
        )
    elif sp["n_used"] == 1:
        lines.append(f"    Confidence: {sp['confidence']} — {sp['note']}")
    return lines


def format_report(
    day: date,
    cfg: Config,
    clear: DayClearsky,
    annual: AnnualPeak,
    weather: WeatherDay | None,
    weather_error: str | None,
    sources: list | None = None,
) -> str:
    tz_short = _zone_label(cfg.timezone)
    weekday = datetime(day.year, day.month, day.day, tzinfo=cfg.tz).strftime("%A")
    max_pct = score_against_peak(clear.combined_kwh_m2, annual.peak_kwh_m2)
    shares = _plane_share(clear)
    sys_kw = cfg.system_kw_dc()
    assumption = ""
    if sys_kw is not None and cfg.panel_watts is not None and cfg.panel_watts_is_assumption:
        assumption = f"  ({cfg.panel_watts:.0f} W/panel is an assumption, not a confirmed rating)"

    plane_desc = ", ".join(
        f"{p.panels} {p.name} (az {p.azimuth:.0f}°, tilt {p.tilt:.2f}°)" for p in cfg.planes
    )
    lines = [
        f"Tesla Solar Bot  —  {weekday}, {day.strftime('%B %-d, %Y')}",
        f"Location: {cfg.lat:.4f}°N, {abs(cfg.lon):.4f}°{'W' if cfg.lon < 0 else 'E'}"
        f"  ({cfg.timezone})",
        f"Array: {plane_desc}",
    ]
    if sys_kw is not None:
        lines.append(f"Nameplate: {sys_kw:.2f} kW-DC{assumption}")
    lines.append("")
    lines.append(
        f"MAX POTENTIAL          {_pct(max_pct)}% of annual peak"
        f"    ({clear.combined_kwh_m2:.2f} kWh/m² panel-weighted clear-sky POA)"
    )
    if clear.combined_kwh is not None:
        lines.append(f"                       {_fmt_kwh(clear.combined_kwh)} at STC (clear sky, 25 °C)")
    lines.append(
        f"  Annual peak day:     {annual.peak_day.strftime('%B %-d, %Y')}"
        f"  ({annual.peak_kwh_m2:.2f} kWh/m² sets 100)"
    )
    share_txt = "  /  ".join(
        f"{clear.planes[p.key].name} {shares[p.key]:.0f}%"
        f" ({clear.planes[p.key].kwh_m2:.2f} kWh/m²)"
        for p in cfg.planes
    )
    lines.append(f"  East vs west share:  {share_txt}" if any(p.key in ("east", "west") for p in cfg.planes)
                 else f"  Plane share:         {share_txt}")
    peak_hours = ", ".join(
        f"{clear.planes[p.key].name} ~{_fmt_time(clear.planes[p.key].peak_local, tz_short)}"
        for p in cfg.planes
    )
    lines.append(f"  Clear-sky POA peaks: {peak_hours}")
    lines.append("")

    if weather is None:
        lines.append("WEATHER-ADJUSTED SCORE  unavailable")
        if weather_error:
            lines.append(f"  ({weather_error})")
        for r in sources or []:
            lines.append(f"    {r.label:<11} unavailable — {r.error}")
    else:
        wx_pct = score_against_peak(weather.combined_kwh_m2, annual.peak_kwh_m2)
        # Weather factor vs today's clear-sky (seasonal ceiling).
        if clear.combined_kwh_m2 > 0:
            weather_factor = 100.0 * weather.combined_kwh_m2 / clear.combined_kwh_m2
            raw_factor = 100.0 * weather.combined_kwh_m2_pre_temp / clear.combined_kwh_m2
        else:
            weather_factor = 0.0
            raw_factor = 0.0
        n_ok = len([r for r in (sources or []) if r.status == "ok" and r.weight > 0])
        blend_note = f"   (blend of {n_ok} sources)" if n_ok > 1 else ""
        lines.append(f"WEATHER-ADJUSTED SCORE  {_pct(wx_pct)} / 100{blend_note}")
        lines.append(
            f"  Seasonal ceiling:    {_pct(max_pct)}  "
            f"(today's clear-sky geometry vs the annual peak)"
        )
        lines.append(
            f"  Weather factor:      {weather_factor:.0f}% of today's clear-sky"
            f"  (irradiance {raw_factor:.0f}%, then cell-temp applied)"
        )
        if weather.daylight_cloud_pct is not None:
            lines.append(f"    Daylight cloud cover:     {weather.daylight_cloud_pct:.0f}%")
        if weather.daylight_precip_mm is not None:
            lines.append(f"    Daylight precipitation:   {weather.daylight_precip_mm:.1f} mm")
        if weather.mean_cell_temp_c is not None and weather.mean_temp_factor is not None:
            derate = (weather.mean_temp_factor - 1.0) * 100.0
            lines.append(
                f"    Cell-temp derate:         {derate:+.1f}%  "
                f"(POA-weighted cell {weather.mean_cell_temp_c:.0f} °C, "
                f"γ={cfg.temp_coeff*100:.2f} %/°C)"
            )
        if weather.combined_kwh is not None:
            lines.append(f"  Estimated production:  {_fmt_kwh(weather.combined_kwh)}")
        wx_share = []
        for p in cfg.planes:
            pd = weather.planes[p.key]
            wx_share.append(
                f"{pd.name} {pd.kwh_m2:.2f} kWh/m², peak ~{_fmt_time(pd.peak_local, tz_short)}"
            )
        lines.append("  Per-plane weather POA: " + "  |  ".join(wx_share))
        if sources:
            lines.extend(source_lines(sources, clear, annual))
        for w in weather.warnings:
            lines.append(f"  note: {w}")
        lines.append("")
        # Short seasonal vs weather narrative
        cut = 100.0 - weather_factor
        clouds = weather.daylight_cloud_pct
        precip = weather.daylight_precip_mm or 0.0
        nearly_clear = (
            (clouds is not None and clouds < 15 and precip < 0.2 and cut < 8)
            or (weather_factor > 97 and cut < 8 and precip < 0.2)
        )
        if weather_factor > 102:
            wx_clause = (
                "The weather data came in a bit above this script's perfect-conditions "
                "clear-sky model (typical model spread); treat weather as essentially clear."
            )
        elif nearly_clear:
            wx_clause = (
                "Today's weather is essentially clear, so the score is almost all seasonal"
                + (f", with a small {cut:.0f}% cell-temp/model difference." if cut >= 1 else ".")
            )
        elif cut >= 1:
            wx_clause = (
                f"Today's weather then cuts that remaining potential by about {cut:.0f}%."
            )
        else:
            wx_clause = (
                "Today's weather is near clear-sky, so the score is almost all seasonal."
            )
        lines.append(
            f"Breakdown: a clear {day.strftime('%b %-d')} can only reach "
            f"{_pct(max_pct)}% of the year's best day (season). " + wx_clause
        )
    return "\n".join(lines) + "\n"


def report_to_dict(day, cfg, clear, annual, weather, weather_error, sources=None) -> dict:
    out = {
        "date": day.isoformat(),
        "location": {"lat": cfg.lat, "lon": cfg.lon, "timezone": cfg.timezone},
        "planes": [
            {
                "name": p.name,
                "azimuth": p.azimuth,
                "tilt": p.tilt,
                "panels": p.panels,
                "watts": cfg.watts_for(p),
            }
            for p in cfg.planes
        ],
        "system_kw_dc": cfg.system_kw_dc(),
        "panel_watts_is_assumption": cfg.panel_watts_is_assumption,
        "annual_peak_day": annual.peak_day.isoformat(),
        "annual_peak_kwh_m2": annual.peak_kwh_m2,
        "annual_peak_kwh": annual.peak_kwh,
        "max_potential": {
            "percent_of_peak": score_against_peak(clear.combined_kwh_m2, annual.peak_kwh_m2),
            "kwh_m2": clear.combined_kwh_m2,
            "kwh": clear.combined_kwh,
            "planes": {
                k: {
                    "kwh_m2": pd.kwh_m2,
                    "kwh": pd.kwh,
                    "peak_poa_wm2": pd.peak_poa,
                    "peak_local": pd.peak_local.isoformat() if pd.peak_local else None,
                }
                for k, pd in clear.planes.items()
            },
        },
    }
    if weather is None:
        out["weather_adjusted"] = {"error": weather_error}
    else:
        out["weather_adjusted"] = {
            "score": score_against_peak(weather.combined_kwh_m2, annual.peak_kwh_m2),
            "kwh_m2": weather.combined_kwh_m2,
            "kwh_m2_pre_temp": weather.combined_kwh_m2_pre_temp,
            "kwh": weather.combined_kwh,
            "source": weather.source,
            "daylight_cloud_pct": weather.daylight_cloud_pct,
            "daylight_precip_mm": weather.daylight_precip_mm,
            "mean_cell_temp_c": weather.mean_cell_temp_c,
            "mean_temp_factor": weather.mean_temp_factor,
            "planes": {
                k: {
                    "kwh_m2": pd.kwh_m2,
                    "kwh": pd.kwh,
                    "peak_poa_wm2": pd.peak_poa,
                    "peak_local": pd.peak_local.isoformat() if pd.peak_local else None,
                }
                for k, pd in weather.planes.items()
            },
        }
    out["sources"] = sources_to_dict(sources, clear, annual, weather)
    return out


def sources_to_dict(sources, clear, annual, blended) -> dict:
    if sources is None:
        return {"used": [], "failed": [], "blend": None, "spread": None, "details": []}
    details = []
    for r in sources:
        d = {
            "name": r.name, "label": r.label, "status": r.status, "weight": r.weight,
            "origin": r.origin, "cache_age_min": r.age_min, "daylight_coverage": r.coverage,
            "method": r.method, "error": r.error,
        }
        if r.status == "ok":
            d.update(_src_stats(r, clear, annual))
        details.append(d)
    spread = source_spread(sources, clear, annual)
    blend = None
    if blended is not None:
        blend = {
            "score": score_against_peak(blended.combined_kwh_m2, annual.peak_kwh_m2),
            "kwh": blended.combined_kwh,
            "daylight_cloud_pct": blended.daylight_cloud_pct,
            "weights": {r.name: r.weight for r in sources if r.status == "ok"},
        }
    return {
        "used": [r.name for r in sources if r.status == "ok" and r.weight > 0],
        "failed": [{"name": r.name, "error": r.error} for r in sources if r.status != "ok"],
        "blend": blend,
        "spread": spread,
        "warnings": blended.warnings if blended is not None else [],
        "details": details,
    }


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

def _hour_frac(dt: datetime | None) -> float | None:
    if dt is None:
        return None
    return dt.hour + dt.minute / 60.0 + dt.second / 3600.0


def validate(cfg: Config, year: int) -> str:
    lines = ["Validation checks", "==================", ""]
    tz_short = _zone_label(cfg.timezone)
    # Solar position sanity: solar noon around this longitude, June 21.
    solstice = date(year, 6, 21)
    # Sample every 10 min, find when azimuth is closest to 180 and elevation max.
    max_el = -90.0
    max_el_at = None
    noon_az = None
    for local, _ in iter_timesteps(solstice, cfg.tz, 10):
        sun = solar_position(local, cfg.lat, cfg.lon)
        if sun.elevation > max_el:
            max_el = sun.elevation
            max_el_at = local
            noon_az = sun.azimuth
    decl = solar_position(max_el_at, cfg.lat, cfg.lon).declination if max_el_at else float("nan")
    expected_el = 90.0 - abs(cfg.lat - decl)
    lines.append("Solar position (NOAA algorithm), June 21:")
    lines.append(
        f"  Declination at max elevation: {decl:.2f}°  (expected ~23.4° near the solstice)"
    )
    lines.append(
        f"  Max elevation: {max_el:.2f}° at {_fmt_time(max_el_at, tz_short)}"
        f"  (az {noon_az:.1f}°, expected ~180° south; elev ≈ 90−|lat−decl| = {expected_el:.2f}°)"
    )
    ok_decl = 22.5 <= decl <= 24.0
    ok_az = noon_az is not None and abs((noon_az - 180.0 + 180) % 360 - 180) < 8
    ok_el = abs(max_el - expected_el) < 1.5
    lines.append(
        f"  Result: {'PASS' if (ok_decl and ok_az and ok_el) else 'FAIL'}"
        f"  (decl {'ok' if ok_decl else 'off'}, azimuth {'ok' if ok_az else 'off'}, "
        f"elevation {'ok' if ok_el else 'off'})"
    )
    lines.append("")

    print("Computing annual clear-sky POA for the configured array...", file=sys.stderr)
    annual = annual_clearsky(year, cfg, progress=True)
    southern = cfg.lat < 0
    summer_solstice = date(year, 12, 21) if southern else solstice
    solstice_delta = (annual.peak_day - summer_solstice).days
    lines.append("Combined-array annual clear-sky peak:")
    lines.append(
        f"  Peak day: {annual.peak_day.strftime('%B %-d, %Y')}  "
        f"({annual.peak_kwh_m2:.3f} kWh/m² panel-weighted)"
        + (f", {annual.peak_kwh:.2f} kWh-DC" if annual.peak_kwh is not None else "")
    )
    lines.append(
        f"  Offset from {'December' if southern else 'June'} 21: {solstice_delta:+d} day{'s' if abs(solstice_delta) != 1 else ''}"
    )
    # Informational only: east/west and low-tilt arrays peak near the summer
    # solstice, while a tilted array facing the equator often peaks in spring.
    near = abs(solstice_delta) <= 21  # within three weeks is "near the solstice"
    lines.append(
        f"  Result: {'PASS' if near else 'INFO'}  "
        f"(east/west and low-tilt arrays usually peak near the summer solstice; "
        f"a tilted array facing the equator can peak in spring)"
    )
    lines.append("")

    peak_clear = annual.days[annual.peak_day]
    lines.append(f"Plane peaks on the annual peak day ({annual.peak_day.isoformat()}):")
    east = peak_clear.planes.get("east")
    west = peak_clear.planes.get("west")
    for p in cfg.planes:
        pd = peak_clear.planes[p.key]
        lines.append(
            f"  {pd.name}: {pd.kwh_m2:.3f} kWh/m², "
            f"instantaneous POA peaks at {_fmt_time(pd.peak_local, tz_short)} "
            f"({pd.peak_poa:.0f} W/m²)"
        )
    morning_ok = evening_ok = True
    if east and west:
        eh, wh = _hour_frac(east.peak_local), _hour_frac(west.peak_local)
        # "Morning" / "afternoon" in local clock time. Solar noon here is ~1 PM ET in summer.
        morning_ok = eh is not None and eh < 12.5
        evening_ok = wh is not None and wh > 12.5
        order_ok = eh is not None and wh is not None and eh < wh
        lines.append(
            f"  Result: {'PASS' if (morning_ok and evening_ok and order_ok) else 'FAIL'}  "
            f"(east should peak in the morning, west in the afternoon)"
        )
    lines.append("")

    # Winter north-facing vs the real array, and a south reference — sanity only.
    winter = date(year, 12, 21)
    north_cfg = Config(
        lat=cfg.lat,
        lon=cfg.lon,
        timezone=cfg.timezone,
        elevation_m=cfg.elevation_m,
        albedo=cfg.albedo,
        temp_coeff=cfg.temp_coeff,
        panel_watts=cfg.panel_watts,
        panel_watts_is_assumption=cfg.panel_watts_is_assumption,
        step_minutes=cfg.step_minutes,
        planes=[Plane("north", 0.0, cfg.planes[0].tilt, cfg.total_panels or 1)],
    )
    south_cfg = Config(
        lat=cfg.lat,
        lon=cfg.lon,
        timezone=cfg.timezone,
        elevation_m=cfg.elevation_m,
        albedo=cfg.albedo,
        temp_coeff=cfg.temp_coeff,
        panel_watts=cfg.panel_watts,
        panel_watts_is_assumption=cfg.panel_watts_is_assumption,
        step_minutes=cfg.step_minutes,
        planes=[Plane("south30", 180.0, 30.0, cfg.total_panels or 1)],
    )
    print("Computing north- and south-facing winter/annual sanity checks...", file=sys.stderr)
    north_winter = clearsky_day(winter, north_cfg)
    real_winter = clearsky_day(winter, cfg)
    south_winter = clearsky_day(winter, south_cfg)
    north_ann = annual_clearsky(year, north_cfg)
    south_ann = annual_clearsky(year, south_cfg)
    ratio = (
        north_winter.combined_kwh_m2 / real_winter.combined_kwh_m2
        if real_winter.combined_kwh_m2
        else 0.0
    )
    lines.append("Winter solstice clear-sky comparison (same tilt / 30° south):")
    lines.append(
        f"  Configured array: {real_winter.combined_kwh_m2:.3f} kWh/m²  "
        f"({score_against_peak(real_winter.combined_kwh_m2, annual.peak_kwh_m2):.1f}% of its annual peak)"
    )
    lines.append(
        f"  North-facing, same tilt: {north_winter.combined_kwh_m2:.3f} kWh/m²  "
        f"({score_against_peak(north_winter.combined_kwh_m2, north_ann.peak_kwh_m2):.1f}% of a north array's peak; "
        f"{100*ratio:.0f}% of the configured array's winter day)"
    )
    lines.append(
        f"  South-facing 30° (reference only): {south_winter.combined_kwh_m2:.3f} kWh/m²  "
        f"(south annual peak {south_ann.peak_day.strftime('%B %-d')}, {south_ann.peak_kwh_m2:.3f} kWh/m²)"
    )
    north_lower = north_winter.combined_kwh_m2 < 0.7 * real_winter.combined_kwh_m2
    lines.append(
        f"  Result: {'PASS' if north_lower else 'FAIL'}  "
        f"(informational for mid-latitude northern sites: a north-facing roof scores much lower in winter than a south or east/west roof)"
    )
    lines.append("")
    lines.append(
        f"South-30° annual peak day is {south_ann.peak_day.strftime('%B %-d, %Y')} "
        f"(for a tilted south roof the peak may fall in late spring or summer, not exactly June 21)."
    )
    return "\n".join(lines) + "\n", annual


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description=(
            "Daily MAX POTENTIAL and weather-adjusted solar scores for a multi-plane roof, "
            "normalized to the year's clear-sky peak."
        )
    )
    p.add_argument("--config", help="Path to config.toml or config.json (default: config.toml next to this script)")
    p.add_argument("--date", help="Local date YYYY-MM-DD (default: today)")
    p.add_argument("--lat", type=float, help="Latitude, degrees north")
    p.add_argument("--lon", type=float, help="Longitude, degrees east (west is negative)")
    p.add_argument("--timezone", help="IANA timezone, e.g. America/New_York")
    p.add_argument("--panel-watts", type=float, help="Nameplate watts per panel (overrides config)")
    p.add_argument("--system-kw", type=float, help="Total DC nameplate kW (overrides panel watts)")
    p.add_argument(
        "--temp-coeff",
        type=float,
        help="Power temperature coefficient as a fraction per °C (default -0.004)",
    )
    p.add_argument("--step-minutes", type=int, choices=range(5, 16), metavar="5-15",
                   help="Clear-sky integration step in minutes (5–15, default 10)")
    p.add_argument(
        "--plane",
        action="append",
        type=parse_plane_flag,
        dest="planes",
        help="Replace the config plane list. Repeatable. Format: name:az:tilt:panels[:watts]",
    )
    p.add_argument("--validate", action="store_true", help="Run geometry and peak-day sanity checks")
    p.add_argument("--json", action="store_true", help="Print the daily report as JSON")
    p.add_argument(
        "--no-weather",
        action="store_true",
        help="Skip all weather calls and print only the clear-sky max potential",
    )
    p.add_argument("--refresh", action="store_true",
                   help="Ignore the on-disk weather cache and fetch fresh data")
    p.add_argument("--sources", help="Comma list of sources to use: open-meteo,nws,met-norway (default: all)")
    p.add_argument("--simulate-fail", action="append", metavar="SOURCE",
                   help="Testing: pretend this source failed (repeatable)")
    return p


def apply_cli_overrides(cfg: Config, args) -> Config:
    if args.lat is not None:
        cfg.lat = args.lat
    if args.lon is not None:
        cfg.lon = args.lon
    if args.timezone:
        cfg.timezone = args.timezone
    if args.panel_watts is not None:
        cfg.panel_watts = args.panel_watts
    if args.system_kw is not None:
        cfg.system_kw = args.system_kw
        cfg.panel_watts = None
        cfg.panel_watts_is_assumption = False
    if args.temp_coeff is not None:
        cfg.temp_coeff = args.temp_coeff
    if args.step_minutes is not None:
        cfg.step_minutes = args.step_minutes
    if args.planes:
        cfg.planes = args.planes
    return cfg


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        cfg = apply_cli_overrides(load_config(find_config_path(args.config)), args)
    except (FileNotFoundError, ValueError) as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2
    today = datetime.now(cfg.tz).date()
    if args.date:
        day = date.fromisoformat(args.date)
    else:
        day = today

    if args.validate:
        text, annual = validate(cfg, day.year)
        print(text)
        # Still print today's (or --date) scores after the checks.
        print("Daily report for the requested date")
        print("===================================")
        print()

    print(f"Computing {day.year} clear-sky year for the configured array...", file=sys.stderr)
    annual = annual_clearsky(day.year, cfg, progress=False)
    clear = annual.days[day] if day in annual.days else clearsky_day(day, cfg)

    weather = None
    weather_error = None
    sources = None
    if not args.no_weather:
        weather, sources = weather_report(
            day, cfg, today=today, refresh=args.refresh,
            only=args.sources.split(",") if args.sources else None,
            simulate_fail=args.simulate_fail,
        )
        if weather is None:
            weather_error = "all weather sources failed: " + "; ".join(
                f"{r.label}: {r.error}" for r in sources
            )

    if args.json:
        print(json.dumps(report_to_dict(day, cfg, clear, annual, weather, weather_error, sources), indent=2))
    else:
        print(format_report(day, cfg, clear, annual, weather, weather_error, sources))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
