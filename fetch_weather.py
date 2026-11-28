#!/usr/bin/env python3
"""
Sailaway Live Marine Weather Pipeline (100% U.S. Public Domain NOAA Data).

Downloads regional subgrids from:
  1. NOAA NOMADS GFS 0.25 deg (10m U/V wind, surface gusts, total cloud cover,
     precipitation rate, mean sea-level pressure, surface visibility)
  2. NOAA NOMADS GFS-Wave / WaveWatch III (significant wave height, primary wave
     period, primary wave direction)
  3. NOAA National Hurricane Center (NHC) CurrentStorms.json

Resamples onto an exact 0.5 deg Caribbean / Florida / Bahamas / Gulf grid
(lat 8.0..32.0 -> 49 rows south-to-north, lon -98.0..-57.0 -> 83 cols west-to-east)
and writes compact `dist/live_weather.json`, `dist/index.html`, and `dist/.nojekyll`.
"""

from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import math
import os
import re
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import numpy as np
import requests

# Locked geographic bounding box and 0.5 deg output grid
LAT_MIN = 8.0
LAT_MAX = 32.0
LON_MIN = -98.0
LON_MAX = -57.0
LAT_STEP = 0.5
LON_STEP = 0.5
ROWS = 49  # (32.0 - 8.0) / 0.5 + 1
COLS = 83  # (-57.0 - (-98.0)) / 0.5 + 1

# Download slightly padded subregion from NOMADS so boundary interpolation is exact
PAD_DEG = 1.0

MS_TO_KT = 1.9438444924406
NOMADS_GFS_FILTER = "https://nomads.ncep.noaa.gov/cgi-bin/filter_gfs_0p25.pl"
NOMADS_WAVE_FILTER = "https://nomads.ncep.noaa.gov/cgi-bin/filter_gfswave.pl"
NHC_STORMS_URL = "https://www.nhc.noaa.gov/CurrentStorms.json"

USER_AGENT = "SailawayMarineWeather/1.0 (+https://github.com/cruise-ship-simulator/marine_weather)"

SOURCES = [
    "NOAA Global Forecast System (GFS 0.25 deg) - U.S. Government Work (Public Domain)",
    "NOAA GFS-Wave / WaveWatch III - U.S. Government Work (Public Domain)",
    "NOAA National Hurricane Center (NHC) - U.S. Government Work (Public Domain)",
]


def utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def iso_utc(ts: dt.datetime) -> str:
    return ts.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def make_session() -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": USER_AGENT})
    return s


def http_get_with_retries(
    session: requests.Session,
    url: str,
    params: dict[str, str] | None = None,
    timeout: int = 60,
    retries: int = 3,
) -> requests.Response | None:
    for attempt in range(1, retries + 1):
        try:
            resp = session.get(url, params=params, timeout=timeout)
            if resp.status_code == 200:
                return resp
            if resp.status_code in (403, 404):
                return None
            print(
                f"  HTTP {resp.status_code} for {url} (attempt {attempt}/{retries})",
                file=sys.stderr,
            )
        except requests.RequestException as exc:
            print(
                f"  Request error for {url} (attempt {attempt}/{retries}): {exc}",
                file=sys.stderr,
            )
        if attempt < retries:
            time.sleep(2.0 * attempt)
    return None


def download_gfs_grib(
    session: requests.Session,
    cycle_dt: dt.datetime,
    fhr: int,
    dest_path: Path,
) -> bool:
    date_str = cycle_dt.strftime("%Y%m%d")
    cyc_str = cycle_dt.strftime("%H")
    fhr_str = f"f{fhr:03d}"

    params = {
        "dir": f"/gfs.{date_str}/{cyc_str}/atmos",
        "file": f"gfs.t{cyc_str}z.pgrb2.0p25.{fhr_str}",
        "var_UGRD": "on",
        "var_VGRD": "on",
        "var_GUST": "on",
        "var_TCDC": "on",
        "var_PRATE": "on",
        "var_PRMSL": "on",
        "var_VIS": "on",
        "lev_10_m_above_ground": "on",
        "lev_surface": "on",
        "lev_mean_sea_level": "on",
        "lev_entire_atmosphere": "on",
        "subregion": "",
        "toplat": f"{LAT_MAX + PAD_DEG:.1f}",
        "bottomlat": f"{LAT_MIN - PAD_DEG:.1f}",
        "leftlon": f"{LON_MIN - PAD_DEG:.1f}",
        "rightlon": f"{LON_MAX + PAD_DEG:.1f}",
    }

    resp = http_get_with_retries(session, NOMADS_GFS_FILTER, params=params, timeout=90)
    if resp is None or len(resp.content) < 4096 or resp.content[:4] != b"GRIB":
        return False

    dest_path.write_bytes(resp.content)
    print(
        f"Downloaded GFS {date_str}/{cyc_str}Z {fhr_str}: {len(resp.content):,} bytes"
    )
    return True


def download_wave_grib(
    session: requests.Session,
    cycle_dt: dt.datetime,
    fhr: int,
    dest_path: Path,
) -> str | None:
    date_str = cycle_dt.strftime("%Y%m%d")
    cyc_str = cycle_dt.strftime("%H")

    # Prefer higher-res Western Atlantic grid (atlocn.0p16), fall back to global.0p25
    fhr_candidates = [fhr]
    if fhr != 0:
        fhr_candidates.append(0)

    for grid_tag in ("atlocn.0p16", "global.0p25"):
        for try_fhr in fhr_candidates:
            fhr_str = f"f{try_fhr:03d}"
            params = {
                "dir": f"/gfs.{date_str}/{cyc_str}/wave/gridded",
                "file": f"gfswave.t{cyc_str}z.{grid_tag}.{fhr_str}.grib2",
                "var_HTSGW": "on",
                "var_PERPW": "on",
                "var_DIRPW": "on",
                "lev_surface": "on",
                "subregion": "",
                "toplat": f"{LAT_MAX + PAD_DEG:.1f}",
                "bottomlat": f"{LAT_MIN - PAD_DEG:.1f}",
                "leftlon": f"{LON_MIN - PAD_DEG:.1f}",
                "rightlon": f"{LON_MAX + PAD_DEG:.1f}",
            }
            resp = http_get_with_retries(
                session, NOMADS_WAVE_FILTER, params=params, timeout=90
            )
            if resp is not None and len(resp.content) >= 2048 and resp.content[:4] == b"GRIB":
                dest_path.write_bytes(resp.content)
                print(
                    f"Downloaded GFS-Wave ({grid_tag}) {date_str}/{cyc_str}Z {fhr_str}: "
                    f"{len(resp.content):,} bytes"
                )
                return f"{grid_tag} {fhr_str}"
    return None


def _extract_2d_field(
    datasets: list[Any],
    candidates: tuple[str, ...],
    grib_short_names: tuple[str, ...] = (),
    prefer_level_types: tuple[str, ...] = (),
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """
    Search cfgrib datasets for a matching 2D (latitude, longitude) DataArray.
    Prefers stepType == 'instant' over 'avg' when multiple hypercubes exist.
    Returns (lats_asc, lons_west_to_east_deg180, values_2d_float64).
    """
    matches: list[tuple[int, Any]] = []

    for ds in datasets:
        for var_name, da in ds.data_vars.items():
            attrs = da.attrs or {}
            short_name = str(attrs.get("GRIB_shortName", "")).lower()
            cf_name = str(attrs.get("GRIB_cfVarName", "")).lower()
            vlow = var_name.lower()

            name_ok = (
                vlow in candidates
                or cf_name in candidates
                or short_name in grib_short_names
                or short_name in candidates
            )
            if not name_ok:
                continue

            level_type = str(attrs.get("GRIB_typeOfLevel", "")).lower()
            step_type = str(attrs.get("GRIB_stepType", "instant")).lower()

            score = 0
            if prefer_level_types:
                if any(lt in level_type for lt in prefer_level_types):
                    score += 20
                else:
                    score -= 10
            if step_type == "instant":
                score += 10
            elif step_type in ("avg", "accum"):
                score += 5

            matches.append((score, da))

    if not matches:
        available = [
            (
                v,
                ds[v].attrs.get("GRIB_shortName"),
                ds[v].attrs.get("GRIB_typeOfLevel"),
                ds[v].attrs.get("GRIB_stepType"),
            )
            for ds in datasets
            for v in ds.data_vars
        ]
        raise KeyError(
            f"Could not find GRIB variable matching {candidates}/{grib_short_names}. "
            f"Available: {available}"
        )

    matches.sort(key=lambda item: item[0], reverse=True)
    da = matches[0][1]

    # Squeeze any singleton non-spatial dimensions (time, step, heightAboveGround, etc.)
    da = da.squeeze(drop=True)
    lats = np.asarray(da["latitude"].values, dtype=np.float64)
    lons = np.asarray(da["longitude"].values, dtype=np.float64)
    vals = np.asarray(da.values, dtype=np.float64)

    if vals.ndim != 2:
        raise ValueError(f"Expected 2D array for {da.name}, got shape {vals.shape}")

    # Normalize longitudes to [-180, 180)
    lons = ((lons + 180.0) % 360.0) - 180.0

    # Ensure ascending latitude (south -> north) and ascending longitude (west -> east)
    if lats[0] > lats[-1]:
        lats = lats[::-1]
        vals = vals[::-1, :]
    if lons[0] > lons[-1]:
        order = np.argsort(lons)
        lons = lons[order]
        vals = vals[:, order]

    return lats, lons, vals


def bilinear_resample(
    src_lats: np.ndarray,
    src_lons: np.ndarray,
    src_vals: np.ndarray,
    tgt_lats: np.ndarray,
    tgt_lons: np.ndarray,
) -> np.ndarray:
    """
    NaN-aware vectorized bilinear interpolation from regular (src_lats, src_lons)
    onto target (tgt_lats, tgt_lons). Returns shape (len(tgt_lats), len(tgt_lons)).
    """
    if (
        src_lats[0] > tgt_lats[0] + 1e-6
        or src_lats[-1] < tgt_lats[-1] - 1e-6
        or src_lons[0] > tgt_lons[0] + 1e-6
        or src_lons[-1] < tgt_lons[-1] - 1e-6
    ):
        raise ValueError(
            f"Source grid lat [{src_lats[0]:.2f}, {src_lats[-1]:.2f}], "
            f"lon [{src_lons[0]:.2f}, {src_lons[-1]:.2f}] does not cover target box "
            f"lat [{tgt_lats[0]:.2f}, {tgt_lats[-1]:.2f}], "
            f"lon [{tgt_lons[0]:.2f}, {tgt_lons[-1]:.2f}]"
        )

    # Latitude indices & fractions
    iy1 = np.searchsorted(src_lats, tgt_lats, side="right")
    iy1 = np.clip(iy1, 1, len(src_lats) - 1)
    iy0 = iy1 - 1
    dy = (tgt_lats - src_lats[iy0]) / (src_lats[iy1] - src_lats[iy0])
    dy = np.clip(dy, 0.0, 1.0)

    # Longitude indices & fractions
    ix1 = np.searchsorted(src_lons, tgt_lons, side="right")
    ix1 = np.clip(ix1, 1, len(src_lons) - 1)
    ix0 = ix1 - 1
    dx = (tgt_lons - src_lons[ix0]) / (src_lons[ix1] - src_lons[ix0])
    dx = np.clip(dx, 0.0, 1.0)

    v00 = src_vals[np.ix_(iy0, ix0)]
    v01 = src_vals[np.ix_(iy0, ix1)]
    v10 = src_vals[np.ix_(iy1, ix0)]
    v11 = src_vals[np.ix_(iy1, ix1)]

    w00 = (1.0 - dy)[:, None] * (1.0 - dx)[None, :]
    w01 = (1.0 - dy)[:, None] * dx[None, :]
    w10 = dy[:, None] * (1.0 - dx)[None, :]
    w11 = dy[:, None] * dx[None, :]

    acc = np.zeros((len(tgt_lats), len(tgt_lons)), dtype=np.float64)
    wsum = np.zeros_like(acc)

    for v, w in ((v00, w00), (v01, w01), (v10, w10), (v11, w11)):
        valid = np.isfinite(v)
        w_eff = np.where(valid, w, 0.0)
        acc += np.where(valid, v * w_eff, 0.0)
        wsum += w_eff

    out = np.full_like(acc, np.nan)
    mask = wsum > 1e-12
    out[mask] = acc[mask] / wsum[mask]
    return out


def nearest_valid_fill(grid: np.ndarray, lats: np.ndarray, lons: np.ndarray) -> np.ndarray:
    """
    Fill NaN/non-finite cells (e.g. land cells in WaveWatch III) with the value
    of the nearest valid ocean cell using Euclidean distance in (lat, lon) degrees
    so coastal bilinear interpolation never sees NaN or artificial zero cliffs.
    """
    filled = grid.copy()
    valid_mask = np.isfinite(filled)
    if np.all(valid_mask):
        return filled
    if not np.any(valid_mask):
        raise ValueError("Grid has zero finite ocean cells; cannot fill")

    lat2d, lon2d = np.meshgrid(lats, lons, indexing="ij")
    valid_lats = lat2d[valid_mask]
    valid_lons = lon2d[valid_mask]
    valid_vals = filled[valid_mask]

    nan_mask = ~valid_mask
    nan_lats = lat2d[nan_mask]
    nan_lons = lon2d[nan_mask]

    # Process in chunks to keep memory tiny even on larger grids
    cos_lat = math.cos(math.radians(0.5 * (LAT_MIN + LAT_MAX)))
    out_vals = np.empty(len(nan_lats), dtype=np.float64)
    chunk = 256
    for i in range(0, len(nan_lats), chunk):
        dlat = nan_lats[i : i + chunk, None] - valid_lats[None, :]
        dlon = (nan_lons[i : i + chunk, None] - valid_lons[None, :]) * cos_lat
        d2 = dlat * dlat + dlon * dlon
        nearest_idx = np.argmin(d2, axis=1)
        out_vals[i : i + chunk] = valid_vals[nearest_idx]

    filled[nan_mask] = out_vals
    return filled


def decode_gfs_and_wave(
    gfs_path: Path, wave_path: Path
) -> dict[str, np.ndarray]:
    import cfgrib  # Deferred import so --validate works without eccodes

    tgt_lats = np.linspace(LAT_MIN, LAT_MAX, ROWS)
    tgt_lons = np.linspace(LON_MIN, LON_MAX, COLS)

    gfs_datasets = cfgrib.open_datasets(
        str(gfs_path), backend_kwargs={"indexpath": ""}
    )
    wave_datasets = cfgrib.open_datasets(
        str(wave_path), backend_kwargs={"indexpath": ""}
    )

    try:
        # GFS atmospheric variables
        u_raw = _extract_2d_field(
            gfs_datasets,
            candidates=("u10", "ugrd", "10u"),
            grib_short_names=("10u", "ugrd", "u"),
            prefer_level_types=("heightaboveground",),
        )
        v_raw = _extract_2d_field(
            gfs_datasets,
            candidates=("v10", "vgrd", "10v"),
            grib_short_names=("10v", "vgrd", "v"),
            prefer_level_types=("heightaboveground",),
        )
        gust_raw = _extract_2d_field(
            gfs_datasets,
            candidates=("gust", "i10fg"),
            grib_short_names=("gust",),
            prefer_level_types=("surface",),
        )
        tcdc_raw = _extract_2d_field(
            gfs_datasets,
            candidates=("tcc", "tcdc"),
            grib_short_names=("tcc", "tcdc"),
            prefer_level_types=("atmosphere", "entireatmosphere"),
        )
        prate_raw = _extract_2d_field(
            gfs_datasets,
            candidates=("prate",),
            grib_short_names=("prate",),
            prefer_level_types=("surface",),
        )
        prmsl_raw = _extract_2d_field(
            gfs_datasets,
            candidates=("prmsl", "msl"),
            grib_short_names=("prmsl", "msl"),
            prefer_level_types=("meansea",),
        )
        vis_raw = _extract_2d_field(
            gfs_datasets,
            candidates=("vis",),
            grib_short_names=("vis",),
            prefer_level_types=("surface",),
        )

        # GFS-Wave / WaveWatch III variables
        htsgw_raw = _extract_2d_field(
            wave_datasets,
            candidates=("swh", "htsgw"),
            grib_short_names=("swh", "htsgw"),
            prefer_level_types=("surface",),
        )
        perpw_raw = _extract_2d_field(
            wave_datasets,
            candidates=("perpw", "pp1d", "mwp"),
            grib_short_names=("perpw", "pp1d"),
            prefer_level_types=("surface",),
        )
        dirpw_raw = _extract_2d_field(
            wave_datasets,
            candidates=("dirpw", "mwd"),
            grib_short_names=("dirpw", "mwd"),
            prefer_level_types=("surface",),
        )
    finally:
        for ds in gfs_datasets:
            ds.close()
        for ds in wave_datasets:
            ds.close()

    # Resample GFS fields onto 49x83 grid
    wind_u_kt = bilinear_resample(*u_raw, tgt_lats, tgt_lons) * MS_TO_KT
    wind_v_kt = bilinear_resample(*v_raw, tgt_lats, tgt_lons) * MS_TO_KT
    wind_spd_kt = np.hypot(wind_u_kt, wind_v_kt)

    gust_kt = bilinear_resample(*gust_raw, tgt_lats, tgt_lons) * MS_TO_KT
    gust_kt = np.maximum(np.maximum(gust_kt, wind_spd_kt), 0.0)

    cloud_pct = np.clip(bilinear_resample(*tcdc_raw, tgt_lats, tgt_lons), 0.0, 100.0)
    rain_mm_hr = np.clip(
        bilinear_resample(*prate_raw, tgt_lats, tgt_lons) * 3600.0, 0.0, 300.0
    )
    pressure_hpa = bilinear_resample(*prmsl_raw, tgt_lats, tgt_lons) / 100.0
    vis_km = np.clip(bilinear_resample(*vis_raw, tgt_lats, tgt_lons) / 1000.0, 0.0, 50.0)

    # Fill any stray missing cells in GFS fields just in case
    wind_u_kt = nearest_valid_fill(wind_u_kt, tgt_lats, tgt_lons)
    wind_v_kt = nearest_valid_fill(wind_v_kt, tgt_lats, tgt_lons)
    gust_kt = nearest_valid_fill(gust_kt, tgt_lats, tgt_lons)
    cloud_pct = nearest_valid_fill(cloud_pct, tgt_lats, tgt_lons)
    rain_mm_hr = nearest_valid_fill(rain_mm_hr, tgt_lats, tgt_lons)
    pressure_hpa = nearest_valid_fill(pressure_hpa, tgt_lats, tgt_lons)
    vis_km = nearest_valid_fill(vis_km, tgt_lats, tgt_lons)

    # Resample GFS-Wave fields with NaN-aware bilinear interpolation + nearest-ocean fill
    wave_m = np.clip(
        nearest_valid_fill(
            bilinear_resample(*htsgw_raw, tgt_lats, tgt_lons), tgt_lats, tgt_lons
        ),
        0.0,
        30.0,
    )
    swell_period_s = np.clip(
        nearest_valid_fill(
            bilinear_resample(*perpw_raw, tgt_lats, tgt_lons), tgt_lats, tgt_lons
        ),
        1.0,
        30.0,
    )

    # Interpolate wave direction via unit-vector (sin, cos) to avoid 0/360 wrap artifacts
    d_lats, d_lons, d_deg = dirpw_raw
    d_rad = np.deg2rad(d_deg)
    sin_grid = nearest_valid_fill(
        bilinear_resample(d_lats, d_lons, np.sin(d_rad), tgt_lats, tgt_lons),
        tgt_lats,
        tgt_lons,
    )
    cos_grid = nearest_valid_fill(
        bilinear_resample(d_lats, d_lons, np.cos(d_rad), tgt_lats, tgt_lons),
        tgt_lats,
        tgt_lons,
    )
    swell_dir_deg = np.mod(np.rad2deg(np.arctan2(sin_grid, cos_grid)), 360.0)

    return {
        "wind_u_kt": wind_u_kt,
        "wind_v_kt": wind_v_kt,
        "gust_kt": gust_kt,
        "wave_m": wave_m,
        "swell_period_s": swell_period_s,
        "swell_dir_deg": swell_dir_deg,
        "cloud_pct": cloud_pct,
        "rain_mm_hr": rain_mm_hr,
        "pressure_hpa": pressure_hpa,
        "vis_km": vis_km,
    }


def _parse_coord(numeric_val: Any, text_val: Any) -> float | None:
    if numeric_val is not None:
        try:
            v = float(numeric_val)
            if math.isfinite(v):
                return v
        except (TypeError, ValueError):
            pass
    if isinstance(text_val, str) and text_val.strip():
        m = re.match(r"^\s*([+-]?\d+(?:\.\d+)?)\s*([NSEWnsew])?\s*$", text_val)
        if m:
            v = float(m.group(1))
            hemi = (m.group(2) or "").upper()
            if hemi in ("S", "W"):
                v = -abs(v)
            elif hemi in ("N", "E"):
                v = abs(v)
            return v
    return None


def _parse_float(val: Any, default: float = 0.0) -> float:
    if val is None:
        return default
    try:
        v = float(val)
        return v if math.isfinite(v) else default
    except (TypeError, ValueError):
        return default


def _estimate_wind_radii(max_wind_kt: float) -> tuple[float, float, float]:
    """Fallback climatological outer wind radii (nm) when NHC JSON omits them."""
    r34 = round(min(180.0, 60.0 + (max_wind_kt - 34.0) * 1.4), 1) if max_wind_kt >= 34.0 else 0.0
    r50 = round(min(100.0, 35.0 + (max_wind_kt - 50.0) * 0.85), 1) if max_wind_kt >= 50.0 else 0.0
    r64 = round(min(55.0, 18.0 + (max_wind_kt - 64.0) * 0.45), 1) if max_wind_kt >= 64.0 else 0.0
    return r34, r50, r64


def fetch_nhc_storms(session: requests.Session) -> list[dict[str, Any]]:
    resp = http_get_with_retries(session, NHC_STORMS_URL, timeout=30)
    if resp is None:
        print("Warning: Could not fetch NHC CurrentStorms.json; continuing with empty storms list.", file=sys.stderr)
        return []

    try:
        raw = resp.json()
    except ValueError as exc:
        print(f"Warning: Invalid NHC JSON ({exc}); continuing with empty storms list.", file=sys.stderr)
        return []

    storms: list[dict[str, Any]] = []
    for item in raw.get("activeStorms", []) or []:
        lat = _parse_coord(item.get("latitudeNumeric"), item.get("latitude"))
        lon = _parse_coord(item.get("longitudeNumeric"), item.get("longitude"))
        if lat is None or lon is None:
            continue
        # Keep storms in or near the Atlantic / Caribbean / Gulf region
        if not (-2.0 <= lat <= 48.0 and -115.0 <= lon <= -30.0):
            continue

        max_wind_kt = round(max(0.0, _parse_float(item.get("intensity"), 0.0)), 1)
        pressure_raw = _parse_float(item.get("pressure"), 0.0)
        pressure_hpa = int(round(pressure_raw)) if 850.0 <= pressure_raw <= 1040.0 else 1005

        est_r34, est_r50, est_r64 = _estimate_wind_radii(max_wind_kt)
        r34_nm = round(max(0.0, _parse_float(item.get("r34_nm"), est_r34)), 1)
        r50_nm = round(max(0.0, _parse_float(item.get("r50_nm"), est_r50)), 1)
        r64_nm = round(max(0.0, _parse_float(item.get("r64_nm"), est_r64)), 1)

        movement_kt = round(max(0.0, _parse_float(item.get("movementSpeed"), 0.0)), 1)
        movement_dir_deg = int(round(_parse_float(item.get("movementDir"), 0.0))) % 360

        storms.append(
            {
                "id": str(item.get("id") or "").strip(),
                "name": str(item.get("name") or "UNNAMED").strip(),
                "classification": str(item.get("classification") or "TC").strip(),
                "lat": round(lat, 2),
                "lon": round(lon, 2),
                "max_wind_kt": max_wind_kt,
                "pressure_hpa": pressure_hpa,
                "r34_nm": r34_nm,
                "r50_nm": r50_nm,
                "r64_nm": r64_nm,
                "movement_kt": movement_kt,
                "movement_dir_deg": movement_dir_deg,
            }
        )

    print(f"Fetched NHC active storms in region: {len(storms)}")
    return storms


def round_1dp_list(arr: np.ndarray) -> list[float]:
    return [round(float(x), 1) for x in arr.ravel(order="C")]


def round_int_list(arr: np.ndarray, mod360: bool = False) -> list[int]:
    if mod360:
        return [int(round(float(x))) % 360 for x in arr.ravel(order="C")]
    return [int(round(float(x))) for x in arr.ravel(order="C")]


def candidate_cycles(now: dt.datetime, max_back_cycles: int = 8) -> list[dt.datetime]:
    floored_hour = (now.hour // 6) * 6
    latest = now.replace(hour=floored_hour, minute=0, second=0, microsecond=0)
    return [latest - dt.timedelta(hours=6 * i) for i in range(max_back_cycles)]


def build_weather_payload(session: requests.Session) -> tuple[dict[str, Any], dict[str, Any]]:
    now = utc_now()
    storms = fetch_nhc_storms(session)

    with tempfile.TemporaryDirectory(prefix="sailaway_grib_") as tmp_dir:
        tmp = Path(tmp_dir)
        gfs_path = tmp / "gfs.grib2"
        wave_path = tmp / "gfswave.grib2"

        last_err: Exception | None = None
        for cyc in candidate_cycles(now):
            age_hours = max(0, int(round((now - cyc).total_seconds() / 3600.0)))
            # Prefer forecast hour matching current UTC time (f001..f012), fall back to f001/f000
            target_fhr = max(1, min(12, age_hours))
            fhr_order: list[int] = []
            for h in (target_fhr, max(1, target_fhr - 1), 1, 0):
                if h not in fhr_order:
                    fhr_order.append(h)

            for fhr in fhr_order:
                print(
                    f"Trying cycle {cyc.strftime('%Y-%m-%d %HZ')} forecast f{fhr:03d}..."
                )
                if not download_gfs_grib(session, cyc, fhr, gfs_path):
                    continue
                wave_tag = download_wave_grib(session, cyc, fhr, wave_path)
                if wave_tag is None:
                    continue

                try:
                    fields = decode_gfs_and_wave(gfs_path, wave_path)
                except Exception as exc:
                    last_err = exc
                    print(
                        f"  Decode error for {cyc.strftime('%Y%m%d/%HZ')} f{fhr:03d}: {exc}",
                        file=sys.stderr,
                    )
                    continue

                payload: dict[str, Any] = {
                    "version": 1,
                    "generated_utc": iso_utc(now),
                    "gfs_cycle_utc": iso_utc(cyc),
                    "bounds": {
                        "lat_min": LAT_MIN,
                        "lat_max": LAT_MAX,
                        "lon_min": LON_MIN,
                        "lon_max": LON_MAX,
                    },
                    "grid": {
                        "rows": ROWS,
                        "cols": COLS,
                        "lat_step": LAT_STEP,
                        "lon_step": LON_STEP,
                        "order": "row_major_south_to_north",
                        "wind_u_kt": round_1dp_list(fields["wind_u_kt"]),
                        "wind_v_kt": round_1dp_list(fields["wind_v_kt"]),
                        "gust_kt": round_1dp_list(fields["gust_kt"]),
                        "wave_m": round_1dp_list(fields["wave_m"]),
                        "swell_period_s": round_1dp_list(fields["swell_period_s"]),
                        "swell_dir_deg": round_int_list(
                            fields["swell_dir_deg"], mod360=True
                        ),
                        "cloud_pct": round_int_list(fields["cloud_pct"]),
                        "rain_mm_hr": round_1dp_list(fields["rain_mm_hr"]),
                        "pressure_hpa": round_int_list(fields["pressure_hpa"]),
                        "vis_km": round_1dp_list(fields["vis_km"]),
                    },
                    "storms": storms,
                    "sources": SOURCES,
                }

                valid_utc = cyc + dt.timedelta(hours=fhr)
                meta = {
                    "forecast_hour": fhr,
                    "valid_utc": iso_utc(valid_utc),
                    "wave_source": wave_tag,
                }
                return payload, meta

        raise RuntimeError(
            f"Failed to fetch and decode GFS + GFS-Wave from any recent cycle. Last error: {last_err}"
        )


def validate_payload(payload: dict[str, Any]) -> None:
    expected_len = ROWS * COLS
    assert payload.get("version") == 1, "version must be 1"
    assert isinstance(payload.get("generated_utc"), str) and payload["generated_utc"].endswith("Z")
    assert isinstance(payload.get("gfs_cycle_utc"), str) and payload["gfs_cycle_utc"].endswith("Z")

    bounds = payload["bounds"]
    assert bounds == {
        "lat_min": LAT_MIN,
        "lat_max": LAT_MAX,
        "lon_min": LON_MIN,
        "lon_max": LON_MAX,
    }, f"Unexpected bounds: {bounds}"

    grid = payload["grid"]
    assert grid["rows"] == ROWS
    assert grid["cols"] == COLS
    assert grid["lat_step"] == LAT_STEP
    assert grid["lon_step"] == LON_STEP
    assert grid["order"] == "row_major_south_to_north"

    ranges: dict[str, tuple[float, float]] = {
        "wind_u_kt": (-200.0, 200.0),
        "wind_v_kt": (-200.0, 200.0),
        "gust_kt": (0.0, 250.0),
        "wave_m": (0.0, 30.0),
        "swell_period_s": (1.0, 30.0),
        "swell_dir_deg": (0, 359),
        "cloud_pct": (0, 100),
        "rain_mm_hr": (0.0, 300.0),
        "pressure_hpa": (850, 1070),
        "vis_km": (0.0, 50.0),
    }
    int_keys = {"swell_dir_deg", "cloud_pct", "pressure_hpa"}

    for key, (lo, hi) in ranges.items():
        arr = grid.get(key)
        assert isinstance(arr, list) and len(arr) == expected_len, (
            f"grid.{key} length {len(arr) if isinstance(arr, list) else None} != {expected_len}"
        )
        for v in arr:
            if key in int_keys:
                assert isinstance(v, int) and not isinstance(v, bool), f"grid.{key} must contain ints"
            else:
                assert isinstance(v, (int, float)) and not isinstance(v, bool)
                assert math.isfinite(v), f"grid.{key} contains non-finite value"
            assert lo <= v <= hi, f"grid.{key} value {v} outside [{lo}, {hi}]"

    # Sanity check non-degenerate atmospheric & ocean fields
    assert max(grid["wave_m"]) > 0.1, "wave_m appears degenerate (all near zero)"
    assert max(grid["pressure_hpa"]) - min(grid["pressure_hpa"]) >= 1, "pressure_hpa appears constant"
    wind_speeds = [math.hypot(u, v) for u, v in zip(grid["wind_u_kt"], grid["wind_v_kt"])]
    assert max(wind_speeds) > 1.0, "wind field appears degenerate (all near zero)"

    assert isinstance(payload.get("storms"), list)
    for storm in payload["storms"]:
        for req_k in (
            "id",
            "name",
            "classification",
            "lat",
            "lon",
            "max_wind_kt",
            "pressure_hpa",
            "r34_nm",
            "r50_nm",
            "r64_nm",
            "movement_kt",
            "movement_dir_deg",
        ):
            assert req_k in storm, f"storm missing key {req_k}"

    assert isinstance(payload.get("sources"), list) and len(payload["sources"]) == 3


def render_status_html(
    payload: dict[str, Any], meta: dict[str, Any], json_size_bytes: int
) -> str:
    grid = payload["grid"]
    wind_kt = [math.hypot(u, v) for u, v in zip(grid["wind_u_kt"], grid["wind_v_kt"])]

    def stats_row(label: str, vals: list[float] | list[int], unit: str, fmt: str = ".1f") -> str:
        lo = min(vals)
        avg = sum(vals) / len(vals)
        hi = max(vals)
        return (
            f"<tr><td>{html.escape(label)}</td>"
            f"<td>{lo:{fmt}} {unit}</td>"
            f"<td>{avg:{fmt}} {unit}</td>"
            f"<td>{hi:{fmt}} {unit}</td></tr>"
        )

    rows_html = "\n".join(
        [
            stats_row("10m Wind Speed", wind_kt, "kt"),
            stats_row("Surface Gusts", grid["gust_kt"], "kt"),
            stats_row("Significant Wave Height", grid["wave_m"], "m"),
            stats_row("Primary Wave Period", grid["swell_period_s"], "s"),
            stats_row("Total Cloud Cover", grid["cloud_pct"], "%", ".0f"),
            stats_row("Precipitation Rate", grid["rain_mm_hr"], "mm/hr"),
            stats_row("Sea-Level Pressure", grid["pressure_hpa"], "hPa", ".0f"),
            stats_row("Surface Visibility", grid["vis_km"], "km"),
        ]
    )

    storms = payload["storms"]
    if storms:
        storm_rows = "\n".join(
            f"<tr><td>{html.escape(s['name'])} ({html.escape(s['id'])})</td>"
            f"<td>{html.escape(s['classification'])}</td>"
            f"<td>{s['lat']:.2f}, {s['lon']:.2f}</td>"
            f"<td>{s['max_wind_kt']:.0f} kt</td>"
            f"<td>{s['pressure_hpa']} hPa</td>"
            f"<td>{s['movement_dir_deg']} deg @ {s['movement_kt']:.0f} kt</td></tr>"
            for s in storms
        )
        storms_section = (
            "<table><thead><tr><th>Storm</th><th>Class</th><th>Position</th>"
            "<th>Max Wind</th><th>Pressure</th><th>Motion</th></tr></thead>"
            f"<tbody>{storm_rows}</tbody></table>"
        )
    else:
        storms_section = "<p>No active tropical cyclones in the Atlantic / Caribbean / Gulf region.</p>"

    sources_li = "\n".join(f"<li>{html.escape(s)}</li>" for s in payload["sources"])

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Sailaway Live Marine Weather Feed</title>
  <style>
    body {{ font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif; max-width: 860px; margin: 2rem auto; padding: 0 1rem; color: #16222c; line-height: 1.5; }}
    h1, h2 {{ color: #0b3c5d; }}
    .meta {{ background: #f2f7fa; border: 1px solid #d5e4ee; border-radius: 8px; padding: 1rem 1.25rem; margin: 1rem 0; }}
    .meta p {{ margin: 0.25rem 0; }}
    table {{ width: 100%; border-collapse: collapse; margin: 1rem 0; }}
    th, td {{ text-align: left; padding: 0.5rem 0.75rem; border-bottom: 1px solid #dde6ec; }}
    th {{ background: #eef4f8; }}
    code {{ background: #eef4f8; padding: 0.15rem 0.35rem; border-radius: 4px; }}
    .disclaimer {{ font-size: 0.9rem; color: #4a5a66; border-top: 1px solid #dde6ec; margin-top: 2rem; padding-top: 1rem; }}
  </style>
</head>
<body>
  <h1>Sailaway Live Marine Weather Feed</h1>
  <div class="meta">
    <p><strong>JSON Endpoint:</strong> <a href="./live_weather.json"><code>live_weather.json</code></a> ({json_size_bytes / 1024:.1f} KB)</p>
    <p><strong>Generated (UTC):</strong> <code>{html.escape(payload['generated_utc'])}</code></p>
    <p><strong>GFS Cycle (UTC):</strong> <code>{html.escape(payload['gfs_cycle_utc'])}</code> (Forecast <code>f{meta['forecast_hour']:03d}</code>, valid <code>{html.escape(meta['valid_utc'])}</code>)</p>
    <p><strong>Wave Grid Source:</strong> <code>{html.escape(meta['wave_source'])}</code></p>
    <p><strong>Coverage:</strong> Lat {LAT_MIN}&deg;N to {LAT_MAX}&deg;N, Lon {LON_MIN}&deg; to {LON_MAX}&deg; ({ROWS} &times; {COLS} grid @ {LAT_STEP}&deg;)</p>
  </div>

  <h2>Regional Field Summary</h2>
  <table>
    <thead><tr><th>Variable</th><th>Min</th><th>Mean</th><th>Max</th></tr></thead>
    <tbody>
      {rows_html}
    </tbody>
  </table>

  <h2>Active NHC Tropical Cyclones</h2>
  {storms_section}

  <h2>Data Sources (U.S. Public Domain)</h2>
  <ul>
    {sources_li}
  </ul>

  <div class="disclaimer">
    <strong>Disclaimer:</strong> All weather data is derived from U.S. Government Works (NOAA / NCEP / NHC) in the Public Domain.
    This feed is generated strictly for simulation and entertainment in Sailaway and must <strong>NOT</strong> be used for real-world marine navigation or safety-of-life decisions.
  </div>
</body>
</html>
"""


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch and build Sailaway live marine weather JSON.")
    parser.add_argument("--out", default="dist", help="Output directory (default: dist)")
    parser.add_argument(
        "--validate",
        metavar="JSON_PATH",
        help="Validate an existing live_weather.json file instead of fetching.",
    )
    args = parser.parse_args()

    if args.validate:
        p = Path(args.validate)
        data = json.loads(p.read_text(encoding="utf-8"))
        validate_payload(data)
        print(
            f"Validation PASSED for {p} ({p.stat().st_size:,} bytes, "
            f"cycle={data['gfs_cycle_utc']}, storms={len(data['storms'])})"
        )
        return 0

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    session = make_session()
    payload, meta = build_weather_payload(session)
    validate_payload(payload)

    json_bytes = json.dumps(payload, separators=(",", ":"), allow_nan=False).encode("utf-8")
    json_path = out_dir / "live_weather.json"
    json_path.write_bytes(json_bytes)

    html_str = render_status_html(payload, meta, len(json_bytes))
    (out_dir / "index.html").write_text(html_str, encoding="utf-8")
    (out_dir / ".nojekyll").write_text("", encoding="utf-8")

    print(
        f"Wrote {json_path} ({len(json_bytes):,} bytes), "
        f"cycle={payload['gfs_cycle_utc']}, valid={meta['valid_utc']}, "
        f"wave={meta['wave_source']}, storms={len(payload['storms'])}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
