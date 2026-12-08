#!/usr/bin/env python3
"""Render one field-year seasonal vegetation and weather dashboard."""

from __future__ import annotations

import argparse
import json
import math
import os
from datetime import date
from pathlib import Path
from typing import Any

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
import rasterio
from scipy.stats import gamma as gamma_distribution
from scipy.stats import norm as normal_distribution
from rasterio.features import geometry_mask
from rasterio.warp import Resampling, reproject, transform_geom
import yaml
from shapely.geometry import Point, mapping, shape

NDVI_MIN = -1.0
NDVI_MAX = 1.0
SENTINEL_CLOUD_SHADOW_CLASSES = {3, 8, 9, 10, 11}
DEFAULT_CONFIG = Path(__file__).resolve().parents[1] / "selection.yaml"
WEATHER_COLUMNS = ("PRECTOTCORR", "T2M", "T2M_MAX", "T2M_MIN")


def load_config(path: Path) -> dict[str, Any]:
    with path.open(encoding="utf-8") as stream:
        loaded = yaml.safe_load(stream)
    if not isinstance(loaded, dict):
        raise ValueError(f"Expected a mapping in config: {path}")
    return loaded


def parse_month_day(value: str, year: int) -> date:
    month, day = (int(part) for part in value.split("-", maxsplit=1))
    return date(year, month, day)


def load_spi_history(
    csv_path: Path,
    *,
    field_id: str,
    latitude: float,
    longitude: float,
    spi_config: dict[str, Any],
) -> tuple[pd.DataFrame, dict[str, Any]]:
    metadata_path = csv_path.with_suffix(csv_path.suffix + ".metadata.json")
    if not csv_path.is_file() or not metadata_path.is_file():
        raise FileNotFoundError(
            f"SPI history or metadata is missing: {csv_path}; "
            f"run scripts/fetch_spi_history.py first"
        )
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    expected_meta = {
        "parameter": str(spi_config["parameter"]),
        "units": str(spi_config["units"]),
        "field_id": field_id,
        "time_standard": str(spi_config["time_standard"]).upper(),
        "history_years": [
            int(spi_config["history_start_year"]),
            int(spi_config["history_end_year"]),
        ],
        "baseline_years": [
            int(spi_config["baseline_start_year"]),
            int(spi_config["baseline_end_year"]),
        ],
    }
    for key, expected in expected_meta.items():
        if metadata.get(key) != expected:
            raise ValueError(
                f"SPI history metadata mismatch for {key}: "
                f"{metadata.get(key)!r} != {expected!r}"
            )
    if not math.isclose(
        float(metadata.get("latitude", np.nan)), latitude, abs_tol=1e-7
    ) or not math.isclose(
        float(metadata.get("longitude", np.nan)), longitude, abs_tol=1e-7
    ):
        raise ValueError("SPI history coordinates do not match the selected field weather point")

    history = pd.read_csv(csv_path, parse_dates=["date"])
    required = {"field_id", "lat", "lon", "date", str(spi_config["parameter"])}
    missing = required - set(history.columns)
    if missing:
        raise ValueError(f"SPI history is missing columns: {sorted(missing)}")
    if set(history["field_id"].dropna().astype(str)) != {field_id}:
        raise ValueError("SPI history field ID does not match the selected field")
    history["date"] = pd.to_datetime(history["date"], errors="coerce")
    history[str(spi_config["parameter"])] = pd.to_numeric(
        history[str(spi_config["parameter"])], errors="coerce"
    )
    history = history.sort_values("date").reset_index(drop=True)
    if history["date"].isna().any() or history["date"].duplicated().any():
        raise ValueError("SPI history contains invalid or duplicate dates")
    precipitation = history[str(spi_config["parameter"])].to_numpy(dtype="float64")
    if not np.isfinite(precipitation).all() or (precipitation < 0).any():
        raise ValueError("SPI history has missing, non-finite, or negative precipitation")
    start_year, end_year = expected_meta["history_years"]
    expected_dates = pd.date_range(f"{start_year}-01-01", f"{end_year}-12-31", freq="D")
    if not pd.DatetimeIndex(history["date"]).equals(expected_dates):
        raise ValueError("SPI history does not cover every day in the configured period")
    return history, metadata


def calculate_spi3(
    history: pd.DataFrame,
    *,
    target_year: int,
    baseline_start_year: int,
    baseline_end_year: int,
    season_start_month: int,
    season_end_month: int,
    minimum_baseline_samples: int = 30,
) -> pd.DataFrame:
    """Calculate month-ending SPI-3 using calendar-month Gamma fits."""
    if baseline_end_year < baseline_start_year:
        raise ValueError("SPI baseline end year precedes its start year")
    if target_year < baseline_start_year or target_year > int(
        pd.to_datetime(history["date"]).dt.year.max()
    ):
        raise ValueError(f"SPI history does not contain target year {target_year}")
    dates = pd.to_datetime(history["date"], errors="coerce")
    values = pd.to_numeric(history["PRECTOTCORR"], errors="coerce")
    if dates.isna().any() or dates.duplicated().any():
        raise ValueError("SPI daily precipitation dates must be valid and unique")
    numeric = values.to_numpy(dtype="float64")
    if not np.isfinite(numeric).all() or (numeric < 0).any():
        raise ValueError("SPI daily precipitation must be complete, finite, and non-negative")

    daily = pd.Series(numeric, index=pd.DatetimeIndex(dates)).sort_index()
    full_dates = pd.date_range(daily.index.min(), daily.index.max(), freq="D")
    daily = daily.reindex(full_dates)
    if daily.isna().any():
        raise ValueError("SPI daily precipitation has missing calendar days")
    monthly = pd.DataFrame(
        {
            "total_mm": daily.resample("MS").sum(min_count=1),
            "valid_days": daily.resample("MS").count(),
        }
    )
    monthly["total_mm"] = monthly["total_mm"].where(
        monthly["valid_days"].to_numpy() == monthly.index.days_in_month
    )
    rolling = monthly["total_mm"].rolling(
        window=3, min_periods=3
    ).sum()
    target_rows: list[dict[str, Any]] = []
    for ending_month in range(season_start_month, season_end_month + 1):
        baseline = rolling.loc[
            (rolling.index.year >= baseline_start_year)
            & (rolling.index.year <= baseline_end_year)
            & (rolling.index.month == ending_month)
        ].dropna()
        expected_baseline_n = baseline_end_year - baseline_start_year + 1
        if (
            len(baseline) != expected_baseline_n
            or len(baseline) < minimum_baseline_samples
        ):
            raise ValueError(
                f"SPI-3 ending month {ending_month} has {len(baseline)} complete "
                f"baseline samples; requires {expected_baseline_n} "
                f"({minimum_baseline_samples} minimum)"
            )
        target_date = pd.Timestamp(year=target_year, month=ending_month, day=1)
        if target_date not in rolling.index or pd.isna(rolling.loc[target_date]):
            raise ValueError(
                f"SPI-3 target accumulation is incomplete for "
                f"{target_year}-{ending_month:02d}"
            )
        sample = baseline.to_numpy(dtype="float64")
        zero_probability = float(np.count_nonzero(sample == 0.0) / len(sample))
        positive = sample[sample > 0.0]
        if len(positive) < 2 or np.ptp(positive) <= 0:
            raise ValueError(
                f"SPI-3 Gamma fit is not identifiable for ending month {ending_month}"
            )
        shape, _, scale = gamma_distribution.fit(positive, floc=0)
        observed_total = float(rolling.loc[target_date])
        if observed_total == 0.0:
            probability = zero_probability
        else:
            probability = zero_probability + (1.0 - zero_probability) * float(
                gamma_distribution.cdf(observed_total, shape, loc=0, scale=scale)
            )
        epsilon = np.finfo("float64").eps
        spi_value = float(normal_distribution.ppf(np.clip(probability, epsilon, 1 - epsilon)))
        target_rows.append(
            {
                "date": target_date + pd.offsets.MonthEnd(0),
                "ending_month": ending_month,
                "precip_3month_mm": observed_total,
                "spi_3": spi_value,
                "baseline_sample_n": int(len(sample)),
                "zero_probability": zero_probability,
            }
        )
    return pd.DataFrame(target_rows)


def resolve_runtime_paths(
    config: dict[str, Any], data_root: Path
) -> tuple[Path, dict[str, str]]:
    runtime_base = data_root.expanduser().resolve() / "data-pipeline"
    return runtime_base, config["runtime"]["inputs"]


def _read_geojson_geometry(path: Path):
    payload = json.loads(path.read_text(encoding="utf-8"))
    if payload.get("type") == "FeatureCollection":
        features = payload.get("features", [])
        if len(features) != 1:
            raise ValueError(f"Expected one field feature in {path}, found {len(features)}")
        feature = features[0]
    elif payload.get("type") == "Feature":
        feature = payload
    else:
        raise ValueError(f"Expected a GeoJSON Feature or FeatureCollection: {path}")
    return shape(feature["geometry"]), feature.get("properties", {})


def _dominant_crop(cdl_path: Path, field_id: str, year: int) -> dict[str, Any]:
    table = pd.read_csv(cdl_path)
    required = {"field_id", "year", "crop_code", "crop_name", "pixel_count", "pct"}
    missing = required - set(table.columns)
    if missing:
        raise ValueError(f"CDL table missing columns: {sorted(missing)}")
    selected = table.loc[
        (table["field_id"].astype(str) == field_id)
        & (pd.to_numeric(table["year"], errors="coerce") == year)
    ].copy()
    if selected.empty:
        raise ValueError(f"No CDL rows for field_id={field_id!r}, year={year}")
    selected["pct"] = pd.to_numeric(selected["pct"], errors="coerce")
    selected["pixel_count"] = pd.to_numeric(selected["pixel_count"], errors="coerce")
    if selected["pct"].isna().any():
        raise ValueError(f"CDL pct contains missing/non-numeric values for {field_id}/{year}")
    selected = selected.sort_values("pct", ascending=False, kind="stable")
    if len(selected) > 1 and math.isclose(
        float(selected.iloc[0]["pct"]), float(selected.iloc[1]["pct"]), abs_tol=1e-12
    ):
        raise ValueError(f"CDL dominant class is tied for {field_id}/{year}")
    row = selected.iloc[0]
    return {
        "name": str(row["crop_name"]),
        "code": int(row["crop_code"]),
        "pixel_count": int(row["pixel_count"]),
        "pct": float(row["pct"]),
    }


def _collect_ndvi(
    runtime_base: Path,
    field_id: str,
    year: int,
    start: date,
    end: date,
    satellite_manifest_path: Path,
    boundary_path: Path,
) -> tuple[pd.DataFrame, dict[str, Any]]:
    manifest = json.loads(satellite_manifest_path.read_text(encoding="utf-8"))
    if str(manifest.get("field_id", "")) != field_id:
        raise ValueError(
            f"Sentinel manifest field_id={manifest.get('field_id')!r} "
            f"does not match source field ID {field_id!r}"
        )
    year_data = next(
        (item for item in manifest.get("years", []) if int(item.get("year", -1)) == year),
        None,
    )
    if year_data is None:
        raise ValueError(f"No Sentinel manifest record for {field_id}/{year}")
    boundary, _ = _read_geojson_geometry(boundary_path)

    rows: list[dict[str, Any]] = []
    quality_notes: list[str] = []
    for scene in year_data.get("scenes", []):
        scene_date = date.fromisoformat(str(scene["scene_date"]))
        if not start <= scene_date <= end:
            continue
        if scene.get("status") != "complete":
            quality_notes.append(f"{scene_date}: manifest status {scene.get('status')!r}")
        ndvi_path = runtime_base / str(scene.get("ndvi_tif", ""))
        if not ndvi_path.is_file():
            quality_notes.append(f"{scene_date}: NDVI file missing: {ndvi_path}")
            continue
        cloud_classes: dict[int, int] = {}
        scl_path_value = scene.get("raw_tiffs", {}).get("scl")
        scl_path = runtime_base / str(scl_path_value) if scl_path_value else None
        with rasterio.open(ndvi_path) as dataset:
            if dataset.count != 1:
                raise ValueError(f"Expected one NDVI band in {ndvi_path}, found {dataset.count}")
            values = dataset.read(1, masked=True)
            valid_mask = ~np.ma.getmaskarray(values) & np.isfinite(values.data)
            field_geometry = transform_geom(
                "OGC:CRS84", dataset.crs, mapping(boundary)
            )
            inside_field = geometry_mask(
                [field_geometry],
                out_shape=values.shape,
                transform=dataset.transform,
                invert=True,
                all_touched=False,
            )
            valid_mask &= inside_field
            total_pixels = int(dataset.width * dataset.height)
            nodata = dataset.nodata
            if scl_path is not None:
                if not scl_path.is_file():
                    quality_notes.append(f"{scene_date}: SCL file missing: {scl_path}")
                else:
                    with rasterio.open(scl_path) as scl_dataset:
                        source = scl_dataset.read(1, masked=True)
                        source_data = np.asarray(source.data, dtype="int16").copy()
                        source_data[np.ma.getmaskarray(source)] = -1
                        scl_data = np.full(values.shape, -1, dtype="int16")
                        reproject(
                            source=source_data,
                            destination=scl_data,
                            src_transform=scl_dataset.transform,
                            src_crs=scl_dataset.crs,
                            src_nodata=-1,
                            dst_transform=dataset.transform,
                            dst_crs=dataset.crs,
                            dst_nodata=-1,
                            resampling=Resampling.nearest,
                        )
                    scl_valid = scl_data != -1
                    for code in SENTINEL_CLOUD_SHADOW_CLASSES:
                        cloud_classes[code] = int(
                            np.count_nonzero(
                                inside_field & scl_valid & (scl_data == code)
                            )
                        )
                    valid_mask &= ~(
                        scl_valid
                        & np.isin(scl_data, tuple(SENTINEL_CLOUD_SHADOW_CLASSES))
                    )
            else:
                quality_notes.append(f"{scene_date}: no SCL path recorded in manifest")
            valid = np.asarray(values.data[valid_mask], dtype="float64")
            if valid.size == 0:
                quality_notes.append(f"{scene_date}: no usable NDVI pixels after quality masks")
                continue
            if np.any((valid < NDVI_MIN) | (valid > NDVI_MAX)):
                raise ValueError(f"NDVI outside [{NDVI_MIN}, {NDVI_MAX}] in {ndvi_path}")
            ndvi_mean = float(np.mean(valid))
            valid_pixels = int(valid.size)
            field_pixel_count = int(np.count_nonzero(inside_field))

        if scl_path is not None and scl_path.is_file():
            # Counts are over the SCL raster; the NDVI mean excludes these classes.
            if not any(cloud_classes.values()):
                quality_notes.append(f"{scene_date}: no cloud/shadow SCL classes detected")

            rows.append(
            {
                "date": pd.Timestamp(scene_date),
                "ndvi_mean": ndvi_mean,
                "ndvi_valid_pixel_count": valid_pixels,
                "ndvi_field_pixel_count": field_pixel_count,
                "ndvi_field_valid_fraction": (
                    float(valid_pixels / field_pixel_count)
                    if field_pixel_count
                    else np.nan
                ),
                "ndvi_raster_pixel_count": total_pixels,
                "ndvi_nodata": str(nodata),
                "scene_cloud_cover_pct": pd.to_numeric(
                    scene.get("cloud_cover"), errors="coerce"
                ),
                "scl_cloud_shadow_pixel_count": sum(cloud_classes.values()),
                "scl_cloud_shadow_classes": ",".join(
                    f"{code}:{count}" for code, count in sorted(cloud_classes.items())
                ),
                "scene_id": str(scene.get("scene_id", "")),
                "ndvi_path": str(ndvi_path),
                "scl_path": str(scl_path_value or ""),
            }
        )
    observations = pd.DataFrame(rows)
    if observations.empty:
        raise ValueError(f"No usable Sentinel NDVI observations for {field_id}/{year}")
    if observations["date"].duplicated().any():
        duplicate_dates = observations.loc[
            observations["date"].duplicated(keep=False), "date"
        ].dt.strftime("%Y-%m-%d").tolist()
        raise ValueError(f"Multiple Sentinel NDVI records on the same date: {duplicate_dates}")
    observations = observations.sort_values("date").reset_index(drop=True)
    report = {
        "manifest_scene_count": int(year_data.get("scene_count", len(year_data.get("scenes", [])))),
        "manifest_coverage_status": str(year_data.get("coverage_status", "unknown")),
        "manifest_missing_months": year_data.get("missing_months", []),
        "usable_observation_count": int(len(observations)),
        "quality_notes": quality_notes,
    }
    return observations, report


def _load_weather(
    weather_path: Path,
    field_id: str,
    boundary_path: Path,
    start: date,
    end: date,
) -> tuple[pd.DataFrame, dict[str, Any]]:
    weather = pd.read_csv(weather_path)
    required = {"field_id", "lat", "lon", "date", *WEATHER_COLUMNS}
    missing = required - set(weather.columns)
    if missing:
        raise ValueError(f"Weather CSV missing required columns: {sorted(missing)}")
    observed_ids = set(weather["field_id"].dropna().astype(str))
    if observed_ids != {field_id}:
        raise ValueError(f"Weather field IDs {sorted(observed_ids)} do not match {field_id!r}")
    weather["date"] = pd.to_datetime(weather["date"], errors="coerce")
    if weather["date"].isna().any():
        raise ValueError("Weather CSV has missing or invalid dates")
    if weather["date"].duplicated().any():
        duplicate_dates = weather.loc[
            weather["date"].duplicated(keep=False), "date"
        ].dt.strftime("%Y-%m-%d").tolist()
        raise ValueError(f"Weather has duplicate dates: {duplicate_dates[:10]}")
    for column in WEATHER_COLUMNS:
        weather[column] = pd.to_numeric(weather[column], errors="coerce")
        weather[column] = weather[column].where(np.isfinite(weather[column]))

    geometry, properties = _read_geojson_geometry(boundary_path)
    coordinates = weather[["lat", "lon"]].drop_duplicates()
    if coordinates.isna().any().any() or len(coordinates) != 1:
        raise ValueError("Weather must have one populated field sample location")
    point = Point(float(coordinates.iloc[0]["lon"]), float(coordinates.iloc[0]["lat"]))
    if not geometry.covers(point):
        raise ValueError(
            f"Weather sample location {point.x:.6f},{point.y:.6f} is outside the field boundary"
        )
    boundary_id = str(properties.get("field_id", ""))
    if boundary_id and boundary_id != field_id:
        raise ValueError(
            f"Boundary field_id={boundary_id!r} does not match source field ID {field_id!r}"
        )

    full_dates = pd.date_range(start, end, freq="D")
    selected = weather.loc[
        weather["date"].between(pd.Timestamp(start), pd.Timestamp(end))
    ].copy()
    selected["weather_record_present"] = True
    indexed = selected.set_index("date").reindex(full_dates)
    indexed.index.name = "date"
    indexed["weather_record_present"] = (
        indexed["weather_record_present"].fillna(False).astype(bool)
    )
    quality = {
        "weather_field_id": sorted(observed_ids),
        "weather_sample_lat": float(coordinates.iloc[0]["lat"]),
        "weather_sample_lon": float(coordinates.iloc[0]["lon"]),
        "weather_location_inside_boundary": True,
        "weather_expected_days": int(len(full_dates)),
        "weather_rows_in_window": int(len(selected)),
        "weather_missing_dates": int(len(full_dates) - selected["date"].nunique()),
        "weather_duplicates": int(selected["date"].duplicated().sum()),
        "weather_missing_values": {
            column: int(indexed[column].isna().sum()) for column in WEATHER_COLUMNS
        },
    }
    return indexed, quality


def _complete_cumulative(values: pd.Series) -> pd.Series:
    """Cumulative values remain unavailable after the first missing input."""
    numeric = pd.to_numeric(values, errors="coerce")
    result: list[float] = []
    total = 0.0
    broken = False
    for value in numeric.to_numpy(dtype="float64"):
        if broken or not np.isfinite(value):
            broken = True
            result.append(np.nan)
        else:
            total += float(value)
            result.append(total)
    return pd.Series(result, index=values.index, dtype="float64")


def compute_gdd(
    tmax: pd.Series, tmin: pd.Series, *, base_temp_c: float, max_temp_c: float
) -> pd.Series:
    high = pd.to_numeric(tmax, errors="coerce").clip(upper=max_temp_c)
    low = pd.to_numeric(tmin, errors="coerce").clip(lower=base_temp_c)
    daily = ((high + low) / 2.0 - base_temp_c).clip(lower=0.0)
    return daily.where(high.notna() & low.notna())


def integrate_ndvi(
    observations: pd.DataFrame, max_gap_days: int
) -> tuple[pd.Series, list[dict[str, Any]], list[dict[str, Any]]]:
    """Return observed-date cumulative trapezoid estimates and accepted segments."""
    cumulative = pd.Series(np.nan, index=observations["date"], dtype="float64")
    if observations.empty:
        return cumulative, [], []
    total = 0.0
    cumulative.iloc[0] = 0.0
    segments: list[dict[str, Any]] = []
    gaps: list[dict[str, Any]] = []
    for index in range(1, len(observations)):
        left = observations.iloc[index - 1]
        right = observations.iloc[index]
        days = int((right["date"] - left["date"]).days)
        if days <= 0:
            raise ValueError("NDVI observation dates must be strictly increasing")
        if days > max_gap_days:
            gaps.append(
                {
                    "start": left["date"],
                    "end": right["date"],
                    "gap_days": days,
                    "reason": "exceeds configured maximum integration gap",
                }
            )
        else:
            area = (float(left["ndvi_mean"]) + float(right["ndvi_mean"])) * 0.5 * days
            total += area
            segments.append(
                {
                    "start": left["date"],
                    "end": right["date"],
                    "start_total": float(cumulative.iloc[index - 1]),
                    "end_total": total,
                    "gap_days": days,
                }
            )
        cumulative.iloc[index] = total
    return cumulative, segments, gaps


def _boolean_runs(
    dates: pd.DatetimeIndex, condition: pd.Series, minimum_days: int
) -> list[tuple[int, int]]:
    flags = condition.fillna(False).to_numpy(dtype=bool)
    runs: list[tuple[int, int]] = []
    index = 0
    while index < len(flags):
        if not flags[index]:
            index += 1
            continue
        end = index
        while (
            end + 1 < len(flags)
            and flags[end + 1]
            and (dates[end + 1] - dates[end]).days == 1
        ):
            end += 1
        if end - index + 1 >= minimum_days:
            runs.append((index, end))
        index = end + 1
    return runs


def _date_span_label(start: pd.Timestamp, end: pd.Timestamp) -> str:
    start_label = start.strftime("%b %-d")
    end_label = end.strftime("%b %-d")
    return start_label if start == end else f"{start_label}–{end_label}"


def _plain_date_phrase(start: pd.Timestamp, end: pd.Timestamp) -> str:
    start_label = start.strftime("%b %-d")
    if start == end:
        return f"on {start_label}"
    return f"from {start_label} to {end.strftime('%b %-d')}"


def _contiguous_date_ranges(
    dates: pd.DatetimeIndex, condition: pd.Series
) -> list[tuple[pd.Timestamp, pd.Timestamp]]:
    ranges: list[tuple[pd.Timestamp, pd.Timestamp]] = []
    for first, last in _boolean_runs(dates, condition.astype(bool), 1):
        ranges.append((pd.Timestamp(dates[first]), pd.Timestamp(dates[last])))
    return ranges


def _shade_missing_ranges(
    ax,
    ranges: list[tuple[pd.Timestamp, pd.Timestamp]],
    *,
    label: str,
    color: str = "#64748b",
) -> None:
    for index, (start, end) in enumerate(ranges):
        ax.axvspan(
            start - pd.Timedelta(hours=12),
            end + pd.Timedelta(hours=12),
            facecolor=color,
            edgecolor=color,
            hatch="//",
            alpha=0.12,
            linewidth=0.0,
            zorder=0,
            label=label if index == 0 else None,
        )


def detect_events(
    daily: pd.DataFrame,
    observations: pd.DataFrame,
    thresholds: dict[str, Any],
    max_ndvi_gap_days: int,
) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    dates = pd.DatetimeIndex(daily.index)

    rain_condition = daily["PRECTOTCORR"] >= float(thresholds["heavy_rain_mm_day"])
    for first, last in _boolean_runs(dates, rain_condition, 1):
        values = daily["PRECTOTCORR"].iloc[first : last + 1]
        events.append(
            {
                "kind": "heavy_rain",
                "start": dates[first],
                "end": dates[last],
                "peak": float(values.max()),
                "total": float(values.sum()),
                "days": int(last - first + 1),
                "value": float(values.sum()),
                "units": "mm total across event days",
                "text": (
                    f"{values.sum():.1f} mm of rain fell "
                    f"{_plain_date_phrase(dates[first], dates[last])}"
                ),
                "panel": "precipitation",
            }
        )

    hot_condition = daily["T2M_MAX"] >= float(thresholds["hot_tmax_c"])
    for first, last in _boolean_runs(
        dates, hot_condition, int(thresholds["hot_min_consecutive_days"])
    ):
        values = daily["T2M_MAX"].iloc[first : last + 1]
        events.append(
            {
                "kind": "hot_spell",
                "start": dates[first],
                "end": dates[last],
                "peak": float(values.max()),
                "days": int(last - first + 1),
                "value": float(values.max()),
                "units": "degC Tmax",
                "text": (
                    f"Daily highs reached {values.max():.1f}°C "
                    f"{_plain_date_phrase(dates[first], dates[last])}"
                ),
                "panel": "temperature",
            }
        )

    cool_condition = daily["T2M"] <= float(thresholds["cool_t2m_c"])
    for first, last in _boolean_runs(
        dates, cool_condition, int(thresholds["cool_min_consecutive_days"])
    ):
        values = daily["T2M"].iloc[first : last + 1]
        events.append(
            {
                "kind": "cool_period",
                "start": dates[first],
                "end": dates[last],
                "peak": float(values.min()),
                "days": int(last - first + 1),
                "value": float(values.mean()),
                "units": "degC mean T2M",
                "text": (
                    f"Average temperature was {values.mean():.1f}°C "
                    f"{_plain_date_phrase(dates[first], dates[last])}"
                ),
                "panel": "temperature",
            }
        )

    for index in range(1, len(observations)):
        previous = observations.iloc[index - 1]
        current = observations.iloc[index]
        gap_days = int((current["date"] - previous["date"]).days)
        if gap_days > max_ndvi_gap_days:
            continue
        delta = float(current["ndvi_mean"] - previous["ndvi_mean"])
        if delta <= -float(thresholds["ndvi_dip_delta"]):
            events.append(
                {
                    "kind": "ndvi_dip",
                    "start": previous["date"],
                    "end": current["date"],
                    "peak": delta,
                    "days": gap_days,
                    "value": delta,
                    "units": "NDVI",
                    "text": (
                        f"Plant-cover reading fell {abs(delta):.2f} "
                        f"between {pd.Timestamp(previous['date']):%b %-d} "
                        f"and {pd.Timestamp(current['date']):%b %-d}"
                    ),
                    "panel": "ndvi",
                }
            )
        rise = float(thresholds["rapid_ndvi_rise_delta"])
        rate = float(thresholds["rapid_ndvi_rise_min_rate_per_day"])
        if delta >= rise and delta / gap_days >= rate:
            events.append(
                {
                    "kind": "ndvi_rapid_increase",
                    "start": previous["date"],
                    "end": current["date"],
                    "peak": delta,
                    "days": gap_days,
                    "value": delta,
                    "units": "NDVI",
                    "text": (
                        f"Plant-cover reading rose {delta:.2f} "
                        f"between {pd.Timestamp(previous['date']):%b %-d} "
                        f"and {pd.Timestamp(current['date']):%b %-d}"
                    ),
                    "panel": "ndvi",
                }
            )
    return events


def spi_events(spi_context: pd.DataFrame, spi_config: dict[str, Any]) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    threshold = float(spi_config["dry_event_threshold"])
    for row in spi_context.itertuples(index=False):
        if float(row.spi_3) > threshold:
            continue
        timestamp = pd.Timestamp(row.date)
        events.append(
            {
                "kind": "spi3_dry",
                "start": timestamp,
                "end": timestamp,
                "peak": float(row.spi_3),
                "precip_3month_mm": float(row.precip_3month_mm),
                "baseline_sample_n": int(row.baseline_sample_n),
                "zero_probability": float(row.zero_probability),
                "value": float(row.spi_3),
                "units": "standard deviations",
                "panel": "precipitation",
                "text": f"Three-month rain was unusually low in {timestamp:%B}",
            }
        )
    return events


def align_daily(
    weather: pd.DataFrame,
    observations: pd.DataFrame,
    *,
    start: date,
    end: date,
    gdd_parameters: dict[str, Any],
    max_ndvi_gap_days: int,
) -> tuple[pd.DataFrame, list[dict[str, Any]], list[dict[str, Any]]]:
    dates = pd.date_range(start, end, freq="D")
    aligned = weather.reindex(dates).copy()
    aligned.index.name = "date"
    aligned["ndvi_mean"] = np.nan
    aligned["ndvi_valid_pixel_count"] = np.nan
    aligned["ndvi_field_pixel_count"] = np.nan
    aligned["ndvi_field_valid_fraction"] = np.nan
    aligned["scene_cloud_cover_pct"] = np.nan
    aligned["scl_cloud_shadow_pixel_count"] = np.nan
    aligned["ndvi_scene_id"] = ""
    aligned["ndvi_path"] = ""
    aligned["weather_record_present"] = weather["weather_record_present"].astype(bool)
    aligned["weather_precip_missing"] = (
        ~aligned["weather_record_present"] | aligned["PRECTOTCORR"].isna()
    )
    aligned["weather_temperature_missing"] = aligned[
        ["T2M", "T2M_MAX", "T2M_MIN"]
    ].isna().any(axis=1)
    aligned["weather_gdd_missing"] = aligned[["T2M_MAX", "T2M_MIN"]].isna().any(axis=1)
    for _, observation in observations.iterrows():
        timestamp = pd.Timestamp(observation["date"])
        if timestamp not in aligned.index:
            continue
        for column in (
            "ndvi_mean",
            "ndvi_valid_pixel_count",
            "ndvi_field_pixel_count",
            "ndvi_field_valid_fraction",
            "scene_cloud_cover_pct",
            "scl_cloud_shadow_pixel_count",
            "scene_id",
            "ndvi_path",
        ):
            target = "ndvi_scene_id" if column == "scene_id" else column
            aligned.loc[timestamp, target] = observation[column]
    aligned["precip_cumulative_mm"] = _complete_cumulative(aligned["PRECTOTCORR"])
    aligned["daily_gdd_c_day"] = compute_gdd(
        aligned["T2M_MAX"],
        aligned["T2M_MIN"],
        base_temp_c=float(gdd_parameters["base_temp_c"]),
        max_temp_c=float(gdd_parameters["max_temp_c"]),
    )
    aligned["gdd_cumulative_c_day"] = _complete_cumulative(aligned["daily_gdd_c_day"])
    ndvi_cumulative, segments, gaps = integrate_ndvi(observations, max_ndvi_gap_days)
    aligned["ndvi_cumulative_ndvi_day"] = np.nan
    for timestamp, value in ndvi_cumulative.items():
        aligned.loc[timestamp, "ndvi_cumulative_ndvi_day"] = value
    return aligned, segments, gaps


def build_panel_captions(
    aligned: pd.DataFrame,
    observations: pd.DataFrame,
    spi_context: pd.DataFrame | None,
    *,
    dry_event_threshold: float = -1.0,
) -> dict[str, str]:
    captions: dict[str, str] = {}
    if observations.empty:
        captions["ndvi"] = "No satellite plant-cover readings available"
    else:
        ordered = observations.sort_values("date")
        peak = ordered.loc[ordered["ndvi_mean"].idxmax()]
        latest = ordered.iloc[-1]
        captions["ndvi"] = (
            f"Plant cover: {peak['ndvi_mean']:.2f} "
            f"{pd.Timestamp(peak['date']):%b %-d} → "
            f"{latest['ndvi_mean']:.2f} {pd.Timestamp(latest['date']):%b %-d}"
        )

    rain = pd.to_numeric(aligned["PRECTOTCORR"], errors="coerce")
    if rain.notna().any():
        peak_rain_date = pd.Timestamp(rain.idxmax())
        rain_caption = f"Daily peak: {float(rain.max()):.1f} mm on {peak_rain_date:%b %-d}"
    else:
        rain_caption = "No daily rain readings available"
    if spi_context is not None and not spi_context.empty:
        driest = spi_context.loc[spi_context["spi_3"].idxmin()]
        if float(driest["spi_3"]) <= dry_event_threshold:
            month = pd.Timestamp(driest["date"]).strftime("%b")
            captions["precipitation"] = (
                f"3-month rain much lower than usual in {month}; "
                f"{rain_caption[0].lower() + rain_caption[1:]}"
            )
        else:
            captions["precipitation"] = rain_caption
    else:
        captions["precipitation"] = rain_caption

    highs = pd.to_numeric(aligned["T2M_MAX"], errors="coerce")
    if highs.notna().any():
        hottest_date = pd.Timestamp(highs.idxmax())
        captions["temperature"] = (
            f"Season high: {float(highs.max()):.1f}°C on {hottest_date:%b %-d}"
        )
    else:
        captions["temperature"] = "No daily temperature readings available"

    cumulative_gdd = pd.to_numeric(aligned["gdd_cumulative_c_day"], errors="coerce")
    valid_gdd = cumulative_gdd.dropna()
    if valid_gdd.empty:
        captions["gdd"] = "Seasonal crop-heat total unavailable"
    else:
        final_date = pd.Timestamp(valid_gdd.index[-1])
        captions["gdd"] = (
            f"Warmth built up: {valid_gdd.iloc[-1]:,.0f} degree-days "
            f"by {final_date:%b %-d}"
        )
    return captions


def _event_priority(event: dict[str, Any]) -> tuple[float, ...]:
    kind = str(event["kind"])
    if kind == "heavy_rain":
        return (float(event.get("total", 0.0)), float(event.get("peak", 0.0)))
    if kind == "hot_spell":
        return (float(event.get("days", 0)), float(event.get("peak", 0.0)))
    if kind == "cool_period":
        return (float(event.get("days", 0)), -float(event.get("peak", 0.0)))
    if kind == "spi3_dry":
        return (-float(event.get("peak", 0.0)),)
    return (abs(float(event.get("peak", 0.0))),)


def _select_panel_callouts(
    panel: str, items: list[dict[str, Any]], limit: int
) -> list[dict[str, Any]]:
    ordered = sorted(items, key=_event_priority, reverse=True)
    preferred_kinds = {
        "ndvi": ("ndvi_dip", "ndvi_rapid_increase"),
        "temperature": ("hot_spell", "cool_period"),
        "precipitation": ("spi3_dry", "heavy_rain"),
    }.get(panel, ())
    selected: list[dict[str, Any]] = []
    for kind in preferred_kinds:
        candidate = next((event for event in ordered if event["kind"] == kind), None)
        if candidate is not None:
            selected.append(candidate)
    for event in ordered:
        if event not in selected and len(selected) < limit:
            selected.append(event)
    return selected[:limit]


def _event_callout(ax, event: dict[str, Any], y: float, index: int) -> None:
    # Use vertically stacked labels at the event date. A blended data/axes
    # transform keeps leaders short and avoids long crossing arrows.
    y_fractions = (0.82, 0.64, 0.46)
    y_fraction = y_fractions[min(index, len(y_fractions) - 1)]
    x_value = mdates.date2num(pd.Timestamp(event["end"]).to_pydatetime())
    x_min, x_max = ax.get_xlim()
    align = "left" if x_value < x_min + 0.55 * (x_max - x_min) else "right"
    ax.annotate(
        event["text"],
        xy=(event["end"], y),
        xytext=(event["end"], y_fraction),
        textcoords=ax.get_xaxis_transform(),
        ha=align,
        va="top",
        fontsize=7.2,
        color="#334155",
        arrowprops={"arrowstyle": "-", "lw": 0.7, "color": "#64748b"},
        bbox={"boxstyle": "round,pad=0.25", "fc": "white", "ec": "#cbd5e1", "alpha": 0.92},
    )


def build_event_summary(
    events: list[dict[str, Any]],
    *,
    field_slug: str,
    year: int,
    annotated_events: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    annotated = {id(event) for event in annotated_events or []}
    serialized: list[dict[str, Any]] = []
    for event in events:
        item = dict(event)
        for key in ("start", "end"):
            item[key] = pd.Timestamp(item[key]).strftime("%Y-%m-%d")
        item["field_year"] = f"{field_slug}_{year}"
        item["supporting_panel"] = item.pop("panel")
        item["callout"] = item.pop("text")
        item["annotation_shown"] = id(event) in annotated
        serialized.append(item)
    return {
        "field_slug": field_slug,
        "year": year,
        "field_year": f"{field_slug}_{year}",
        "events": serialized,
    }


def _write_event_summary(
    path: Path,
    events: list[dict[str, Any]],
    *,
    field_slug: str,
    year: int,
    annotated_events: list[dict[str, Any]] | None = None,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            build_event_summary(
                events,
                field_slug=field_slug,
                year=year,
                annotated_events=annotated_events,
            ),
            indent=2,
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )


def _annotate_events(
    axes: dict[str, Any], events: list[dict[str, Any]], max_callouts: int
) -> None:
    panel_events: dict[str, list[dict[str, Any]]] = {}
    for event in events:
        panel_events.setdefault(str(event["panel"]), []).append(event)
    for items in panel_events.values():
        items.sort(key=_event_priority, reverse=True)
    for panel, ax in axes.items():
        items = panel_events.get(panel, [])
        if not items:
            continue
        selected = _select_panel_callouts(panel, items, max_callouts)
        for index, event in enumerate(selected):
            annotation_ax = getattr(ax, "_event_axis", ax)
            if panel == "ndvi":
                matches = ax._ndvi_raw.loc[ax._ndvi_raw.index == event["end"], "ndvi_mean"]
                y = float(matches.iloc[0]) if not matches.empty else 0.0
            elif panel == "precipitation" and event["kind"] == "spi3_dry":
                ax.text(
                    0.96,
                    0.97 - 0.12 * index,
                    event["text"],
                    transform=ax.transAxes,
                    ha="right",
                    va="top",
                    fontsize=7.2,
                    color="#7f1d1d",
                    bbox={"boxstyle": "round,pad=0.25", "fc": "#fef2f2", "ec": "#fca5a5"},
                )
                continue
            elif panel == "precipitation":
                values = ax._daily.loc[event["start"] : event["end"], "PRECTOTCORR"]
                y = float(values.max()) if not values.empty else 0.0
            elif panel == "temperature":
                if event["kind"] == "hot_spell":
                    values = ax._daily.loc[event["start"] : event["end"], "T2M_MAX"]
                    y = float(values.max()) if not values.empty else 0.0
                else:
                    values = ax._daily.loc[event["start"] : event["end"], "T2M"]
                    y = float(values.min()) if not values.empty else 0.0
            else:
                y = 0.0
            _event_callout(annotation_ax, event, y, index)
        if len(items) > len(selected):
            ax.text(
                0.99,
                0.08,
                f"{len(items) - len(selected)} more periods in event summary",
                transform=ax.transAxes,
                ha="right",
                va="top",
                fontsize=7,
                color="#64748b",
            )


def render_dashboard(
    aligned: pd.DataFrame,
    observations: pd.DataFrame,
    segments: list[dict[str, Any]],
    events: list[dict[str, Any]],
    *,
    field_slug: str,
    year: int,
    crop: dict[str, Any],
    window_start: date,
    window_end: date,
    gdd_parameters: dict[str, Any],
    ndvi_max_gap_days: int,
    excluded_ndvi_gaps: list[dict[str, Any]],
    event_thresholds: dict[str, Any],
    max_callouts: int,
    spi_context: pd.DataFrame | None,
    spi_config: dict[str, Any],
    output_path: Path,
) -> None:
    fig, raw_axes = plt.subplots(
        4, 1, figsize=(13, 11), sharex=True, gridspec_kw={"height_ratios": [1.1, 1, 1, 1]}
    )
    fig.patch.set_facecolor("#f8fafc")
    axes = dict(zip(("ndvi", "precipitation", "temperature", "gdd"), raw_axes))
    captions = build_panel_captions(
        aligned,
        observations,
        spi_context,
        dry_event_threshold=float(spi_config.get("dry_event_threshold", -1.0)),
    )
    for ax in raw_axes:
        ax.set_facecolor("white")
        ax.grid(True, axis="y", alpha=0.22)
        ax.set_xlim(pd.Timestamp(window_start), pd.Timestamp(window_end))

    ndvi_ax = axes["ndvi"]
    ndvi_ax._ndvi_raw = observations.set_index("date")
    ndvi_ax._daily = aligned
    ndvi_cumulative_ax = ndvi_ax
    ndvi_raw_ax = ndvi_ax.twinx()
    ndvi_ax._event_axis = ndvi_raw_ax
    ndvi_raw_ax.set_xlim(pd.Timestamp(window_start), pd.Timestamp(window_end))
    ndvi_gap_ranges = [
        (pd.Timestamp(gap["start"]), pd.Timestamp(gap["end"]))
        for gap in excluded_ndvi_gaps
    ]
    _shade_missing_ranges(
        ndvi_cumulative_ax,
        [
            (start + pd.Timedelta(days=1), end - pd.Timedelta(days=1))
            for start, end in ndvi_gap_ranges
            if end - start > pd.Timedelta(days=1)
        ],
        label=f"Plant-cover total not estimated across gaps >{ndvi_max_gap_days} days",
        color="#b45309",
    )
    for segment in segments:
        ndvi_cumulative_ax.plot(
            [segment["start"], segment["end"]],
            [segment["start_total"], segment["end_total"]],
            color="#166534",
            lw=2.0,
        )
        ndvi_cumulative_ax.fill_between(
            [segment["start"], segment["end"]],
            [segment["start_total"], segment["end_total"]],
            color="#86efac",
            alpha=0.2,
        )
    ndvi_cumulative_ax.scatter(
        aligned.index,
        aligned["ndvi_cumulative_ndvi_day"],
        s=18,
        color="#166534",
        zorder=3,
        label="Accumulated plant-cover readings (estimated between images)",
    )
    observed = observations.set_index("date")
    ndvi_raw_ax.plot(
        observed.index,
        observed["ndvi_mean"],
        marker="o",
        ms=4,
        linestyle="None",
        color="#2563eb",
        label="Satellite plant-cover reading",
    )
    for left, right in zip(observations.to_dict("records"), observations.iloc[1:].to_dict("records")):
        gap = (right["date"] - left["date"]).days
        if gap <= ndvi_max_gap_days:
            ndvi_raw_ax.plot(
                [left["date"], right["date"]],
                [left["ndvi_mean"], right["ndvi_mean"]],
                color="#2563eb",
                alpha=0.55,
                lw=0.9,
            )
    ndvi_cumulative_ax.set_ylabel("Accumulated plant-cover reading\n(estimated)", color="#166534")
    ndvi_raw_ax.set_ylabel("Satellite plant-cover reading", color="#2563eb")
    ndvi_cumulative_ax.set_title("Satellite plant cover", loc="left", fontsize=10, fontweight="bold")
    ndvi_cumulative_ax.set_title(captions["ndvi"], loc="right", x=0.97, fontsize=7.5, color="#334155")
    lines1, labels1 = ndvi_cumulative_ax.get_legend_handles_labels()
    lines2, labels2 = ndvi_raw_ax.get_legend_handles_labels()
    ndvi_cumulative_ax.legend(lines1 + lines2, labels1 + labels2, loc="upper left", fontsize=7)

    precip_ax = axes["precipitation"]
    precip_ax._daily = aligned
    precip_ax.bar(
        aligned.index,
        aligned["PRECTOTCORR"],
        width=0.85,
        color="#60a5fa",
        alpha=0.8,
        label="Daily rain",
    )
    rain_threshold = float(event_thresholds["heavy_rain_mm_day"])
    precip_ax.axhline(
        rain_threshold,
        color="#b91c1c",
        ls=":",
        lw=1,
        label=f"Heavy-rain guide ({rain_threshold:g} mm/day)",
    )
    precip_ax.set_ylabel("Daily rain (mm)")
    precip_ax.set_title("Precipitation", loc="left", fontsize=10, fontweight="bold")
    precip_ax.set_title(captions["precipitation"], loc="right", x=0.97, fontsize=7.5, color="#334155")
    if spi_context is not None:
        spi_legend_added = False
        for spi_row in spi_context.itertuples(index=False):
            if float(spi_row.spi_3) <= float(spi_config["dry_event_threshold"]):
                precip_ax.axvline(
                    pd.Timestamp(spi_row.date),
                    color="#991b1b",
                    ls="--",
                    lw=0.9,
                    alpha=0.7,
                    label=(
                        "3-month rainfall much lower than usual (1991–2020)"
                        if not spi_legend_added
                        else "_nolegend_"
                    ),
                )
                spi_legend_added = True
    precip_cumulative_ax = precip_ax.twinx()
    precip_cumulative_ax.set_xlim(pd.Timestamp(window_start), pd.Timestamp(window_end))
    precip_gaps = _contiguous_date_ranges(
        pd.DatetimeIndex(aligned.index), aligned["weather_precip_missing"]
    )
    _shade_missing_ranges(
        precip_ax,
        precip_gaps,
        label="Missing daily precipitation; cumulative stops",
    )
    precip_cumulative_ax.plot(
        aligned.index,
        aligned["precip_cumulative_mm"],
        color="#1d4ed8",
        lw=1.8,
        label="Rain total to date",
    )
    precip_cumulative_ax.set_ylabel("Cumulative precipitation (mm)")
    p1, l1 = precip_ax.get_legend_handles_labels()
    p2, l2 = precip_cumulative_ax.get_legend_handles_labels()
    precip_ax.legend(p1 + p2, l1 + l2, loc="upper left", fontsize=7, ncol=2)

    temp_ax = axes["temperature"]
    temp_ax._daily = aligned
    temperature_gaps = _contiguous_date_ranges(
        pd.DatetimeIndex(aligned.index), aligned["weather_temperature_missing"]
    )
    _shade_missing_ranges(
        temp_ax,
        temperature_gaps,
        label="Missing daily temperature readings",
    )
    temp_ax.fill_between(
        aligned.index,
        aligned["T2M_MIN"].to_numpy(dtype="float64"),
        aligned["T2M_MAX"].to_numpy(dtype="float64"),
        color="#fca5a5",
        alpha=0.28,
        label="Daily high–low range",
    )
    temp_ax.plot(aligned.index, aligned["T2M"], color="#0f766e", lw=1.3, label="Daily average")
    temp_ax.plot(aligned.index, aligned["T2M_MAX"], color="#dc2626", lw=0.7, alpha=0.65, label="Daily high")
    temp_ax.plot(aligned.index, aligned["T2M_MIN"], color="#2563eb", lw=0.7, alpha=0.65, label="Daily low")
    hot_threshold = float(event_thresholds["hot_tmax_c"])
    cool_threshold = float(event_thresholds["cool_t2m_c"])
    temp_ax.axhline(
        hot_threshold,
        color="#b91c1c",
        ls=":",
        lw=1,
        label=f"Hot-day guide (daily high {hot_threshold:g}°C)",
    )
    temp_ax.axhline(
        cool_threshold,
        color="#475569",
        ls="--",
        lw=0.8,
        label=f"Cool-period guide (daily average {cool_threshold:g}°C)",
    )
    temp_ax.set_ylabel("Temperature (°C)")
    temp_ax.set_title("Temperature and extremes", loc="left", fontsize=10, fontweight="bold")
    temp_ax.set_title(captions["temperature"], loc="right", x=0.97, fontsize=7.5, color="#334155")
    temperature_handles, temperature_labels = temp_ax.get_legend_handles_labels()
    temp_ax.legend(temperature_handles, temperature_labels, loc="upper left", fontsize=7, ncol=3)

    gdd_ax = axes["gdd"]
    gdd_ax._daily = aligned
    gdd_gaps = _contiguous_date_ranges(
        pd.DatetimeIndex(aligned.index), aligned["weather_gdd_missing"]
    )
    _shade_missing_ranges(
        gdd_ax,
        gdd_gaps,
        label="Missing temperatures; heat total stops",
    )
    gdd_ax.plot(
        aligned.index,
        aligned["gdd_cumulative_c_day"],
        color="#a16207",
        lw=2.0,
        label=(
            f"Accumulated warmth (base {gdd_parameters['base_temp_c']}°C, "
            f"high capped at {gdd_parameters['max_temp_c']}°C)"
        ),
    )
    gdd_ax.set_ylabel("Accumulated warmth (degree-days)")
    gdd_ax.set_title("Seasonal warmth for crop growth", loc="left", fontsize=10, fontweight="bold")
    gdd_ax.set_title(captions["gdd"], loc="right", x=0.97, fontsize=7.5, color="#334155")
    gdd_handles, gdd_labels = gdd_ax.get_legend_handles_labels()
    gdd_ax.legend(gdd_handles, gdd_labels, loc="upper left", fontsize=7)

    _annotate_events(axes, events, max_callouts)
    fig.suptitle(
        f"{field_slug} · {year} · CDL {crop['name']} (code {crop['code']})",
        x=0.07,
        y=0.99,
        ha="left",
        fontsize=15,
        fontweight="bold",
        color="#0f172a",
    )
    observation_gaps = observations["date"].sort_values().diff().dt.days.dropna()
    maximum_observation_gap = (
        int(observation_gaps.max()) if not observation_gaps.empty else 0
    )
    fig.text(
        0.07,
        0.966,
        (
            f"{window_start:%b %-d}–{window_end:%b %-d} | "
            f"{len(observations)} satellite images; largest gap "
            f"{maximum_observation_gap} days; plant-cover total starts "
            f"{observations['date'].iloc[0]:%b %-d}; no daily readings estimated"
        ),
        ha="left",
        fontsize=8.5,
        color="#475569",
    )
    axes["gdd"].xaxis.set_major_locator(mdates.MonthLocator())
    axes["gdd"].xaxis.set_major_formatter(mdates.DateFormatter("%b"))
    axes["gdd"].set_xlabel("Date")
    fig.tight_layout(rect=(0.04, 0.02, 0.98, 0.955), h_pad=1.0)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(output_path, dpi=180, bbox_inches="tight", facecolor=fig.get_facecolor())
    plt.close(fig)


def _write_aligned_csv(
    path: Path,
    aligned: pd.DataFrame,
    events: list[dict[str, Any]],
    quality_notes: list[str],
    *,
    field_slug: str,
    year: int,
    crop: dict[str, Any],
) -> None:
    output = aligned.copy()
    output.insert(0, "date", output.index.strftime("%Y-%m-%d"))
    output.insert(1, "field_slug", field_slug)
    output.insert(2, "year", year)
    output.insert(3, "cdl_crop_name", crop["name"])
    output.insert(4, "cdl_crop_code", crop["code"])
    output.insert(5, "cdl_dominant_share_pct", crop["pct"])
    event_lookup: dict[str, list[dict[str, Any]]] = {}
    for event in events:
        event_lookup.setdefault(
            pd.Timestamp(event["start"]).strftime("%Y-%m-%d"), []
        ).append(
            {
                key: (
                    pd.Timestamp(value).strftime("%Y-%m-%d")
                    if key in {"start", "end"}
                    else value
                )
                for key, value in event.items()
            }
        )
    output["event_callouts_starting_today"] = [
        " | ".join(
            str(event["text"])
            for event in event_lookup.get(
                pd.Timestamp(value).strftime("%Y-%m-%d"), []
            )
        )
        for value in aligned.index
    ]
    output["event_records_starting_today"] = [
        json.dumps(
            event_lookup.get(pd.Timestamp(value).strftime("%Y-%m-%d"), []),
            ensure_ascii=False,
        )
        for value in aligned.index
    ]
    output["quality_notes"] = ""
    if quality_notes:
        output.loc[output.index[0], "quality_notes"] = " | ".join(quality_notes)
    output.to_csv(path, index=False, na_rep="")


def run_year(
    config: dict[str, Any],
    *,
    runtime_base: Path,
    year: int,
    output_dir: Path,
) -> tuple[Path, Path]:
    selection = config["selection"]
    inputs = config["runtime"]["inputs"]
    analysis = config["analysis"]
    field_slug = str(selection["field_slug"])
    field_id = str(selection["source_record_field_id"])
    start = parse_month_day(selection["seasonal_window"]["start"], year)
    end = parse_month_day(selection["seasonal_window"]["end"], year)
    concrete = {
        name: runtime_base / str(relative).format(year=year)
        for name, relative in inputs.items()
    }
    for key in ("field_metadata", "field_boundary", "cdl_composition_table", "weather_csv"):
        if not concrete[key].is_file():
            raise FileNotFoundError(f"Missing {key}: {concrete[key]}")

    metadata = json.loads(concrete["field_metadata"].read_text(encoding="utf-8"))
    if str(metadata.get("field_slug")) != field_slug:
        raise ValueError(f"field.json slug {metadata.get('field_slug')!r} != {field_slug!r}")
    crop = _dominant_crop(concrete["cdl_composition_table"], field_id, year)
    gdd_parameters = analysis["gdd_by_crop"].get(crop["name"].lower())
    if not gdd_parameters:
        raise ValueError(f"No GDD parameters configured for CDL crop {crop['name']!r}")
    manifest_path = (
        runtime_base
        / "growers"
        / str(selection["grower_slug"])
        / "farms"
        / str(selection["farm_slug"])
        / "fields"
        / field_slug
        / "satellite"
        / "sentinel"
        / "manifest.json"
    )
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Missing Sentinel manifest: {manifest_path}")
    observations, satellite_quality = _collect_ndvi(
        runtime_base,
        field_id,
        year,
        start,
        end,
        manifest_path,
        concrete["field_boundary"],
    )
    weather, weather_quality = _load_weather(
        concrete["weather_csv"],
        field_id,
        concrete["field_boundary"],
        start,
        end,
    )
    aligned, segments, excluded_ndvi_gaps = align_daily(
        weather,
        observations,
        start=start,
        end=end,
        gdd_parameters=gdd_parameters,
        max_ndvi_gap_days=int(analysis["ndvi"]["max_gap_days"]),
    )
    events = detect_events(
        aligned,
        observations,
        analysis["events"],
        int(analysis["ndvi"]["max_gap_days"]),
    )
    spi_config = analysis.get("spi", {})
    spi_context: pd.DataFrame | None = None
    spi_unavailable: str | None = None
    if spi_config.get("enabled", False):
        spi_path = runtime_base / str(config["runtime"]["spi_history_csv"])
        try:
            spi_history, _ = load_spi_history(
                spi_path,
                field_id=field_id,
                latitude=float(weather_quality["weather_sample_lat"]),
                longitude=float(weather_quality["weather_sample_lon"]),
                spi_config=spi_config,
            )
            spi_context = calculate_spi3(
                spi_history,
                target_year=year,
                baseline_start_year=int(spi_config["baseline_start_year"]),
                baseline_end_year=int(spi_config["baseline_end_year"]),
                season_start_month=int(start.month),
                season_end_month=int(end.month),
                minimum_baseline_samples=int(spi_config["minimum_baseline_samples_per_month"]),
            )
            events.extend(spi_events(spi_context, spi_config))
        except (FileNotFoundError, ValueError, OSError, KeyError) as exc:
            spi_unavailable = str(exc)
    quality_notes = list(satellite_quality["quality_notes"])
    if spi_unavailable:
        quality_notes.append(f"SPI-3 unavailable: {spi_unavailable}")
    if weather_quality["weather_missing_dates"]:
        quality_notes.append(
            f"{weather_quality['weather_missing_dates']} weather dates missing; cumulative weather metrics stop at first missing input"
        )
    for column, count in weather_quality["weather_missing_values"].items():
        if count:
            quality_notes.append(f"{count} missing {column} values")
    for gap in excluded_ndvi_gaps:
        quality_notes.append(
            f"NDVI integration excluded {gap['gap_days']}-day gap "
            f"({gap['start']:%Y-%m-%d} to {gap['end']:%Y-%m-%d})"
        )

    basename = f"{field_slug}_{year}"
    png_path = output_dir / f"{basename}_seasonal_dashboard.png"
    csv_path = output_dir / f"{basename}_aligned.csv"
    summary_path = output_dir / f"{basename}_event_summary.json"
    render_dashboard(
        aligned,
        observations,
        segments,
        events,
        field_slug=field_slug,
        year=year,
        crop=crop,
        window_start=start,
        window_end=end,
        gdd_parameters=gdd_parameters,
        ndvi_max_gap_days=int(analysis["ndvi"]["max_gap_days"]),
        excluded_ndvi_gaps=excluded_ndvi_gaps,
        event_thresholds=analysis["events"],
        max_callouts=int(analysis["events"]["max_callouts_per_panel"]),
        spi_context=spi_context,
        spi_config=spi_config,
        output_path=png_path,
    )
    _write_aligned_csv(
        csv_path,
        aligned,
        events,
        quality_notes,
        field_slug=field_slug,
        year=year,
        crop=crop,
    )
    annotated_events = [
        event
        for panel in ("ndvi", "precipitation", "temperature", "gdd")
        for event in _select_panel_callouts(
            panel,
            [item for item in events if item["panel"] == panel],
            int(analysis["events"]["max_callouts_per_panel"]),
        )
    ]
    _write_event_summary(
        summary_path,
        events,
        field_slug=field_slug,
        year=year,
        annotated_events=annotated_events,
    )
    print(
        f"{png_path}\n"
        f"  crop={crop['name']} ({crop['code']}) {crop['pct']:.2f}% "
        f"NDVI observations={satellite_quality['usable_observation_count']} "
        f"weather dates={weather_quality['weather_expected_days'] - weather_quality['weather_missing_dates']}/"
        f"{weather_quality['weather_expected_days']} events={len(events)} "
        f"manifest_coverage={satellite_quality['manifest_coverage_status']}"
    )
    if quality_notes:
        for note in quality_notes:
            print(f"  note: {note}")
    return png_path, csv_path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument(
        "--data-root",
        type=Path,
        default=Path(os.environ["DATA_PIPELINE_DATA_ROOT"])
        if os.environ.get("DATA_PIPELINE_DATA_ROOT")
        else None,
        help="DATA_PIPELINE_DATA_ROOT parent directory (not the data-pipeline child)",
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--year", type=int, help="one year (defaults to configured prototype year)")
    group.add_argument(
        "--all-supported-years",
        action="store_true",
        help="render each configured year with matching inputs",
    )
    args = parser.parse_args()
    if args.data_root is None:
        parser.error("--data-root or DATA_PIPELINE_DATA_ROOT is required")
    config = load_config(args.config)
    data_root = args.data_root.expanduser().resolve()
    runtime_base, _ = resolve_runtime_paths(config, data_root)
    output_dir = runtime_base / config["runtime"]["output_dir"]
    if not output_dir.resolve().is_relative_to(runtime_base.resolve()):
        raise ValueError(f"Output directory must remain under runtime root: {output_dir}")

    supported = [int(year) for year in config["selection"]["supported_years"]]
    if args.all_supported_years:
        years = supported
    else:
        year = (
            int(args.year)
            if args.year is not None
            else int(config["selection"]["prototype_year"])
        )
        if year not in supported:
            parser.error(f"Year {year} is not configured as supported; available: {supported}")
        years = [year]
    failures: list[str] = []
    for year in years:
        try:
            run_year(config, runtime_base=runtime_base, year=year, output_dir=output_dir)
        except (FileNotFoundError, ValueError, KeyError, OSError) as exc:
            failures.append(f"{year}: {exc}")
            print(f"ERROR {year}: {exc}")
    if failures:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
