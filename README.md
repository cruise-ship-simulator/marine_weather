# Sailaway Live Marine Weather Feed

Automated, zero-API-key pipeline that builds a compact regional gridded marine weather dataset for **Sailaway** from 100% U.S. Public Domain NOAA weather models and publishes it via GitHub Actions to GitHub Pages:

- **Live JSON Feed:** `https://cruise-ship-simulator.github.io/marine_weather/live_weather.json`
- **Status Page:** `https://cruise-ship-simulator.github.io/marine_weather/`

## Coverage & Grid Specification

- **Bounding Box:** Caribbean, Florida, Bahamas, and Gulf of Mexico (`lat 8.0°N .. 32.0°N`, `lon -98.0° .. -57.0°`)
- **Resolution:** `0.5° × 0.5°` (`49` rows south-to-north × `83` columns west-to-east = `4,067` grid points)
- **Update Cadence:** Every 2 hours via GitHub Actions (`cron: '17 */2 * * *'`), plus manual `workflow_dispatch` and `push` to `main`.
- **Variables:**
  - `wind_u_kt`, `wind_v_kt` — 10m wind vector components (knots)
  - `gust_kt` — Surface wind gusts (knots)
  - `wave_m` — Significant wave height (meters; nearest-ocean filled over land cells for clean coastal bilinear interpolation)
  - `swell_period_s` — Primary wave period (seconds; nearest-ocean filled over land)
  - `swell_dir_deg` — Primary wave direction (degrees true `0..359`; unit-vector interpolated and nearest-ocean filled)
  - `cloud_pct` — Total cloud cover (`0..100` %)
  - `rain_mm_hr` — Surface precipitation rate (`mm/hr`)
  - `pressure_hpa` — Mean sea-level pressure (`hPa`)
  - `vis_km` — Surface visibility (`km`)
  - `storms` — Active NOAA NHC tropical cyclones in the Atlantic / Caribbean / Gulf region

## Data Sources & Legal Notices

All weather data published by this repository is sourced exclusively from **U.S. Government Works in the Public Domain** (17 U.S.C. § 105), requiring no API keys or commercial licenses:

1. **NOAA Global Forecast System (GFS 0.25°)** — National Centers for Environmental Prediction (NCEP) via NOAA NOMADS (`filter_gfs_0p25.pl`)
2. **NOAA GFS-Wave / WaveWatch III** — National Centers for Environmental Prediction (NCEP) via NOAA NOMADS (`filter_gfswave.pl`, `atlocn.0p16` with `global.0p25` fallback)
3. **NOAA National Hurricane Center (NHC)** — Active Tropical Cyclones (`CurrentStorms.json`)

> **Non-Navigation Disclaimer:** This feed is provided strictly for simulation and entertainment purposes in Sailaway. Do **NOT** use this data for real-world marine navigation, routing, or safety-of-life decisions. Always consult official NOAA / National Weather Service marine forecasts and notices to mariners.

## Setup Notes

1. In GitHub repository **Settings → Pages**, set **Source** to **GitHub Actions**.
2. Pushing to `main` (or running the **Update Live Marine Weather** workflow manually) installs `libeccodes-dev` + Python dependencies, fetches the latest available NOAA GFS + GFS-Wave + NHC data, validates `dist/live_weather.json`, and deploys `dist/` directly to GitHub Pages without committing generated artifacts into git history.

## Local Usage (Linux / macOS with ecCodes)

```bash
pip install -r requirements.txt
python fetch_weather.py --out dist
python fetch_weather.py --validate dist/live_weather.json
```
