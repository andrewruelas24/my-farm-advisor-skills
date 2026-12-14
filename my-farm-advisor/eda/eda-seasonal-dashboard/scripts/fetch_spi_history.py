#!/usr/bin/env python3
"""Fetch a dedicated NASA POWER precipitation history for SPI calibration."""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import yaml

REPO_ROOT = Path(__file__).resolve().parents[4]
NASA_POWER_LIB = REPO_ROOT / "my-farm-advisor" / "data-pipeline" / "src" / "scripts" / "lib"
sys.path.insert(0, str(NASA_POWER_LIB))
from nasa_power import query_api_point_weather  # noqa: E402

DEFAULT_CONFIG = Path(__file__).resolve().parents[1] / "selection.yaml"
API_ENDPOINT = "https://power.larc.nasa.gov/api/temporal/daily/point"


def _load_config(path: Path) -> dict[str, Any]:
    with path.open(encoding="utf-8") as stream:
        config = yaml.safe_load(stream)
    if not isinstance(config, dict):
        raise ValueError(f"Expected a mapping in config: {path}")
    return config


def _field_location(weather_path: Path, source_field_id: str) -> tuple[float, float]:
    weather = pd.read_csv(weather_path, usecols=["field_id", "lat", "lon"])
    selected = weather.loc[weather["field_id"].astype(str) == source_field_id]
    coordinates = selected[["lat", "lon"]].drop_duplicates().dropna()
    if coordinates.empty or len(coordinates) != 1:
        raise ValueError(
            f"Expected one complete weather coordinate for {source_field_id!r}; "
            f"found {len(coordinates)}"
        )
    return float(coordinates.iloc[0]["lat"]), float(coordinates.iloc[0]["lon"])


def fetch_history(
    *,
    weather_path: Path,
    source_field_id: str,
    lat: float,
    lon: float,
    start_year: int,
    end_year: int,
    time_standard: str,
) -> pd.DataFrame:
    frames: list[pd.DataFrame] = []
    for year in range(start_year, end_year + 1):
        print(f"Fetching NASA POWER PRECTOTCORR {year} ({time_standard.upper()})")
        frame = query_api_point_weather(
            lat=lat,
            lon=lon,
            year=year,
            time_standard=time_standard,
            parameters=["PRECTOTCORR"],
        )
        if frame.empty:
            raise RuntimeError(f"NASA POWER returned no precipitation rows for {year}")
        expected_dates = pd.date_range(f"{year}-01-01", f"{year}-12-31", freq="D")
        frame = frame.copy()
        frame["date"] = pd.to_datetime(frame["date"], errors="coerce")
        frame["PRECTOTCORR"] = pd.to_numeric(frame["PRECTOTCORR"], errors="coerce")
        frame = frame.sort_values("date").reset_index(drop=True)
        if frame["date"].isna().any() or frame["date"].duplicated().any():
            raise ValueError(f"Invalid or duplicate NASA POWER dates for {year}")
        if not pd.DatetimeIndex(frame["date"]).equals(expected_dates):
            raise ValueError(
                f"NASA POWER coverage for {year} is not the complete daily calendar "
                f"({len(frame)}/{len(expected_dates)} records)"
            )
        values = frame["PRECTOTCORR"].to_numpy(dtype="float64")
        if not np.isfinite(values).all() or (values < 0).any():
            raise ValueError(
                f"NASA POWER precipitation has missing, non-finite, or negative values for {year}"
            )
        frame.insert(0, "field_id", source_field_id)
        frame.insert(1, "lat", lat)
        frame.insert(2, "lon", lon)
        frames.append(frame[["field_id", "lat", "lon", "date", "PRECTOTCORR"]])
    history = pd.concat(frames, ignore_index=True).sort_values("date").reset_index(drop=True)
    expected_all = pd.date_range(
        f"{start_year}-01-01", f"{end_year}-12-31", freq="D"
    )
    if not pd.DatetimeIndex(history["date"]).equals(expected_all):
        raise ValueError("Fetched historical precipitation does not form a continuous daily axis")
    return history


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument(
        "--data-root",
        type=Path,
        default=Path(os.environ["DATA_PIPELINE_DATA_ROOT"])
        if os.environ.get("DATA_PIPELINE_DATA_ROOT")
        else None,
        help="DATA_PIPELINE_DATA_ROOT parent directory",
    )
    parser.add_argument("--force", action="store_true", help="replace cached history and metadata")
    args = parser.parse_args()
    if args.data_root is None:
        parser.error("--data-root or DATA_PIPELINE_DATA_ROOT is required")

    config = _load_config(args.config)
    selection = config["selection"]
    spi = config["analysis"]["spi"]
    runtime_base = args.data_root.expanduser().resolve() / "data-pipeline"
    weather_path = runtime_base / config["runtime"]["inputs"]["weather_csv"]
    history_path = runtime_base / config["runtime"]["spi_history_csv"]
    metadata_path = history_path.with_suffix(history_path.suffix + ".metadata.json")
    if not weather_path.is_file():
        raise FileNotFoundError(f"Selected field weather input is missing: {weather_path}")
    if not history_path.resolve().is_relative_to(runtime_base.resolve()):
        raise ValueError(f"SPI history must remain under the runtime data-pipeline root: {history_path}")

    start_year = int(spi["history_start_year"])
    end_year = int(spi["history_end_year"])
    baseline_start = int(spi["baseline_start_year"])
    baseline_end = int(spi["baseline_end_year"])
    time_standard = str(spi.get("time_standard", "lst")).lower()
    if end_year < baseline_end or baseline_start < start_year or baseline_end < baseline_start:
        raise ValueError("SPI history must cover the complete configured calibration baseline")

    lat, lon = _field_location(weather_path, str(selection["source_record_field_id"]))
    cache_metadata = {
        "source": "NASA POWER daily point API",
        "endpoint": API_ENDPOINT,
        "parameter": "PRECTOTCORR",
        "units": "mm/day",
        "field_id": str(selection["source_record_field_id"]),
        "latitude": lat,
        "longitude": lon,
        "time_standard": time_standard.upper(),
        "history_years": [start_year, end_year],
        "baseline_years": [baseline_start, baseline_end],
        "retrieval_date_utc": pd.Timestamp.now(tz="UTC").isoformat(),
        "coverage_policy": "All calendar days must be present, unique, finite, and non-negative; no imputation.",
    }
    if history_path.is_file() and metadata_path.is_file() and not args.force:
        existing = json.loads(metadata_path.read_text(encoding="utf-8"))
        stable_keys = (
            "source",
            "endpoint",
            "parameter",
            "units",
            "field_id",
            "latitude",
            "longitude",
            "time_standard",
            "history_years",
            "baseline_years",
        )
        if all(existing.get(key) == cache_metadata[key] for key in stable_keys):
            cached = pd.read_csv(history_path, parse_dates=["date"])
            expected = pd.date_range(
                f"{start_year}-01-01", f"{end_year}-12-31", freq="D"
            )
            values = pd.to_numeric(cached.get("PRECTOTCORR"), errors="coerce")
            if (
                len(cached) == len(expected)
                and pd.DatetimeIndex(cached["date"]).equals(expected)
                and cached["field_id"].astype(str).eq(str(selection["source_record_field_id"])).all()
                and np.isfinite(values.to_numpy(dtype="float64")).all()
                and (values >= 0).all()
            ):
                print(f"Using validated cached precipitation history: {history_path}")
                return 0
            print("Cached history failed validation; refetching.")
        parser.error(f"Cached history metadata differs; use --force to replace: {history_path}")

    history = fetch_history(
        weather_path=weather_path,
        source_field_id=str(selection["source_record_field_id"]),
        lat=lat,
        lon=lon,
        start_year=start_year,
        end_year=end_year,
        time_standard=time_standard,
    )
    history_path.parent.mkdir(parents=True, exist_ok=True)
    temp_csv = history_path.with_suffix(history_path.suffix + ".tmp")
    temp_metadata = metadata_path.with_suffix(metadata_path.suffix + ".tmp")
    history.to_csv(temp_csv, index=False, date_format="%Y-%m-%d")
    temp_metadata.write_text(
        json.dumps(cache_metadata, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    temp_csv.replace(history_path)
    temp_metadata.replace(metadata_path)
    print(
        f"Saved {len(history)} complete daily precipitation records "
        f"({start_year}–{end_year}) to {history_path}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
