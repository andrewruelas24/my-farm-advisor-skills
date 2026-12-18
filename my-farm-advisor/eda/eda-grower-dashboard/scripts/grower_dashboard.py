#!/usr/bin/env python3
"""Read-only, interactive grower dashboard backed by canonical runtime assets."""

from __future__ import annotations

import argparse
import base64
import io
import json
import math
import os
import re
import sys
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import plotly.graph_objects as go
import dash_leaflet as dl
from dash import Dash, Input, Output, State, ctx, dcc, html, no_update
from PIL import Image
from plotly.subplots import make_subplots
from pyproj import Geod, Transformer
from rasterio.enums import Resampling
from rasterio.mask import mask as raster_mask
from rasterio.warp import reproject, transform_bounds
from shapely.geometry import Point, mapping, shape
from shapely.ops import transform as transform_geometry


ACRES_PER_SQUARE_METRE = 1 / 4046.8564224
AREA_TOLERANCE = 0.05
MIN_NDVI_SCENES = 3
SEASON_START_MONTH = 4
SEASON_END_MONTH = 10
PLOTLY_CONFIG = {"displaylogo": False, "responsive": True}
COLORS = {
    "ink": "#18352f",
    "green": "#2f855a",
    "green_light": "#c6f6d5",
    "corn": "#d97706",
    "soy": "#15803d",
    "other": "#64748b",
    "missing": "#cbd5e1",
    "wet": "#dc2626",
    "terrain": "#7c3aed",
    "paper": "#f8faf9",
}


class DataQualityError(RuntimeError):
    """Raised when required runtime inputs are absent or unusable."""


@dataclass
class FarmData:
    farm_path: Path
    grower: str
    farm: str
    fields: list[str]
    boundaries: dict[str, dict[str, Any]]
    acreage_by_field: dict[str, float]
    acreage_valid: bool
    soil_map_features: list[dict[str, Any]]
    soil_map_fields: set[str]
    rotation: pd.DataFrame
    weather: pd.DataFrame
    soil: pd.DataFrame
    full_ssurgo: pd.DataFrame
    dem: pd.DataFrame
    soil_source_fields: set[str]
    ndvi_fields: set[str]
    ndvi_sensor: str | None
    ndvi_year: int | None
    ndvi_scene_date: date | None
    ndvi_summary: pd.DataFrame
    ndvi_overlays: dict[str, dict[str, Any]]
    warnings: list[str] = field(default_factory=list)

    @property
    def wet_fields(self) -> list[str]:
        verified = _verified_drainage_by_field(self)
        return sorted(
            field_id
            for field_id, evidence in verified.items()
            if "poorly drained" in evidence["drainage_class"].lower()
        )

    def coverage(self) -> dict[str, int]:
        rotation_ids = set(self.rotation.get("field_id", pd.Series(dtype=str)).map(normalize_id))
        weather_ids = (
            set(self.weather.get("field_id", pd.Series(dtype=str)).map(normalize_id))
            if not self.weather.empty
            else set()
        )
        soil_summary_ids = set(_soil_summary_by_field(self))
        terrain_ids = set(_terrain_by_field(self))
        return {
            "fields": len(self.fields),
            "rotation": len(rotation_ids & set(self.fields)),
            "weather": len(weather_ids & set(self.fields)),
            "ndvi": len(self.ndvi_fields & set(self.fields)),
            "ndvi_overlay": len(set(self.ndvi_overlays) & set(self.fields)),
            "soil_map": len(self.soil_map_fields & set(self.fields)),
            "soil_source": len(self.soil_source_fields & set(self.fields)),
            "soil_summary": len(soil_summary_ids & set(self.fields)),
            "drainage_verified": len(set(_verified_drainage_by_field(self)) & set(self.fields)),
            "terrain": len(terrain_ids & set(self.fields)),
        }


def normalize_id(value: Any) -> str:
    return str(value or "").strip().lower().replace("_", "-")


def field_display_name(data: FarmData, field_id: str) -> str:
    """Return a stable, friendly field label without changing canonical IDs."""
    try:
        index = data.fields.index(field_id) + 1
    except ValueError:
        return field_id
    return f"Field {index}"


def _terrain_conditioning_label(value: Any) -> str:
    if value is None or pd.isna(value):
        return "Not reported"
    status = str(value).strip().lower()
    if status in ("", "nan", "none"):
        return "Not reported"
    if status == "complete":
        return "Complete"
    if status == "skipped_backend_unavailable":
        return "Terrain conditioning unavailable"
    return status.replace("_", " ").capitalize()


def _first_csv(folder: Path, pattern: str, required: bool = False) -> Path | None:
    matches = sorted(folder.glob(pattern))
    if not matches:
        if required:
            raise DataQualityError(f"Required file matching {pattern!r} not found in {folder}")
        return None
    if len(matches) > 1:
        raise DataQualityError(f"Expected one file matching {pattern!r} in {folder}; found {len(matches)}")
    return matches[0]


def _read_csv(path: Path | None) -> pd.DataFrame:
    if path is None:
        return pd.DataFrame()
    try:
        return pd.read_csv(path)
    except (OSError, pd.errors.ParserError, UnicodeDecodeError) as exc:
        raise DataQualityError(f"Could not read {path}: {exc}") from exc


def _id_column(frame: pd.DataFrame, name: str = "field_id") -> pd.DataFrame:
    if not frame.empty and name in frame:
        frame = frame.copy()
        frame[name] = frame[name].map(normalize_id)
    return frame


def _load_geojson(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise DataQualityError(f"Could not read GeoJSON {path}: {exc}") from exc
    if data.get("type") != "FeatureCollection" or not isinstance(data.get("features"), list):
        raise DataQualityError(f"Expected a GeoJSON FeatureCollection in {path}")
    return data


def _boundary_assets(
    farm_path: Path, inventory_fields: list[str]
) -> tuple[dict[str, dict[str, Any]], dict[str, float], bool, list[str]]:
    path = farm_path / "boundary" / "field_boundaries.geojson"
    data = _load_geojson(path)
    warnings: list[str] = []
    boundaries: dict[str, dict[str, Any]] = {}
    acres: dict[str, float] = {}
    geod = Geod(ellps="WGS84")

    for feature in data["features"]:
        properties = feature.get("properties") or {}
        field_id = normalize_id(properties.get("field_id"))
        geometry_data = feature.get("geometry")
        if not field_id or not geometry_data:
            warnings.append("A farm boundary feature is missing its field ID or geometry.")
            continue
        try:
            geometry = shape(geometry_data)
            if geometry.is_empty or not geometry.is_valid:
                raise ValueError("empty or invalid geometry")
            min_x, min_y, max_x, max_y = geometry.bounds
            if min_x < -180 or max_x > 180 or min_y < -90 or max_y > 90:
                raise ValueError("coordinates are not valid longitude/latitude")
            area_m2 = abs(geod.geometry_area_perimeter(geometry)[0])
            computed_acres = area_m2 * ACRES_PER_SQUARE_METRE
            reported_acres = float(properties.get("area_acres"))
            if not math.isfinite(computed_acres) or computed_acres <= 0:
                raise ValueError("computed area is not positive and finite")
            if not math.isfinite(reported_acres) or reported_acres <= 0:
                raise ValueError("reported acreage is not positive and finite")
            if abs(computed_acres - reported_acres) / reported_acres > AREA_TOLERANCE:
                raise ValueError("computed area differs from reported acreage by over 5%")
            boundaries[field_id] = feature
            acres[field_id] = computed_acres
        except (TypeError, ValueError, OverflowError) as exc:
            warnings.append(f"{field_id}: boundary area not accepted ({exc}).")

    missing = sorted(set(inventory_fields) - set(boundaries))
    if missing:
        warnings.append("No valid matching boundary/area for: " + ", ".join(missing))
    # Farm acreage is shown only when every inventory field has a validated area.
    acreage_valid = len(inventory_fields) > 0 and set(inventory_fields) <= set(acres)
    return boundaries, acres, acreage_valid, warnings


def _soil_map_assets(
    farm_path: Path, fields: list[str], warnings: list[str]
) -> tuple[list[dict[str, Any]], set[str]]:
    features: list[dict[str, Any]] = []
    mapped_fields: set[str] = set()
    for field_id in fields:
        path = farm_path / "fields" / field_id / "soil" / "ssurgo_soil_types.geojson"
        if not path.is_file():
            continue
        try:
            collection = _load_geojson(path)
        except DataQualityError as exc:
            warnings.append(f"{field_id}: soil-map overlay unavailable ({exc}).")
            continue
        for feature in collection["features"]:
            if not feature.get("geometry"):
                continue
            properties = dict(feature.get("properties") or {})
            properties["field_id"] = field_id
            features.append(
                {"type": "Feature", "geometry": feature["geometry"], "properties": properties}
            )
            mapped_fields.add(field_id)
    return features, mapped_fields


def _load_weather(farm_path: Path, fields: list[str], warnings: list[str]) -> pd.DataFrame:
    table_path = _first_csv(farm_path / "derived" / "tables", "*weather_2021_2025.csv")
    frame = _read_csv(table_path)
    if frame.empty:
        pieces = []
        for field_id in fields:
            p = farm_path / "fields" / field_id / "weather" / "daily_weather.csv"
            if p.exists():
                piece = _read_csv(p)
                if not piece.empty:
                    pieces.append(piece)
        if pieces:
            frame = pd.concat(pieces, ignore_index=True)
    frame = _id_column(frame)
    if not frame.empty:
        if not {"field_id", "date"}.issubset(frame.columns):
            warnings.append("Weather table lacks field_id or date; weather charts are unavailable.")
            return pd.DataFrame()
        frame["date"] = pd.to_datetime(frame["date"], errors="coerce")
        for column in ("PRECTOTCORR", "T2M", "T2M_MIN", "T2M_MAX", "lat", "lon"):
            if column in frame:
                frame[column] = pd.to_numeric(frame[column], errors="coerce")
        frame = frame.dropna(subset=["field_id", "date"])
    return frame


def _ndvi_inventory(farm_path: Path, fields: list[str]) -> tuple[set[str], str | None, int | None]:
    assets: dict[str, dict[str, set[int]]] = {}
    for field_id in fields:
        field_path = farm_path / "fields" / field_id / "satellite"
        for sensor in ("landsat", "sentinel"):
            sensor_path = field_path / sensor
            for path in sensor_path.glob("*/*/*_ndvi.tif") if sensor_path.exists() else ():
                year_match = re.search(r"/(20\d{2})/", path.as_posix())
                if year_match:
                    assets.setdefault(field_id, {}).setdefault(sensor, set()).add(int(year_match.group(1)))
    ndvi_fields = set(assets)
    if not assets:
        return ndvi_fields, None, None

    # Select the sensor/year covering the largest field group. Prefer Landsat,
    # then the most recent year, when candidates cover the same number of fields.
    candidates: list[tuple[int, int, int, str]] = []
    for sensor_rank, sensor in enumerate(("landsat", "sentinel")):
        years = set().union(*(assets.get(field_id, {}).get(sensor, set()) for field_id in fields))
        for year in years:
            matching = sum(year in assets.get(field_id, {}).get(sensor, set()) for field_id in fields)
            if matching >= 2:
                candidates.append((matching, year, -sensor_rank, sensor))
    if candidates:
        matching, year, _, sensor = max(candidates)
        return ndvi_fields, sensor, year
    return ndvi_fields, None, None


def _scene_date(path: Path) -> date | None:
    match = re.search(r"(20\d{2})(\d{2})(\d{2})", path.name)
    if not match:
        return None
    try:
        return date(*(int(v) for v in match.groups()))
    except ValueError:
        return None


def _cloud_mask_for_scene(
    ndvi_path: Path, sensor: str, shape_out: tuple[int, int], transform_out: Any, crs_out: Any
) -> np.ndarray | None:
    suffix = "_ndvi.tif"
    if not ndvi_path.name.endswith(suffix):
        return None
    qa_name = (
        ndvi_path.name[: -len(suffix)] + ("_qa_pixel.tif" if sensor == "landsat" else "_scl.tif")
    )
    qa_path = ndvi_path.with_name(qa_name)
    if not qa_path.exists():
        return None
    import rasterio

    destination = np.zeros(shape_out, dtype=np.int32)
    with rasterio.open(qa_path) as qa:
        reproject(
            source=rasterio.band(qa, 1),
            destination=destination,
            src_transform=qa.transform,
            src_crs=qa.crs,
            src_nodata=qa.nodata,
            dst_transform=transform_out,
            dst_crs=crs_out,
            dst_nodata=0,
            resampling=Resampling.nearest,
        )
    if sensor == "sentinel":
        return np.isin(destination, (3, 8, 9, 10, 11))
    # Landsat Collection 2 QA_PIXEL bits: fill, dilated cloud, cirrus, cloud,
    # cloud shadow, and snow. Water is intentionally retained.
    bad_bits = sum(1 << bit for bit in (0, 1, 2, 3, 4, 5))
    return (destination & bad_bits) != 0


def _ndvi_mean_for_field(path: Path, field_feature: dict[str, Any], sensor: str) -> tuple[float, int, int]:
    import rasterio

    geometry = shape(field_feature["geometry"])
    with rasterio.open(path) as dataset:
        if dataset.crs is None:
            raise ValueError("NDVI raster has no CRS")
        geom = geometry
        if dataset.crs.to_string().upper() not in ("EPSG:4326", "OGC:CRS84"):
            transformer = Transformer.from_crs("EPSG:4326", dataset.crs, always_xy=True)
            geom = transform_geometry(transformer.transform, geom)
        clip, transform_out = raster_mask(
            dataset, [mapping(geom)], crop=True, filled=False, all_touched=False
        )
        band = clip[0]
        values = np.asarray(band.data, dtype="float64")
        valid = ~np.ma.getmaskarray(band) & np.isfinite(values) & (values >= -1) & (values <= 1)
        cloud_mask = _cloud_mask_for_scene(
            path, sensor, values.shape, transform_out, dataset.crs
        )
        if cloud_mask is not None:
            valid &= ~cloud_mask
        total = int(values.size)
        count = int(valid.sum())
        if count == 0:
            return float("nan"), 0, total
        return float(values[valid].mean()), count, total


def _load_ndvi(
    farm_path: Path,
    fields: list[str],
    boundaries: dict[str, dict[str, Any]],
    sensor: str | None,
    year: int | None,
    warnings: list[str],
) -> pd.DataFrame:
    columns = ["field_id", "date", "mean_ndvi", "valid_pixels", "field_pixels", "sensor", "year"]
    if sensor is None or year is None:
        return pd.DataFrame(columns=columns)
    paths_by_field: dict[str, dict[date, Path]] = {}
    for field_id in fields:
        scene_root = farm_path / "fields" / field_id / "satellite" / sensor / str(year)
        paths = sorted(scene_root.glob("*/*_ndvi.tif")) if scene_root.exists() else []
        for path in paths:
            observed = _scene_date(path)
            if observed is not None and date(year, 4, 1) <= observed <= date(year, 10, 31):
                paths_by_field.setdefault(field_id, {})[observed] = path
    comparable_fields = sorted(paths_by_field)
    shared_dates = (
        set.intersection(*(set(paths_by_field[field_id]) for field_id in comparable_fields))
        if comparable_fields
        else set()
    )
    if len(comparable_fields) < 2 or len(shared_dates) < MIN_NDVI_SCENES:
        warnings.append(
            f"NDVI comparison not rendered: {sensor} {year} has fewer than "
            f"{MIN_NDVI_SCENES} shared in-season dates across at least two fields."
        )
        return pd.DataFrame(columns=columns)
    rows: list[dict[str, Any]] = []
    for field_id in comparable_fields:
        if field_id not in boundaries:
            continue
        for observed in sorted(shared_dates):
            path = paths_by_field[field_id][observed]
            try:
                mean, valid_pixels, field_pixels = _ndvi_mean_for_field(path, boundaries[field_id], sensor)
            except Exception as exc:  # A bad optional scene must not abort all farm views.
                warnings.append(f"{field_id} {path.name}: NDVI scene skipped ({exc}).")
                continue
            if valid_pixels:
                rows.append(
                    {
                        "field_id": field_id,
                        "date": pd.Timestamp(observed),
                        "mean_ndvi": mean,
                        "valid_pixels": valid_pixels,
                        "field_pixels": field_pixels,
                        "sensor": sensor,
                        "year": year,
                    }
                )
    result = pd.DataFrame(rows, columns=columns)
    if not result.empty:
        scene_counts = result.groupby("field_id")["date"].nunique()
        usable = set(scene_counts[scene_counts >= MIN_NDVI_SCENES].index)
        result = result[result["field_id"].isin(usable)].copy()
        if len(usable) < 2:
            result = pd.DataFrame(columns=columns)
            warnings.append(
                f"NDVI comparison not rendered: fewer than two fields met the minimum "
                f"of {MIN_NDVI_SCENES} valid shared in-season scenes for {sensor} {year}."
            )
    return result


def _ndvi_rgba_data_uri(
    path: Path, field_feature: dict[str, Any], sensor: str
) -> tuple[str, list[list[float]], float]:
    """Create a small transparent PNG for one field/date, kept in memory only."""
    import rasterio
    from rasterio.transform import array_bounds

    geometry = shape(field_feature["geometry"])
    with rasterio.open(path) as dataset:
        if dataset.crs is None:
            raise ValueError("NDVI raster has no CRS")
        geom = geometry
        if dataset.crs.to_string().upper() not in ("EPSG:4326", "OGC:CRS84"):
            transformer = Transformer.from_crs("EPSG:4326", dataset.crs, always_xy=True)
            geom = transform_geometry(transformer.transform, geom)
        clipped, src_transform = raster_mask(
            dataset, [mapping(geom)], crop=True, filled=False, all_touched=False
        )
        masked = clipped[0]
        values = np.asarray(masked.data, dtype=np.float32)
        valid = ~np.ma.getmaskarray(masked) & np.isfinite(values) & (values >= -1) & (values <= 1)
        qa_mask = _cloud_mask_for_scene(path, sensor, values.shape, src_transform, dataset.crs)
        if qa_mask is not None:
            valid &= ~qa_mask

        height, width = values.shape
        west, south, east, north = array_bounds(height, width, src_transform)
        out_transform = src_transform
        if dataset.crs.to_string().upper() not in ("EPSG:4326", "OGC:CRS84"):
            west, south, east, north = transform_bounds(
                dataset.crs, "EPSG:4326", west, south, east, north, densify_pts=21
            )
            destination = np.full((height, width), np.nan, dtype=np.float32)
            destination_valid = np.zeros((height, width), dtype=np.uint8)
            from rasterio.transform import from_bounds

            out_transform = from_bounds(west, south, east, north, width, height)
            reproject(
                source=np.where(valid, values, np.nan),
                destination=destination,
                src_transform=src_transform,
                src_crs=dataset.crs,
                dst_transform=out_transform,
                dst_crs="EPSG:4326",
                src_nodata=np.nan,
                dst_nodata=np.nan,
                resampling=Resampling.bilinear,
            )
            reproject(
                source=valid.astype(np.uint8),
                destination=destination_valid,
                src_transform=src_transform,
                src_crs=dataset.crs,
                dst_transform=out_transform,
                dst_crs="EPSG:4326",
                dst_nodata=0,
                resampling=Resampling.nearest,
            )
            values = destination
            valid = (destination_valid > 0) & np.isfinite(destination)

    # A restrained brown-to-gold-to-green ramp, clipped at the display limits.
    stops = np.array([-0.1, 0.15, 0.4, 0.65, 0.9], dtype=np.float32)
    colors = np.array(
        [
            [128, 72, 35],
            [210, 151, 63],
            [232, 205, 91],
            [120, 180, 73],
            [29, 112, 59],
        ],
        dtype=np.float32,
    )
    clipped_values = np.clip(np.where(valid, values, stops[0]), stops[0], stops[-1])
    rgba = np.zeros((*values.shape, 4), dtype=np.uint8)
    for channel in range(3):
        rgba[..., channel] = np.interp(clipped_values, stops, colors[:, channel]).astype(np.uint8)
    rgba[..., 3] = np.where(valid, 220, 0).astype(np.uint8)

    image = Image.fromarray(rgba, mode="RGBA")
    image.thumbnail((700, 700), Image.Resampling.BILINEAR)
    stream = io.BytesIO()
    image.save(stream, format="PNG", optimize=True)
    encoded = base64.b64encode(stream.getvalue()).decode("ascii")
    bounds = [[float(south), float(west)], [float(north), float(east)]]
    return f"data:image/png;base64,{encoded}", bounds, float(valid.mean()) if valid.size else 0.0


def _load_ndvi_overlays(
    farm_path: Path,
    fields: list[str],
    boundaries: dict[str, dict[str, Any]],
    sensor: str | None,
    year: int | None,
    warnings: list[str],
) -> tuple[date | None, dict[str, dict[str, Any]]]:
    if sensor is None or year is None:
        return None, {}
    paths_by_field: dict[str, dict[date, Path]] = {}
    for field_id in fields:
        scene_root = farm_path / "fields" / field_id / "satellite" / sensor / str(year)
        if not scene_root.exists():
            continue
        for path in sorted(scene_root.glob("*/*_ndvi.tif")):
            observed = _scene_date(path)
            if observed is not None and date(year, 4, 1) <= observed <= date(year, 10, 31):
                paths_by_field.setdefault(field_id, {})[observed] = path
    shared_dates = (
        set.intersection(*(set(paths_by_field[fid]) for fid in paths_by_field))
        if paths_by_field
        else set()
    )
    if not shared_dates:
        return None, {}
    selected_date = max(shared_dates)
    overlays: dict[str, dict[str, Any]] = {}
    for field_id, by_date in paths_by_field.items():
        if field_id not in boundaries or selected_date not in by_date:
            continue
        try:
            uri, bounds, valid_fraction = _ndvi_rgba_data_uri(
                by_date[selected_date], boundaries[field_id], sensor
            )
            overlays[field_id] = {
                "url": uri,
                "bounds": bounds,
                "valid_fraction": valid_fraction,
                "scene_date": selected_date,
                "sensor": sensor,
                "year": year,
            }
        except Exception as exc:
            warnings.append(f"{field_id}: NDVI map overlay skipped ({exc}).")
    return selected_date, overlays


def load_farm_data(runtime_root: Path, grower: str, farm: str) -> FarmData:
    runtime_root = runtime_root.expanduser().resolve()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", grower) or not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9_-]*", farm
    ):
        raise DataQualityError(
            "Grower and farm must be canonical slugs (letters, numbers, hyphens, underscores)."
        )
    farm_path = runtime_root / "data-pipeline" / "growers" / grower / "farms" / farm
    if not farm_path.is_dir():
        raise DataQualityError(f"Farm runtime folder not found: {farm_path}")
    inventory_path = farm_path / "manifests" / "field-inventory.csv"
    inventory = _read_csv(inventory_path)
    if "field_id" not in inventory:
        raise DataQualityError(f"Field inventory has no field_id column: {inventory_path}")
    inventory_ids = inventory["field_id"].map(normalize_id)
    if inventory_ids.eq("").any() or inventory_ids.duplicated().any():
        raise DataQualityError(f"Field inventory has blank or duplicate field IDs: {inventory_path}")
    fields = sorted(set(inventory_ids))
    if not fields:
        raise DataQualityError(f"No field IDs found in {inventory_path}")

    warnings: list[str] = []
    boundaries, acres, acreage_valid, boundary_warnings = _boundary_assets(farm_path, fields)
    warnings.extend(boundary_warnings)
    tables = farm_path / "derived" / "tables"
    rotation = _id_column(_read_csv(_first_csv(tables, "*crop_rotation.csv")))
    weather = _load_weather(farm_path, fields, warnings)
    soil = _id_column(_read_csv(_first_csv(tables, "*ssurgo_summary.csv")))
    full_ssurgo = _id_column(_read_csv(_first_csv(tables, "*full_ssurgo.csv")))
    dem = _id_column(_read_csv(_first_csv(tables, "*dem_summary.csv")))
    soil_map_features, soil_map_fields = _soil_map_assets(farm_path, fields, warnings)
    soil_source_fields = {
        field_id
        for field_id in fields
        if (farm_path / "fields" / field_id / "soil" / "ssurgo_soil_types.geojson").is_file()
    }
    ndvi_fields, sensor, year = _ndvi_inventory(farm_path, fields)
    ndvi_summary = _load_ndvi(farm_path, fields, boundaries, sensor, year, warnings)
    ndvi_scene_date, ndvi_overlays = _load_ndvi_overlays(
        farm_path, fields, boundaries, sensor, year, warnings
    )

    if rotation.empty:
        warnings.append("Crop-rotation table unavailable; crop timeline and counts are not shown.")
    elif not {"field_id", "rotation_sequence"}.issubset(rotation.columns):
        warnings.append("Crop-rotation table is missing required columns.")
        rotation = pd.DataFrame()
    if not weather.empty and "PRECTOTCORR" not in weather:
        warnings.append("Weather table has no PRECTOTCORR column; rainfall chart is unavailable.")
        weather = pd.DataFrame()
    for label, frame in (("soil summary", soil), ("terrain summary", dem)):
        if not frame.empty and "field_id" not in frame:
            warnings.append(f"{label} has no field_id column and will not be used.")
            if label == "soil summary":
                soil = pd.DataFrame()
            else:
                dem = pd.DataFrame()
    if not dem.empty and "conditioning_status" in dem:
        skipped = dem[
            dem["conditioning_status"].astype(str).str.lower().ne("complete")
            & dem["conditioning_status"].notna()
        ]
        if not skipped.empty:
            affected = ", ".join(sorted(set(skipped["field_id"].map(normalize_id))))
            warnings.append(
                "Terrain summaries exist, but terrain conditioning is unavailable or incomplete for: "
                + affected
                + ". Treat slope and elevation as preliminary; they may not reflect conditioned terrain."
            )
    if full_ssurgo.empty:
        warnings.append(
            "Full SSURGO component/horizon table is unavailable; drainage labels cannot be verified and are suppressed."
        )
    elif not _verified_drainage_by_field(
        FarmData(
            farm_path=farm_path,
            grower=grower,
            farm=farm,
            fields=fields,
            boundaries=boundaries,
            acreage_by_field=acres,
            acreage_valid=acreage_valid,
            soil_map_features=soil_map_features,
            soil_map_fields=soil_map_fields,
            rotation=rotation,
            weather=weather,
            soil=soil,
            full_ssurgo=full_ssurgo,
            dem=dem,
            soil_source_fields=soil_source_fields,
            ndvi_fields=ndvi_fields,
            ndvi_sensor=sensor if not ndvi_summary.empty else None,
            ndvi_year=year if not ndvi_summary.empty else None,
            ndvi_scene_date=ndvi_scene_date,
            ndvi_summary=ndvi_summary,
            ndvi_overlays=ndvi_overlays,
            warnings=warnings,
        )
    ):
        warnings.append(
            "No SSURGO summary drainage labels matched the dominant component in the full source table; unverified labels are suppressed."
        )
    return FarmData(
        farm_path=farm_path,
        grower=grower,
        farm=farm,
        fields=fields,
        boundaries=boundaries,
        acreage_by_field=acres,
        acreage_valid=acreage_valid,
        soil_map_features=soil_map_features,
        soil_map_fields=soil_map_fields,
        rotation=rotation,
        weather=weather,
        soil=soil,
        full_ssurgo=full_ssurgo,
        dem=dem,
        soil_source_fields=soil_source_fields,
        ndvi_fields=ndvi_fields,
        ndvi_sensor=sensor if not ndvi_summary.empty else None,
        ndvi_year=year if not ndvi_summary.empty else None,
        ndvi_scene_date=ndvi_scene_date,
        ndvi_summary=ndvi_summary,
        ndvi_overlays=ndvi_overlays,
        warnings=warnings,
    )


def _season_month_dates(year: int, month: int) -> int:
    return pd.Period(f"{year}-{month:02d}").days_in_month


def _weather_monthly_grid_means(frame: pd.DataFrame) -> tuple[pd.DataFrame, int]:
    if frame.empty or not {"date", "PRECTOTCORR", "lat", "lon"}.issubset(frame.columns):
        return pd.DataFrame(), 0
    work = frame.copy()
    work = work.dropna(subset=["lat", "lon", "date"])
    work["grid_lat"] = (work["lat"] / 0.5).round() * 0.5
    work["grid_lon"] = (work["lon"] / 0.625).round() * 0.625
    work["grid_key"] = work["grid_lat"].map("{:.3f}".format) + ":" + work["grid_lon"].map("{:.3f}".format)
    work = work[work["date"].dt.month.between(SEASON_START_MONTH, SEASON_END_MONTH)].copy()
    work["year"] = work["date"].dt.year
    work["month"] = work["date"].dt.month
    rows: list[dict[str, Any]] = []
    for (grid_key, year, month), group in work.groupby(["grid_key", "year", "month"], dropna=True):
        expected = _season_month_dates(int(year), int(month))
        unique_dates = group.drop_duplicates("date")
        values = pd.to_numeric(unique_dates["PRECTOTCORR"], errors="coerce")
        values = values.where(np.isfinite(values), np.nan)
        complete = unique_dates["date"].nunique() == expected and values.notna().sum() == expected
        # POWER-grid/date duplicates should be the same observation. Conflicting
        # duplicate values are not silently averaged or filled.
        duplicated = group.groupby("date")["PRECTOTCORR"].nunique(dropna=True)
        conflict = bool((duplicated > 1).any())
        rows.append(
            {
                "grid_key": grid_key,
                "year": int(year),
                "month": int(month),
                "rain_mm": float(values.sum()) if complete and not conflict else np.nan,
                "complete": bool(complete and not conflict),
            }
        )
    monthly = pd.DataFrame(rows)
    if monthly.empty:
        return monthly, 0
    complete = monthly[monthly["complete"]]
    farm_mean = (
        complete.groupby(["year", "month"], as_index=False)
        .agg(rain_mm=("rain_mm", "mean"), grid_count=("grid_key", "nunique"))
    )
    candidate_counts = monthly.groupby(["year", "month"], as_index=False).agg(
        candidate_grids=("grid_key", "nunique")
    )
    years = sorted(monthly["year"].unique())
    full_axis = pd.MultiIndex.from_product(
        [years, range(SEASON_START_MONTH, SEASON_END_MONTH + 1)],
        names=["year", "month"],
    ).to_frame(index=False)
    farm_mean = full_axis.merge(farm_mean, on=["year", "month"], how="left")
    farm_mean = farm_mean.merge(candidate_counts, on=["year", "month"], how="left")
    farm_mean["grid_count"] = farm_mean["grid_count"].fillna(0).astype(int)
    farm_mean["candidate_grids"] = farm_mean["candidate_grids"].fillna(0).astype(int)
    return farm_mean, int(complete["grid_key"].nunique())


def _rotation_records(data: FarmData) -> pd.DataFrame:
    rows_by_id = {
        normalize_id(row.get("field_id")): row
        for row in data.rotation.to_dict("records")
        if normalize_id(row.get("field_id"))
    }
    rows: list[dict[str, Any]] = []
    for field_id in data.fields:
        record = rows_by_id.get(field_id, {})
        sequence_raw = str(record.get("rotation_sequence", ""))
        sequence = [
            item.strip().replace("→", "->")
            for item in re.split(r"\s*(?:->|→)\s*", sequence_raw)
            if item.strip() and item.strip().lower() not in ("nan", "none")
        ]
        if len(sequence) > 5:
            sequence = sequence[-5:]
        counts_corn = pd.to_numeric(record.get("corn_years"), errors="coerce")
        counts_soy = pd.to_numeric(record.get("soybean_years"), errors="coerce")
        if pd.isna(counts_corn):
            counts_corn = sum("corn" in crop.lower() for crop in sequence) if sequence else None
        if pd.isna(counts_soy):
            counts_soy = sum("soy" in crop.lower() for crop in sequence) if sequence else None
        rows.append(
            {
                "field_id": field_id,
                "sequence": sequence,
                "corn_years": int(counts_corn) if pd.notna(counts_corn) else None,
                "soybean_years": int(counts_soy) if pd.notna(counts_soy) else None,
                "next_crop": record.get("predicted_next_crop"),
                "confidence": record.get("rotation_confidence"),
            }
        )
    return pd.DataFrame(rows)


def _empty_figure(message: str, height: int = 320) -> go.Figure:
    fig = go.Figure()
    fig.add_annotation(
        text=message,
        x=0.5,
        y=0.5,
        xref="paper",
        yref="paper",
        showarrow=False,
        font={"size": 15, "color": "#475569"},
    )
    fig.update_layout(height=height, margin={"l": 25, "r": 25, "t": 50, "b": 30})
    return fig


def rotation_timeline_table(
    data: FarmData, field_ids: list[str] | None = None
) -> Any:
    records = _rotation_records(data)
    selected_fields = data.fields if field_ids is None else field_ids
    records = records[records["field_id"].isin(selected_fields)]
    if records.empty or not records["sequence"].map(bool).any():
        return html.Div("Crop-rotation history is unavailable.", className="empty-detail")
    year_labels = list(range(2019, 2024))
    rows = []
    for record in records.to_dict("records"):
        sequence = record["sequence"]
        cells: list[Any] = [html.Th(field_display_name(data, record["field_id"]), scope="row")]
        cells.extend(
            html.Td(
                html.Span(
                    sequence[index],
                    className="rotation-crop-chip",
                    style={
                        "backgroundColor": (
                            COLORS["corn"]
                            if "corn" in sequence[index].casefold()
                            else COLORS["soy"]
                            if "soy" in sequence[index].casefold()
                            else COLORS["other"]
                        )
                    },
                )
                if index < len(sequence)
                else html.Span("—", className="rotation-missing"),
                title=f"{field_display_name(data, record['field_id'])}, {year}: {sequence[index]}"
                if index < len(sequence)
                else f"{field_display_name(data, record['field_id'])}, {year}: no recorded crop",
            )
            for index, year in enumerate(year_labels)
        )
        rows.append(html.Tr(cells))
    return html.Div(
        [
            html.Table(
                [
                    html.Thead(
                        html.Tr(
                            [html.Th("Field", scope="col")]
                            + [html.Th(str(year), scope="col") for year in year_labels]
                        )
                    ),
                    html.Tbody(rows),
                ],
                className="rotation-table",
            ),
            html.Div(
                [
                    html.Span([html.I(className="rotation-swatch corn"), " Corn"]),
                    html.Span([html.I(className="rotation-swatch soy"), " Soybeans"]),
                    html.Span([html.I(className="rotation-swatch other"), " Other"]),
                    html.Span("Historical records; not a planting forecast."),
                ],
                className="rotation-legend",
            ),
        ],
        className="rotation-table-wrap",
    )


def crop_counts_figure(data: FarmData, field_ids: list[str] | None = None) -> go.Figure:
    counts = _rotation_records(data)
    selected_fields = data.fields if field_ids is None else field_ids
    counts = counts[counts["field_id"].isin(selected_fields)]
    if counts.empty or not counts["corn_years"].notna().any():
        return _empty_figure("Crop counts are unavailable.")
    fig = go.Figure()
    for key, label, color in (
        ("corn_years", "Corn years", COLORS["corn"]),
        ("soybean_years", "Soybean years", COLORS["soy"]),
    ):
        fig.add_trace(
            go.Bar(
                x=counts["field_id"].map(lambda field_id: field_display_name(data, field_id)),
                y=counts[key],
                name=label,
                marker_color=color,
                hovertemplate=f"%{{x}}<br>{label}: %{{y}} of available history years<extra></extra>",
            )
        )
    fig.update_layout(
        title=(
            f"Corn and soybean years • {field_display_name(data, selected_fields[0])}"
            if len(selected_fields) == 1
            else "Corn and soybean years by field"
        ),
        barmode="group",
        xaxis_title="Field",
        yaxis_title="Years in 2019–2023 history",
        yaxis={"rangemode": "tozero", "dtick": 1},
        legend_title="Crop",
        height=440,
        margin={"l": 65, "r": 35, "t": 80, "b": 85},
        plot_bgcolor="white",
        paper_bgcolor="white",
    )
    return fig


def ndvi_figure(data: FarmData, field_ids: list[str] | None = None) -> go.Figure:
    frame = data.ndvi_summary
    selected_fields = data.fields if field_ids is None else field_ids
    if not frame.empty:
        frame = frame[frame["field_id"].isin(selected_fields)]
    if frame.empty:
        return _empty_figure(
            "No comparable NDVI coverage for the selected field."
            if len(selected_fields) == 1
            else "No fields met the comparable-image coverage rule."
        )
    frame = frame.copy()
    frame["date"] = pd.to_datetime(frame["date"], errors="coerce")
    frame["mean_ndvi"] = pd.to_numeric(frame["mean_ndvi"], errors="coerce")
    frame = frame.dropna(subset=["date", "mean_ndvi"])
    if frame.empty:
        return _empty_figure("No comparable field NDVI summaries are available.")
    represented_fields = [
        field_id
        for field_id in selected_fields
        if frame["field_id"].eq(field_id).any()
    ]
    image_dates = sorted(frame["date"].dt.strftime("%Y-%m-%d").unique())
    date_label = (
        ", ".join(image_dates)
        if len(image_dates) <= 5
        else f"{image_dates[0]} to {image_dates[-1]} ({len(image_dates)} scenes)"
    )
    fig = go.Figure()
    for index, field_id in enumerate(represented_fields):
        series = frame[frame["field_id"].eq(field_id)].sort_values("date")
        fig.add_trace(
            go.Scatter(
                x=series["date"],
                y=series["mean_ndvi"],
                mode="lines+markers",
                name=field_display_name(data, field_id),
                line={"color": [COLORS["green"], COLORS["corn"], "#2563eb", "#7c3aed"][index % 4], "width": 3},
                marker={"size": 8},
                customdata=np.column_stack(
                    [
                        pd.to_numeric(series["valid_pixels"], errors="coerce"),
                        pd.to_numeric(series["field_pixels"], errors="coerce"),
                    ]
                ),
                hovertemplate=(
                    "%{x|%Y-%m-%d}<br>%{fullData.name}: mean NDVI %{y:.3f}"
                    "<br>Valid / sampled pixels: %{customdata[0]:.0f} / %{customdata[1]:.0f}"
                    "<extra></extra>"
                ),
            )
        )
    min_ndvi = float(frame["mean_ndvi"].min())
    max_ndvi = float(frame["mean_ndvi"].max())
    padding = max(0.05, (max_ndvi - min_ndvi) * 0.15)
    y_range = [max(-1.0, min_ndvi - padding), min(1.0, max_ndvi + padding)]
    fig.update_layout(
        title=(
            f"{data.ndvi_year} in-season NDVI comparison"
            f"<br><sup>{data.ndvi_sensor.title()} image dates: {date_label} • "
            f"Fields represented: {len(represented_fields)}/{len(selected_fields)}</sup>"
        ),
        xaxis={"title": "Satellite acquisition date", "type": "date", "tickformat": "%b %d"},
        yaxis_title="Mean field NDVI (unitless)",
        yaxis={"range": y_range},
        legend_title="Field",
        hovermode="x unified",
        height=440,
        margin={"l": 70, "r": 35, "t": 80, "b": 85},
        plot_bgcolor="white",
        paper_bgcolor="white",
    )
    return fig


def weather_figure(data: FarmData, field_ids: list[str] | None = None) -> go.Figure:
    selected_fields = data.fields if field_ids is None else field_ids
    weather = (
        data.weather[data.weather["field_id"].isin(selected_fields)]
        if not data.weather.empty and "field_id" in data.weather
        else data.weather
    )
    monthly, grid_count = _weather_monthly_grid_means(weather)
    if monthly.empty:
        return _empty_figure("NASA POWER rainfall data are unavailable.")
    complete_grid_months = int(monthly["grid_count"].sum())
    candidate_grid_months = int(monthly["candidate_grids"].sum())
    grid_label = (
        f"{grid_count} NASA POWER grid cell"
        if grid_count == 1
        else f"{grid_count} NASA POWER grid cells"
    )
    fig = go.Figure()
    for year, group in monthly.groupby("year"):
        group = group.sort_values("month")
        fig.add_trace(
            go.Scatter(
                x=group["month"],
                y=group["rain_mm"],
                mode="lines+markers",
                name=str(year),
                connectgaps=False,
                customdata=np.column_stack([group["grid_count"], group["candidate_grids"]]),
                hovertemplate=(
                    "Month %{x}<br>Rainfall %{y:.1f} mm/month"
                    "<br>Complete/available POWER grids: %{customdata[0]}/%{customdata[1]}"
                    "<extra></extra>"
                ),
            )
        )
    months = ["Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct"]
    fig.update_layout(
        title=(
            f"Farm-area rainfall context • {monthly['year'].min()}–{monthly['year'].max()}"
            f" • {grid_label}"
            f"<br><sup>Complete grid-months: {complete_grid_months}/{candidate_grid_months} available</sup>"
        ),
        xaxis={"title": "Month", "tickmode": "array", "tickvals": list(range(4, 11)), "ticktext": months},
        yaxis_title="Rainfall (mm/month)",
        legend_title="Year",
        height=440,
        margin={"l": 65, "r": 35, "t": 100, "b": 70},
        plot_bgcolor="white",
        paper_bgcolor="white",
    )
    return fig


def _weather_daily_farm_means(frame: pd.DataFrame) -> tuple[pd.DataFrame, int]:
    """Deduplicate field copies at each POWER grid cell, then average unique cells."""
    required = {"date", "lat", "lon"}
    metrics = [column for column in ("T2M", "T2M_MIN", "T2M_MAX") if column in frame]
    if frame.empty or not required.issubset(frame.columns) or not metrics:
        return pd.DataFrame(), 0
    work = frame.copy()
    work["date"] = pd.to_datetime(work["date"], errors="coerce").dt.normalize()
    for column in [*metrics, "lat", "lon"]:
        work[column] = pd.to_numeric(work[column], errors="coerce")
    work = work.dropna(subset=["date", "lat", "lon"])
    if work.empty:
        return pd.DataFrame(), 0
    for column in metrics:
        work[column] = work[column].where(np.isfinite(work[column]), np.nan)
    work["grid_lat"] = (work["lat"] / 0.5).round() * 0.5
    work["grid_lon"] = (work["lon"] / 0.625).round() * 0.625
    work["grid_key"] = (
        work["grid_lat"].map("{:.3f}".format)
        + ":"
        + work["grid_lon"].map("{:.3f}".format)
    )

    unique_grid_days: list[dict[str, Any]] = []
    for (grid_key, date), group in work.groupby(["grid_key", "date"], dropna=True):
        row: dict[str, Any] = {"grid_key": grid_key, "date": date}
        for column in metrics:
            values = group[column].dropna().unique()
            # Repeated field copies should agree. Conflicting values remain missing.
            row[column] = float(values[0]) if len(values) == 1 else np.nan
        unique_grid_days.append(row)
    by_grid = pd.DataFrame(unique_grid_days)
    if by_grid.empty:
        return pd.DataFrame(), 0
    daily = by_grid.groupby("date", as_index=False).agg(
        **{column: (column, "mean") for column in metrics},
        grid_count=("grid_key", "nunique"),
    )
    return daily.sort_values("date").reset_index(drop=True), int(
        by_grid["grid_key"].nunique()
    )


def _weather_monthly_temperature(frame: pd.DataFrame) -> tuple[pd.DataFrame, int]:
    daily, grid_count = _weather_daily_farm_means(frame)
    if daily.empty or "T2M" not in daily:
        return pd.DataFrame(), 0
    daily["year"] = daily["date"].dt.year
    daily["month"] = daily["date"].dt.month
    daily["observed_days"] = daily["T2M"].notna().astype(int)
    by_month = (
        daily.groupby(["year", "month"], as_index=False)
        .agg(
            **{
                f"{column.lower()}_mean": (column, "mean")
                for column in ("T2M", "T2M_MIN", "T2M_MAX")
                if column in daily
            },
            observed_days=("observed_days", "sum"),
        )
    )
    years = sorted(daily["year"].unique())
    full_axis = pd.MultiIndex.from_product(
        [years, range(1, 13)], names=["year", "month"]
    ).to_frame(index=False)
    monthly = full_axis.merge(by_month, on=["year", "month"], how="left")
    monthly["observed_days"] = monthly["observed_days"].fillna(0).astype(int)
    monthly["date"] = pd.to_datetime(
        {"year": monthly["year"], "month": monthly["month"], "day": 1}
    )
    return monthly, grid_count


def _selected_weather(data: FarmData, field_ids: list[str] | None) -> pd.DataFrame:
    if (
        field_ids is not None
        and not data.weather.empty
        and "field_id" in data.weather
    ):
        return data.weather[data.weather["field_id"].isin(field_ids)]
    return data.weather


def _monthly_temperature_figure(
    data: FarmData, field_ids: list[str] | None = None
) -> go.Figure:
    monthly, grid_count = _weather_monthly_temperature(
        _selected_weather(data, field_ids)
    )
    if monthly.empty or "t2m_mean" not in monthly:
        return _empty_figure("NASA POWER temperature data are unavailable.", height=390)
    monthly["mean_f"] = monthly["t2m_mean"] * 9 / 5 + 32
    for celsius_column in ("t2m_min_mean", "t2m_max_mean"):
        if celsius_column in monthly:
            monthly[celsius_column.replace("_mean", "_f")] = (
                monthly[celsius_column] * 9 / 5 + 32
            )
    years = sorted(monthly["year"].unique())
    months = list(range(1, 13))
    labels = [pd.Timestamp(2000, month, 1).strftime("%b") for month in months]
    indexed = monthly.set_index(["year", "month"])
    z = np.array(
        [
            [
                indexed.loc[(year, month), "mean_f"]
                if (year, month) in indexed.index
                else np.nan
                for month in months
            ]
            for year in years
        ],
        dtype=float,
    )
    low = np.array(
        [
            [
                indexed.loc[(year, month), "t2m_min_f"]
                if "t2m_min_f" in indexed and (year, month) in indexed.index
                else np.nan
                for month in months
            ]
            for year in years
        ],
        dtype=float,
    )
    high = np.array(
        [
            [
                indexed.loc[(year, month), "t2m_max_f"]
                if "t2m_max_f" in indexed and (year, month) in indexed.index
                else np.nan
                for month in months
            ]
            for year in years
        ],
        dtype=float,
    )
    observed = np.array(
        [
            [
                indexed.loc[(year, month), "observed_days"]
                if (year, month) in indexed.index
                else 0
                for month in months
            ]
            for year in years
        ],
        dtype=float,
    )
    custom = np.stack([low, high, observed], axis=-1)
    text = [
        [f"{value:.0f}°" if np.isfinite(value) else "" for value in row]
        for row in z
    ]
    fig = go.Figure(
        go.Heatmap(
            x=labels,
            y=[str(year) for year in years],
            z=z,
            text=text,
            texttemplate="%{text}",
            customdata=custom,
            colorscale="RdYlBu_r",
            colorbar={"title": "°F", "ticksuffix": "°"},
            zsmooth=False,
            hoverongaps=False,
            hovertemplate=(
                "%{y} %{x}<br>Mean daily temperature: %{z:.1f} °F"
                "<br>Mean daily low / high: %{customdata[0]:.1f} / %{customdata[1]:.1f} °F"
                "<br>Daily mean readings: %{customdata[2]:.0f}<extra></extra>"
            ),
        )
    )
    grid_label = (
        f"{grid_count} NASA POWER grid cell"
        if grid_count == 1
        else f"{grid_count} NASA POWER grid cells"
    )
    fig.update_layout(
        title=(
            f"Farm-area monthly temperature • {min(years)}–{max(years)} • {grid_label}"
            "<br><sup>Each cell is a calendar month's mean daily temperature; values in °F.</sup>"
        ),
        xaxis_title="Month",
        yaxis_title="Year",
        height=max(350, 48 * len(years) + 150),
        margin={"l": 70, "r": 35, "t": 95, "b": 55},
        plot_bgcolor="white",
        paper_bgcolor="white",
    )
    return fig


def _corn_gdd_daily(frame: pd.DataFrame) -> tuple[pd.DataFrame, int]:
    daily, grid_count = _weather_daily_farm_means(frame)
    if daily.empty or not {"T2M_MIN", "T2M_MAX"}.issubset(daily.columns):
        return pd.DataFrame(), grid_count
    daily["tmin_f"] = daily["T2M_MIN"] * 9 / 5 + 32
    daily["tmax_f"] = daily["T2M_MAX"] * 9 / 5 + 32
    # Standard corn 50/86 method: floor the low at 50°F, cap the high at
    # 86°F, then subtract the 50°F base and floor negative daily units at zero.
    low = daily["tmin_f"].clip(lower=50)
    high = daily["tmax_f"].clip(upper=86)
    daily["daily_gdd"] = (((low + high) / 2) - 50).clip(lower=0)
    daily.loc[daily[["tmin_f", "tmax_f"]].isna().any(axis=1), "daily_gdd"] = np.nan
    return daily, grid_count


def _corn_gdd_threshold_figure(
    data: FarmData, field_ids: list[str] | None = None
) -> go.Figure:
    daily, grid_count = _corn_gdd_daily(_selected_weather(data, field_ids))
    if daily.empty:
        return _empty_figure(
            "Daily high/low temperatures are unavailable for threshold-day counts.",
            height=390,
        )
    daily["year"] = daily["date"].dt.year
    daily["month"] = daily["date"].dt.month
    daily["cold_limit_day"] = daily["tmin_f"].lt(50).where(daily["tmin_f"].notna())
    daily["hot_limit_day"] = daily["tmax_f"].gt(86).where(daily["tmax_f"].notna())
    cold = daily.groupby(["year", "month"], as_index=False).agg(
        days=("cold_limit_day", "sum"),
        readings=("tmin_f", "count"),
    )
    hot = daily.groupby(["year", "month"], as_index=False).agg(
        days=("hot_limit_day", "sum"),
        readings=("tmax_f", "count"),
    )
    years = sorted(daily["year"].unique())
    months = list(range(1, 13))
    month_names = [pd.Timestamp(2000, month, 1).strftime("%b") for month in months]

    def matrices(frame: pd.DataFrame) -> tuple[np.ndarray, np.ndarray]:
        counts = np.full((len(years), 12), np.nan)
        readings = np.zeros((len(years), 12))
        for row in frame.to_dict("records"):
            yi = years.index(int(row["year"]))
            mi = int(row["month"]) - 1
            readings[yi, mi] = float(row["readings"])
            counts[yi, mi] = float(row["days"]) if row["readings"] else np.nan
        return counts, readings

    cold_z, cold_n = matrices(cold)
    hot_z, hot_n = matrices(hot)
    fig = make_subplots(
        rows=1,
        cols=2,
        subplot_titles=("Below corn GDD base: Tmin < 50°F", "Above corn GDD cap: Tmax > 86°F"),
        horizontal_spacing=0.17,
    )
    fig.add_trace(
        go.Heatmap(
            x=month_names,
            y=[str(year) for year in years],
            z=cold_z,
            customdata=cold_n,
            coloraxis="coloraxis",
            zmin=0,
            zmax=max(1, float(np.nanmax(cold_z)) if np.isfinite(cold_z).any() else 1),
            hovertemplate="%{y} %{x}<br>Days below 50°F: %{z:.0f}<br>Valid daily low readings: %{customdata:.0f}<extra></extra>",
            hoverongaps=False,
        ),
        row=1,
        col=1,
    )
    fig.add_trace(
        go.Heatmap(
            x=month_names,
            y=[str(year) for year in years],
            z=hot_z,
            customdata=hot_n,
            coloraxis="coloraxis2",
            zmin=0,
            zmax=max(1, float(np.nanmax(hot_z)) if np.isfinite(hot_z).any() else 1),
            hovertemplate="%{y} %{x}<br>Days above 86°F: %{z:.0f}<br>Valid daily high readings: %{customdata:.0f}<extra></extra>",
            hoverongaps=False,
        ),
        row=1,
        col=2,
    )
    valid_temperature_dates = daily.loc[
        daily["tmin_f"].notna() | daily["tmax_f"].notna(), "date"
    ]
    if valid_temperature_dates.empty:
        return _empty_figure(
            "Daily high/low temperature readings are unavailable for threshold-day counts.",
            height=390,
        )
    date_min = valid_temperature_dates.min().date()
    date_max = valid_temperature_dates.max().date()
    grid_label = (
        f"{grid_count} NASA POWER grid cell"
        if grid_count == 1
        else f"{grid_count} NASA POWER grid cells"
    )
    fig.update_layout(
        title=(
            f"Corn GDD threshold-day screens • {date_min} to {date_max} • {grid_label}"
            "<br><sup>Counts by month; these are GDD model-limit days, not crop-stress events. Crop response depends on planting date and growth stage.</sup>"
        ),
        coloraxis={"colorscale": "Blues", "colorbar": {"title": "Cold days", "x": 0.46}},
        coloraxis2={"colorscale": "OrRd", "colorbar": {"title": "Hot days", "x": 1.02}},
        height=max(330, 45 * len(years) + 145),
        margin={"l": 60, "r": 85, "t": 105, "b": 55},
        plot_bgcolor="white",
        paper_bgcolor="white",
    )
    return fig


def _soil_summary_by_field(data: FarmData) -> dict[str, dict[str, Any]]:
    if data.soil.empty or not {"field_id", "soil_source"}.issubset(data.soil.columns):
        return {}
    # Only accept numeric summary rows explicitly sourced from SSURGO.
    frame = data.soil.copy()
    frame = frame[frame["soil_source"].astype(str).str.lower().eq("ssurgo")]
    return {
        normalize_id(row["field_id"]): row
        for row in frame.to_dict("records")
        if normalize_id(row.get("field_id"))
    }


def _verified_drainage_by_field(data: FarmData) -> dict[str, dict[str, Any]]:
    """Return summary drainage classes corroborated by matching full SSURGO rows."""
    required_summary = {"field_id", "soil_source", "dominant_soil", "drainage_class"}
    required_full = {"field_id", "soil_source", "compname", "drainagecl"}
    if (
        not required_summary.issubset(data.soil.columns)
        or not required_full.issubset(data.full_ssurgo.columns)
    ):
        return {}
    source_rows = data.full_ssurgo[
        data.full_ssurgo["soil_source"].astype(str).str.lower().eq("ssurgo")
    ]
    verified: dict[str, dict[str, Any]] = {}
    for summary in data.soil.to_dict("records"):
        field_id = normalize_id(summary.get("field_id"))
        dominant = str(summary.get("dominant_soil", "")).strip()
        drainage = str(summary.get("drainage_class", "")).strip()
        if (
            not field_id
            or field_id not in data.fields
            or str(summary.get("soil_source", "")).strip().lower() != "ssurgo"
            or not dominant
            or not drainage
        ):
            continue
        matches = source_rows[
            source_rows["field_id"].map(normalize_id).eq(field_id)
            & source_rows["compname"].astype(str).str.strip().str.casefold().eq(dominant.casefold())
        ].copy()
        if matches.empty:
            continue
        classes = set(matches["drainagecl"].dropna().astype(str).str.strip().str.casefold())
        if classes != {drainage.casefold()}:
            continue
        evidence_columns = [
            column
            for column in ("mukey", "compname", "comppct_r", "drainagecl", "hzdept_r", "hzdepb_r")
            if column in matches.columns
        ]
        verified[field_id] = {
            "drainage_class": drainage,
            "dominant_soil": dominant,
            "rows": matches[evidence_columns].drop_duplicates().to_dict("records"),
        }
    return verified


def _terrain_by_field(data: FarmData) -> dict[str, dict[str, Any]]:
    if data.dem.empty:
        return {}
    frame = data.dem.copy()
    if "synthetic_fixture" in frame:
        synthetic = frame["synthetic_fixture"].astype(str).str.lower().isin(("true", "1", "yes"))
        frame = frame[~synthetic]
    if "status" in frame:
        frame = frame[frame["status"].astype(str).str.lower().eq("complete")]
    return {
        normalize_id(row["field_id"]): row
        for row in frame.to_dict("records")
        if normalize_id(row.get("field_id"))
    }


def soil_indicators_figure(data: FarmData, fields: list[str] | None = None) -> go.Figure:
    summaries = _soil_summary_by_field(data)
    fields = data.fields if fields is None else fields
    valid = [field_id for field_id in fields if field_id in summaries]
    if not valid:
        return _empty_figure("No validated SSURGO summary metrics are available for these fields.")
    metrics = [
        ("avg_om_pct", "Organic matter", "%", COLORS["green"]),
        ("avg_ph", "Soil pH", "pH", COLORS["corn"]),
        ("total_aws_inches", "Available water storage", "inches", COLORS["terrain"]),
    ]
    is_single_field = len(fields) == 1
    comparison_fields = (
        [field_id for field_id in data.fields if field_id in summaries]
        if is_single_field
        else valid
    )
    fig = make_subplots(
        rows=1,
        cols=3,
        subplot_titles=[
            f"{name} ({len(comparison_fields)} fields)"
            for _, name, _, _ in metrics
        ],
        horizontal_spacing=0.09,
    )
    for col, (key, name, unit, color) in enumerate(metrics, start=1):
        field_values = [
            (field_id, pd.to_numeric(summaries[field_id].get(key), errors="coerce"))
            for field_id in comparison_fields
        ]
        field_values = [(fid, value) for fid, value in field_values if pd.notna(value)]
        selected_value = (
            pd.to_numeric(summaries[valid[0]].get(key), errors="coerce")
            if is_single_field
            else None
        )
        if is_single_field and field_values:
            fig.add_trace(
                go.Bar(
                    x=[float(value) for _, value in field_values],
                    y=[field_display_name(data, fid) for fid, _ in field_values],
                    orientation="h",
                    marker={
                        "color": [
                            color if fid == valid[0] else "#d7e2dc"
                            for fid, _ in field_values
                        ],
                        "line": {"color": "#ffffff", "width": 1},
                    },
                    name=name,
                    showlegend=False,
                    customdata=[[unit] for _ in field_values],
                    hovertemplate=f"%{{y}}<br>{name}: %{{x:.2f}} %{{customdata[0]}}<extra></extra>",
                ),
                row=1,
                col=col,
            )
            if pd.notna(selected_value):
                fig.add_vline(
                    x=float(selected_value),
                    line_color="#172b24",
                    line_width=2,
                    line_dash="dot",
                    row=1,
                    col=col,
                )
            fig.update_yaxes(
                autorange="reversed",
                tickfont={"size": 9},
                row=1,
                col=col,
            )
        else:
            values = [pd.to_numeric(summaries[field_id].get(key), errors="coerce") for field_id in valid]
            fig.add_trace(
                go.Bar(
                    x=[field_display_name(data, field_id) for field_id in valid],
                    y=values,
                    marker_color=color,
                    name=name,
                    showlegend=False,
                    customdata=[[unit] for _ in valid],
                    hovertemplate=f"%{{x}}<br>{name}: %{{y:.2f}} %{{customdata[0]}}<extra></extra>",
                ),
                row=1,
                col=col,
            )
        if is_single_field:
            fig.update_xaxes(title_text=unit, rangemode="tozero", row=1, col=col)
        else:
            fig.update_yaxes(title_text=unit, rangemode="tozero" if key != "avg_ph" else None, row=1, col=col)
            fig.update_xaxes(title_text="Field", row=1, col=col)
    fig.update_layout(
        title=(
            (
                f"SSURGO soil indicators • {field_display_name(data, valid[0])} highlighted against available fields"
                if is_single_field
                else f"SSURGO soil indicators • {len(valid)} of {len(fields)} selected fields represented"
            )
        ),
        height=max(320, 30 * len(comparison_fields) + 145) if is_single_field else 470,
        margin={"l": 55, "r": 25, "t": 90, "b": 65},
        plot_bgcolor="white",
        paper_bgcolor="white",
    )
    return fig


def _value_for_layer(
    field_id: str,
    layer: str,
    soil: dict[str, dict[str, Any]],
    terrain: dict[str, dict[str, Any]],
    verified_drainage: dict[str, dict[str, Any]],
) -> Any:
    if layer == "terrain":
        return pd.to_numeric(terrain.get(field_id, {}).get("slope_percent_p50"), errors="coerce")
    if layer == "drainage":
        return verified_drainage.get(field_id, {}).get("drainage_class")
    if field_id not in soil:
        return None
    if layer == "organic_matter":
        value = pd.to_numeric(soil[field_id].get("avg_om_pct"), errors="coerce")
        return float(value) if pd.notna(value) else None
    return None


def _hex_blend(start: str, end: str, fraction: float) -> str:
    fraction = min(1.0, max(0.0, fraction))
    left = tuple(int(start[i : i + 2], 16) for i in (1, 3, 5))
    right = tuple(int(end[i : i + 2], 16) for i in (1, 3, 5))
    rgb = tuple(round(a + (b - a) * fraction) for a, b in zip(left, right))
    return "#%02x%02x%02x" % rgb


def _polygon_outer_rings(geometry_data: dict[str, Any]) -> list[list[list[float]]]:
    geometry = shape(geometry_data)
    if geometry.geom_type == "Polygon":
        return [list(geometry.exterior.coords)]
    if geometry.geom_type == "MultiPolygon":
        return [list(polygon.exterior.coords) for polygon in geometry.geoms]
    return []


def field_map_figure(data: FarmData, layer: str = "drainage", included_fields: list[str] | None = None) -> go.Figure:
    summaries = _soil_summary_by_field(data)
    terrain = _terrain_by_field(data)
    verified_drainage = _verified_drainage_by_field(data)
    selected = set(data.fields if included_fields is None else included_fields)
    if not selected:
        return _empty_figure("No fields meet the selected coverage filter.", height=560)
    if not selected:
        return _empty_figure("No fields meet the selected coverage filter.", height=560)
    numeric_values = [
        _value_for_layer(field_id, layer, summaries, terrain, verified_drainage)
        for field_id in data.fields
        if _value_for_layer(field_id, layer, summaries, terrain, verified_drainage) is not None
    ]
    numeric_values = [float(value) for value in numeric_values if isinstance(value, (int, float, np.number)) and math.isfinite(float(value))]
    minimum = min(numeric_values) if numeric_values else 0.0
    maximum = max(numeric_values) if numeric_values else 1.0
    center_lats: list[float] = []
    center_lons: list[float] = []
    fig = go.Figure()

    for field_id in data.fields:
        if field_id not in selected or field_id not in data.boundaries:
            continue
        feature = data.boundaries[field_id]
        props = feature.get("properties") or {}
        geom = shape(feature["geometry"])
        centroid = geom.representative_point()
        center_lons.append(centroid.x)
        center_lats.append(centroid.y)
        value = _value_for_layer(field_id, layer, summaries, terrain, verified_drainage)
        if value is None or (isinstance(value, (float, np.floating)) and not math.isfinite(float(value))):
            fill = COLORS["missing"]
            display = "No data available"
        elif layer == "drainage":
            display = str(value)
            lower = display.lower()
            fill = COLORS["wet"] if "poorly drained" in lower else "#0e7490"
        else:
            display = f"{float(value):.2f} " + ("%" if layer == "organic_matter" else "% slope")
            fraction = 0.5 if maximum == minimum else (float(value) - minimum) / (maximum - minimum)
            fill = _hex_blend("#fef3c7", "#166534" if layer == "organic_matter" else "#6d28d9", fraction)
        acreage = data.acreage_by_field.get(field_id)
        field_hover = (
            f"<b>{field_display_name(data, field_id)}</b><br>Layer: {display}"
            + (f"<br>Area: {acreage:.1f} acres" if acreage is not None else "<br>Area: unavailable")
            + f"<br>County: {props.get('county', 'not recorded')}"
        )
        for ring in _polygon_outer_rings(feature["geometry"]):
            fig.add_trace(
                go.Scattermap(
                    lon=[point[0] for point in ring],
                    lat=[point[1] for point in ring],
                    mode="lines",
                    fill="toself",
                    fillcolor=fill,
                    line={"color": "#334155", "width": 1},
                    name=field_display_name(data, field_id),
                    showlegend=False,
                    customdata=[[field_display_name(data, field_id), field_hover] for _ in ring],
                    hovertemplate="%{customdata[1]}<extra></extra>",
                )
            )
    if center_lats:
        center = {"lat": float(np.mean(center_lats)), "lon": float(np.mean(center_lons))}
    else:
        center = {"lat": 42.0, "lon": -93.5}
    fig.update_layout(
        title={
            "drainage": "Field boundaries • SSURGO drainage class",
            "organic_matter": "Field boundaries • SSURGO organic matter",
            "terrain": "Field boundaries • median terrain slope",
        }.get(layer, "Field boundaries • available field indicator"),
        map={"style": "white-bg", "center": center, "zoom": 7},
        height=560,
        margin={"l": 5, "r": 5, "t": 60, "b": 5},
        paper_bgcolor="white",
    )
    return fig


def _map_legend(data: FarmData, layer: str) -> html.Div:
    soil_all = _soil_summary_by_field(data)
    soil = {field_id: soil_all[field_id] for field_id in data.fields if field_id in soil_all}
    terrain = _terrain_by_field(data)

    def swatch(color: str, label: str) -> html.Span:
        return html.Span(
            [html.Span(className="legend-swatch", style={"backgroundColor": color}), label],
            className="legend-item",
        )

    if layer == "drainage":
        items = [
            swatch(COLORS["wet"], "Poorly drained"),
            swatch("#0e7490", "Other verified drainage class"),
            swatch(COLORS["missing"], "Unverified / unavailable"),
        ]
    else:
        source = terrain if layer == "terrain" else soil
        key = "slope_percent_p50" if layer == "terrain" else "avg_om_pct"
        values: list[float] = []
        for row in source.values():
            number = pd.to_numeric(row.get(key), errors="coerce")
            if pd.notna(number) and math.isfinite(float(number)):
                values.append(float(number))
        unit = "% slope" if layer == "terrain" else "% organic matter"
        low = f"{min(values):.2f}" if values else "n/a"
        high = f"{max(values):.2f}" if values else "n/a"
        start, end = ("#fef3c7", "#6d28d9") if layer == "terrain" else ("#fef3c7", "#166534")
        items = [
            swatch(start, f"Lower ({low} {unit})"),
            swatch(end, f"Higher ({high} {unit})"),
            swatch(COLORS["missing"], "No data available"),
        ]
    return html.Div(items, className="map-legend")


def _executive_callout(data: FarmData) -> Any:
    verified = _verified_drainage_by_field(data)
    poor_fields = [
        field_id
        for field_id, evidence in verified.items()
        if "poorly drained" in str(evidence.get("drainage_class", "")).casefold()
    ]
    display_names = [field_display_name(data, field_id) for field_id in poor_fields]
    if not display_names:
        return None
    numbered_fields = [
        name.removeprefix("Field ").strip()
        for name in display_names
        if name.startswith("Field ") and name.removeprefix("Field ").strip().isdigit()
    ]
    if len(numbered_fields) == len(display_names) and numbered_fields:
        if len(numbered_fields) == 1:
            field_list = f"Field {numbered_fields[0]}"
        else:
            field_list = (
                f"Fields {', '.join(numbered_fields[:-1])} and {numbered_fields[-1]}"
            )
    else:
        field_list = ", ".join(display_names) if display_names else "No verified fields"

    coverage = data.coverage()
    return html.Div(
        [
            html.H2("CHECK FIELD CONDITIONS BEFORE ENTRY ⚠️"),
            html.P(
                f"{field_list} · SSURGO drainage class: Poorly drained",
                className="executive-callout-fields",
            ),
            html.P(
                [
                    html.Strong("Action: "),
                    "Check soil moisture and trafficability before sending heavy equipment into the field. "
                    "If conditions are too wet, wait for the soil to dry or keep traffic to established lanes.",
                ]
            ),
            html.P(
                [
                    html.Strong("Why: "),
                    "Heavy traffic on wet soil increases compaction risk. Integrated Crop Management",
                ]
            ),
            html.P(
                [
                    html.Strong("Data note: "),
                    "This is a soil-survey screening flag, not a live moisture reading. "
                    f"Drainage information is available for {coverage['drainage_verified']} "
                    f"of {coverage['fields']} fields.",
                ],
                className="executive-callout-note",
            ),
        ],
        className="executive-callout",
        role="note",
    )


def _summary_cards(data: FarmData, field_id: str | None = None) -> list[Any]:
    coverage = data.coverage()
    if field_id:
        acres = data.acreage_by_field.get(field_id)
        rotation = _rotation_records(data)
        row = rotation[rotation["field_id"].eq(field_id)]
        record = row.iloc[0].to_dict() if not row.empty else {}
        weather = (
            data.weather[data.weather["field_id"].eq(field_id)]
            if not data.weather.empty and "field_id" in data.weather
            else pd.DataFrame()
        )
        weather_dates = (
            int(weather["date"].nunique())
            if not weather.empty and "date" in weather
            else 0
        )
        ndvi_scenes = (
            int(data.ndvi_summary[data.ndvi_summary["field_id"].eq(field_id)]["date"].nunique())
            if not data.ndvi_summary.empty
            else 0
        )
        overlay = data.ndvi_overlays.get(field_id)
        soil_row = _soil_summary_by_field(data).get(field_id, {})
        terrain_row = _terrain_by_field(data).get(field_id)
        drainage = _verified_drainage_by_field(data).get(field_id)
        history = record.get("sequence", [])
        cards = [
            ("Field", field_display_name(data, field_id)),
            ("Validated area", f"{acres:,.1f} acres" if acres is not None else "Unavailable"),
            (
                "Most recent CDL crop",
                f"{history[-1]} • 2023" if history else "Unavailable",
            ),
            (
                "Rotation history",
                f"Corn {record.get('corn_years', '—')} / Soy {record.get('soybean_years', '—')} years"
                if history
                else "Unavailable",
            ),
            (
                "Weather coverage",
                f"{weather_dates:,} daily records" if weather_dates else "Unavailable",
            ),
            (
                "Terrain coverage",
                (
                    _terrain_conditioning_label(terrain_row.get("conditioning_status"))
                    if terrain_row
                    else "No terrain summary"
                ),
            ),
            (
                "NDVI map / history",
                (
                    f"{overlay['sensor'].title()} {overlay['scene_date'].isoformat()} · "
                    f"{ndvi_scenes} shared scenes"
                    if overlay
                    else "Unavailable for this field"
                ),
            ),
            (
                "SSURGO map / summary",
                (
                    f"{drainage['drainage_class']} · numeric summary"
                    if drainage and soil_row
                    else (
                        f"Map units available · no verified summary"
                        if field_id in data.soil_map_fields
                        else "Unavailable for this field"
                    )
                ),
            ),
        ]
    else:
        total = (
            f"{sum(data.acreage_by_field.values()):,.1f} acres"
            if data.acreage_valid
            else f"Unavailable ({len(data.acreage_by_field)}/{len(data.fields)} valid boundaries)"
        )
        cards = [
            ("Fields", f"{coverage['fields']}"),
            ("Validated acreage", total),
            ("NDVI map overlay", f"{coverage['ndvi_overlay']}/{coverage['fields']} fields"),
        ]
    return [
        html.Div(
            [html.Div(label, className="kpi-label"), html.Div(value, className="kpi-value")],
            className="kpi-card",
        )
        for label, value in cards
    ]


def _leaflet_boundary_style(selected: bool = False) -> dict[str, Any]:
    return {
        "color": "#ffe45e" if selected else "#ffffff",
        "weight": 5 if selected else 3,
        "opacity": 1,
        "fillColor": "#ffe45e" if selected else "#f8fafc",
        "fillOpacity": 0.22 if selected else 0.06,
    }


def _soil_color(mukey: str) -> str:
    hash_value = 0
    for char in str(mukey):
        hash_value = (hash_value * 31 + ord(char)) & 0xFFFFFFFF
    if hash_value >= 0x80000000:
        hash_value -= 0x100000000
    return f"hsl({abs(hash_value) % 360} 58% 58%)"


def _soil_map_overlay(
    data: FarmData,
    enabled: bool,
    included_fields: list[str] | None = None,
) -> list[Any]:
    if not enabled or not data.soil_map_features:
        return []
    included = set(data.fields if included_fields is None else included_fields)
    features: list[dict[str, Any]] = []
    for feature in data.soil_map_features:
        if feature.get("properties", {}).get("field_id") not in included:
            continue
        features.append(feature)
    return [
        dl.GeoJSON(
            data={"type": "FeatureCollection", "features": [feature]},
            options={"smoothFactor": 0},
            style={
                "color": "#17251d",
                "weight": 0.7,
                "fillColor": _soil_color(str(feature.get("properties", {}).get("mukey") or "unknown")),
                "fillOpacity": 0.58,
            },
            interactive=False,
            attribution="Soil polygons: USDA NRCS SSURGO",
        )
        for feature in features
    ]


def _field_collection(data: FarmData) -> dict[str, Any]:
    return {
        "type": "FeatureCollection",
        "features": [data.boundaries[field_id] for field_id in data.fields if field_id in data.boundaries],
    }


def _map_bounds(
    data: FarmData,
    field_id: str | None = None,
    included_fields: list[str] | None = None,
) -> list[list[float]] | None:
    chosen = [field_id] if field_id else (
        data.fields if included_fields is None else included_fields
    )
    bounds = [
        shape(data.boundaries[fid]["geometry"]).bounds
        for fid in chosen
        if fid in data.boundaries
    ]
    if not bounds:
        return None
    west = min(item[0] for item in bounds)
    south = min(item[1] for item in bounds)
    east = max(item[2] for item in bounds)
    north = max(item[3] for item in bounds)
    return [[south, west], [north, east]]


def _field_labels(data: FarmData, included_fields: list[str] | None = None) -> list[Any]:
    labels = []
    for field_id in data.fields if included_fields is None else included_fields:
        feature = data.boundaries.get(field_id)
        if not feature:
            continue
        point = shape(feature["geometry"]).representative_point()
        labels.append(
            dl.DivMarker(
                position=[point.y, point.x],
                interactive=False,
                iconOptions={
                    "html": f"<span>{field_display_name(data, field_id)}</span>",
                    "className": "field-label-marker",
                    "iconSize": [70, 24],
                    "iconAnchor": [35, 12],
                    "popupAnchor": [0, -12],
                },
            )
        )
    return labels


def _visible_map_fields(data: FarmData, wet_only: bool) -> list[str]:
    eligible = set(data.wet_fields) if wet_only else set(data.fields)
    return [field_id for field_id in data.fields if field_id in eligible and field_id in data.boundaries]


def _field_hover_tooltip(data: FarmData, field_id: str) -> Any:
    insights = _field_action_summaries(data, field_id)
    if not insights:
        return None
    return dl.Tooltip(
        [
            html.Strong(f"{field_display_name(data, field_id)} • Field insights"),
            html.Ul(
                [html.Li(item) for item in insights],
                className="field-hover-list",
            ),
        ],
        direction="top",
        sticky=True,
        className="field-hover-tooltip",
    )


def _field_map_layers(
    data: FarmData, included_fields: list[str], selected_field: str | None
) -> list[Any]:
    boundaries = [
        dl.GeoJSON(
            id={"type": "field-boundary", "field": field_id},
            data={"type": "FeatureCollection", "features": [data.boundaries[field_id]]},
            options={"smoothFactor": 0},
            style=_leaflet_boundary_style(field_id == selected_field),
            zoomToBounds=False,
            bubblingMouseEvents=False,
            children=_field_hover_tooltip(data, field_id),
        )
        for field_id in included_fields
    ]
    return [*boundaries, *_field_labels(data, included_fields)]


def _ndvi_map_overlays(
    data: FarmData,
    enabled: bool,
    included_fields: list[str] | None = None,
) -> list[Any]:
    if not enabled:
        return []
    return [
        dl.ImageOverlay(
            url=overlay["url"],
            bounds=overlay["bounds"],
            opacity=0.82,
            interactive=False,
            attribution=f"{overlay['sensor'].title()} NDVI • {overlay['scene_date'].isoformat()}",
        )
        for field_id, overlay in sorted(data.ndvi_overlays.items())
        if included_fields is None or field_id in included_fields
    ]


def _leaflet_map_state(
    data: FarmData,
    enabled: set[str],
    visible_fields: list[str],
    selected_field: str | None,
    fit_bounds: bool,
) -> str:
    return json.dumps(
        {
            "fields": [
                data.boundaries[field_id]
                for field_id in data.fields
                if field_id in data.boundaries
            ],
            "labels": {
                field_id: [
                    shape(data.boundaries[field_id]["geometry"]).representative_point().y,
                    shape(data.boundaries[field_id]["geometry"]).representative_point().x,
                    field_display_name(data, field_id),
                ]
                for field_id in data.fields
                if field_id in data.boundaries
            },
            "soils": [
                feature
                for feature in data.soil_map_features
                if feature.get("properties", {}).get("field_id") in visible_fields
            ] if "soil" in enabled else [],
            "ndvi": [
                {"field_id": field_id, **overlay}
                for field_id, overlay in sorted(data.ndvi_overlays.items())
                if "ndvi" in enabled
                and (not ("wet" in enabled) or field_id in visible_fields)
            ],
            "visible_fields": visible_fields,
            "selected_field": selected_field,
            "bounds": _map_bounds(
                data,
                selected_field if selected_field and "wet" not in enabled else None,
                visible_fields if "wet" in enabled or fit_bounds else None,
            ),
            "fit_bounds": fit_bounds,
        },
        separators=(",", ":"),
        default=str,
    )


def _field_from_map_click(data: FarmData, click_data: dict[str, Any] | None) -> str | None:
    if not click_data:
        return None
    latlng = click_data.get("latlng")
    if not isinstance(latlng, (list, tuple)) or len(latlng) < 2:
        return None
    point = Point(float(latlng[1]), float(latlng[0]))
    for field_id in data.fields:
        feature = data.boundaries.get(field_id)
        if feature and shape(feature["geometry"]).covers(point):
            return field_id
    return None


def _field_table(data: FarmData, included: list[str]) -> html.Div:
    rotation = _rotation_records(data).set_index("field_id", drop=False)
    soil = _soil_summary_by_field(data)
    terrain = _terrain_by_field(data)
    verified_drainage = _verified_drainage_by_field(data)
    head = html.Thead(
        html.Tr(
            [
                html.Th(col)
                for col in (
                    "Field",
                    "Rotation history",
                    "Historical next-crop heuristic",
                    "Weather",
                    "NDVI",
                    "SSURGO source",
                    "Verified drainage",
                    "Numeric soil summary",
                    "Terrain summary",
                )
            ]
        )
    )
    rows = []
    for field_id in included:
        r = rotation.loc[field_id] if field_id in rotation.index else {}
        soil_row = soil.get(field_id, {})
        terrain_row = terrain.get(field_id, {})
        ndvi_count = int(data.ndvi_summary[data.ndvi_summary["field_id"].eq(field_id)]["date"].nunique()) if not data.ndvi_summary.empty else 0
        history = len(r.get("sequence", [])) if hasattr(r, "get") else 0
        weather_rows = (
            data.weather[data.weather["field_id"].eq(field_id)]
            if not data.weather.empty and "field_id" in data.weather
            else pd.DataFrame()
        )
        weather_dates = (
            int(weather_rows["date"].nunique())
            if not weather_rows.empty and "date" in weather_rows
            else 0
        )
        if weather_dates:
            weather_text = f"{weather_dates} daily records"
        else:
            weather_text = "No weather data"
        if ndvi_count:
            ndvi_text = f"{ndvi_count} comparable scenes"
        elif field_id in data.ndvi_fields:
            ndvi_text = "Raster assets; not in comparison"
        else:
            ndvi_text = "No NDVI assets"
        drainage_evidence = verified_drainage.get(field_id)
        drainage_text = (
            drainage_evidence["drainage_class"]
            if drainage_evidence
            else "Unverified / unavailable"
        )
        soil_text = "Numeric SSURGO metrics available" if soil_row else "No numeric summary"
        if terrain_row:
            slope = pd.to_numeric(terrain_row.get("slope_percent_p50"), errors="coerce")
            slope_text = f"{float(slope):.2f}% median slope" if pd.notna(slope) else "Summary available"
            conditioning = _terrain_conditioning_label(terrain_row.get("conditioning_status"))
            terrain_text = f"{slope_text}; {conditioning}"
            if conditioning != "Complete":
                terrain_text += " — interpret slope/elevation cautiously"
        else:
            terrain_text = "No terrain summary"
        rows.append(
            html.Tr(
                [
                    html.Td(field_display_name(data, field_id)),
                    html.Td(
                        f"{history} years • Corn {r.get('corn_years', '—')} / Soy {r.get('soybean_years', '—')}"
                        if history
                        else "No rotation history"
                    ),
                    html.Td(
                        f"{r.get('next_crop')} (heuristic)"
                        if r.get("next_crop") and pd.notna(r.get("next_crop"))
                        else "Unavailable"
                    ),
                    html.Td(weather_text),
                    html.Td(ndvi_text),
                    html.Td(
                        "SSURGO source file"
                        if field_id in data.soil_source_fields
                        else "No SSURGO source file"
                    ),
                    html.Td(drainage_text),
                    html.Td(soil_text),
                    html.Td(terrain_text),
                ]
            )
        )
    return html.Div(
        html.Table([head, html.Tbody(rows)], className="field-table"),
        className="field-table-container",
    )


def _detail_panel(data: FarmData, field_id: str | None) -> Any:
    if not field_id:
        return html.Div("Select a field to view its field-level evidence.", className="empty-detail")
    field_id = normalize_id(field_id)
    if field_id not in data.fields:
        return html.Div("Selected field is not in this farm's inventory.", className="empty-detail")
    soil = _soil_summary_by_field(data).get(field_id)
    terrain = _terrain_by_field(data).get(field_id)
    rotation = _rotation_records(data).set_index("field_id", drop=False)
    r = rotation.loc[field_id] if field_id in rotation.index else {}
    acreage = data.acreage_by_field.get(field_id)
    drainage_evidence = _verified_drainage_by_field(data).get(field_id)
    metrics = []
    if soil:
        metrics.extend(
            [
                ("Organic matter", f"{float(soil['avg_om_pct']):.2f}%" if pd.notna(pd.to_numeric(soil.get("avg_om_pct"), errors="coerce")) else "Unavailable"),
                ("Soil pH", f"{float(soil['avg_ph']):.2f}" if pd.notna(pd.to_numeric(soil.get("avg_ph"), errors="coerce")) else "Unavailable"),
                ("Available water storage", f"{float(soil['total_aws_inches']):.2f} inches" if pd.notna(pd.to_numeric(soil.get("total_aws_inches"), errors="coerce")) else "Unavailable"),
                ("Dominant soil", soil.get("dominant_soil", "Unavailable")),
            ]
        )
    else:
        metrics.append(("Soil summary", "No summarized SSURGO metrics; unknown does not mean low risk."))
    metrics.append(
        (
            "Verified SSURGO drainage",
            drainage_evidence["drainage_class"]
            if drainage_evidence
            else "Unverified / unavailable; no drainage conclusion assigned",
        )
    )
    if terrain:
        conditioning_label = _terrain_conditioning_label(
            terrain.get("conditioning_status")
        )
        metrics.extend(
            [
                ("Median terrain slope", f"{float(terrain['slope_percent_p50']):.2f}%" if pd.notna(pd.to_numeric(terrain.get("slope_percent_p50"), errors="coerce")) else "Unavailable"),
                ("Elevation range", f"{float(terrain['elevation_min_m']):.1f}–{float(terrain['elevation_max_m']):.1f} m" if pd.notna(pd.to_numeric(terrain.get("elevation_min_m"), errors="coerce")) and pd.notna(pd.to_numeric(terrain.get("elevation_max_m"), errors="coerce")) else "Unavailable"),
                ("Terrain conditioning", conditioning_label),
            ]
        )
        if conditioning_label != "Complete":
            metrics.append(
                (
                    "How to interpret terrain",
                    "Conditioning was unavailable or incomplete, so slope and elevation may include uncorrected surface artifacts. "
                    "Treat these summaries as preliminary; do not use them for drainage or engineering decisions.",
                )
            )
    else:
        metrics.append(("Terrain summary", "No terrain summary available; no terrain conclusion is assigned."))
    scene_count = (
        int(data.ndvi_summary[data.ndvi_summary["field_id"].eq(field_id)]["date"].nunique())
        if not data.ndvi_summary.empty
        else 0
    )
    metrics.extend(
        [
            ("Validated area", f"{acreage:.1f} acres" if acreage is not None else "Unavailable"),
            ("Crop history", " → ".join(r.get("sequence", [])) if isinstance(r, dict) or hasattr(r, "get") else "Unavailable"),
            ("Historical next-crop suggestion", f"{r.get('next_crop')} (heuristic; verify newer records)" if r.get("next_crop") and pd.notna(r.get("next_crop")) else "Unavailable"),
            (
                "Comparable NDVI season",
                f"{scene_count} usable {data.ndvi_sensor} scenes in {data.ndvi_year}"
                if scene_count
                else "No comparable NDVI summary",
            ),
        ]
    )
    rows = [html.Tr([html.Th(label), html.Td(value)]) for label, value in metrics]
    source_evidence = None
    if drainage_evidence:
        source_evidence = html.Div(
            [
                html.H4("SSURGO source trace for dominant component"),
                html.P(
                    f"Summary dominant soil {drainage_evidence['dominant_soil']!r} and "
                    f"drainage class {drainage_evidence['drainage_class']!r} match "
                    "the following full SSURGO component/horizon rows:"
                ),
                html.Table(
                    [
                        html.Thead(
                            html.Tr(
                                [
                                    html.Th(column)
                                    for column in ("mukey", "component", "component share (%)", "drainage class", "horizon top (cm)", "horizon bottom (cm)")
                                ]
                            )
                        ),
                        html.Tbody(
                            [
                                html.Tr(
                                    [
                                        html.Td(row.get("mukey", "—")),
                                        html.Td(row.get("compname", "—")),
                                        html.Td(row.get("comppct_r", "—")),
                                        html.Td(row.get("drainagecl", "—")),
                                        html.Td(row.get("hzdept_r", "—")),
                                        html.Td(row.get("hzdepb_r", "—")),
                                    ]
                                )
                                for row in drainage_evidence["rows"]
                            ]
                        ),
                    ],
                    className="field-table",
                ),
            ],
            className="source-evidence",
        )
    wet_note = (
        html.Div(
            "Field evidence flags poor drainage. Before heavy equipment enters, check actual field conditions; avoid traffic on wet soil where practical. This data is a screening prompt, not a real-time soil-moisture measurement.",
            className="action-callout",
        )
        if field_id in data.wet_fields
        else html.Div(
            "This field does not have a verified poorly-drained summary in the current data. Do not interpret missing or different drainage evidence as proof the field is dry.",
            className="neutral-callout",
        )
    )
    wet_comparison = (
        html.Div(
            [
                html.H4("Wet-field comparison"),
                html.P(
                    "Both verified poorly drained fields are compared below. Organic matter is %, "
                    "pH is unitless, and available water storage is inches; only the two fields "
                    "with SSURGO summaries are represented. These are pipeline-provided SSURGO "
                    "field summaries, not a score recomputed by this app: organic matter describes "
                    "soil organic material, pH describes acidity/alkalinity, and available water "
                    "storage estimates plant-available water held in the soil profile. None measures "
                    "current field moisture or independently establishes soil health.",
                    className="section-note",
                ),
                html.Table(
                    [
                        html.Thead(
                            html.Tr(
                                [
                                    html.Th(label)
                                    for label in (
                                        "Field",
                                        "SSURGO drainage",
                                        "Organic matter (%)",
                                        "pH",
                                        "Available water (in)",
                                        "Median slope (%)",
                                        "Terrain conditioning",
                                    )
                                ]
                            )
                        ),
                        html.Tbody(
                            [
                                html.Tr(
                                    [
                                         html.Td(field_display_name(data, wet_id)),
                                        html.Td(_soil_summary_by_field(data).get(wet_id, {}).get("drainage_class", "Unavailable")),
                                        html.Td(_format_metric(_soil_summary_by_field(data).get(wet_id, {}).get("avg_om_pct"), ".2f")),
                                        html.Td(_format_metric(_soil_summary_by_field(data).get(wet_id, {}).get("avg_ph"), ".2f")),
                                        html.Td(_format_metric(_soil_summary_by_field(data).get(wet_id, {}).get("total_aws_inches"), ".2f")),
                                        html.Td(_format_metric(_terrain_by_field(data).get(wet_id, {}).get("slope_percent_p50"), ".2f")),
                                         html.Td(
                                             _terrain_conditioning_label(
                                                 _terrain_by_field(data).get(wet_id, {}).get("conditioning_status")
                                             )
                                             if wet_id in _terrain_by_field(data)
                                             else "No terrain summary"
                                         ),
                                    ]
                                )
                                for wet_id in data.wet_fields
                            ]
                        ),
                    ],
                    className="field-table",
                ),
            ]
        )
        if field_id in data.wet_fields
        else None
    )
    return html.Div(
        [
            html.H3(f"Field detail: {field_display_name(data, field_id)}"),
            html.Table([html.Tbody(rows)], className="field-table detail-table"),
            source_evidence,
            wet_note,
            wet_comparison,
        ],
        className="detail-panel",
    )


def _field_action_summaries(data: FarmData, field_id: str) -> list[str]:
    """Summarize only field findings supported by records that are present."""
    actions: list[str] = []
    drainage = _verified_drainage_by_field(data).get(field_id)
    if drainage:
        if "poorly drained" in drainage["drainage_class"].casefold():
            actions.append(
                "Mapped drainage is poorly drained; check actual ground conditions before fieldwork."
            )
        else:
            actions.append(
                f"Mapped drainage is {drainage['drainage_class'].lower()}; this describes the soil survey, not current field conditions."
            )
    soil = _soil_summary_by_field(data).get(field_id)
    if soil:
        soil_values = []
        for key, label, unit in (
            ("avg_om_pct", "organic matter", "%"),
            ("avg_ph", "pH", ""),
            ("total_aws_inches", "available water storage", " in"),
        ):
            value = pd.to_numeric(soil.get(key), errors="coerce")
            if pd.notna(value) and math.isfinite(float(value)):
                soil_values.append(f"{label} {float(value):.2f}{unit}")
        if soil_values:
            actions.append("SSURGO summary: " + ", ".join(soil_values) + ".")

    ndvi = _ndvi_field_frame(data, field_id)
    if not ndvi.empty:
        first = ndvi.iloc[0]
        last = ndvi.iloc[-1]
        if len(ndvi) > 1:
            delta = float(last["mean_ndvi"] - first["mean_ndvi"])
            direction = "rose" if delta > 0 else "fell" if delta < 0 else "was unchanged"
            actions.append(
                f"Mean NDVI {direction} by {abs(delta):.3f} from {first['date']:%b %d} to {last['date']:%b %d}; compare this pattern with field observations."
            )
        else:
            actions.append(
                f"Mean NDVI was {float(last['mean_ndvi']):.3f} on {last['date']:%b %d}; only one comparable scene is available."
            )
    rotation = _rotation_records(data)
    rows = rotation[rotation["field_id"].eq(field_id)]
    if not rows.empty:
        sequence = rows.iloc[0].get("sequence") or []
        if sequence:
            actions.append(
                "Recorded crop history: " + " → ".join(sequence) + "."
            )
        next_crop = rows.iloc[0].get("next_crop")
        if pd.notna(next_crop) and str(next_crop).strip():
            actions.append(f"Historical rotation heuristic lists {next_crop} next.")
    if not data.weather.empty and "field_id" in data.weather:
        weather = data.weather[data.weather["field_id"].eq(field_id)]
        if not weather.empty and "date" in weather:
            weather_dates = pd.to_datetime(weather["date"], errors="coerce").dropna()
            if not weather_dates.empty:
                actions.append(
                    f"Weather records cover {weather_dates.min():%Y-%m-%d} to {weather_dates.max():%Y-%m-%d}."
                )
    return actions


def _ndvi_field_frame(data: FarmData, field_id: str) -> pd.DataFrame:
    if data.ndvi_summary.empty or not {"field_id", "date", "mean_ndvi"}.issubset(
        data.ndvi_summary.columns
    ):
        return pd.DataFrame(columns=["date", "mean_ndvi"])
    frame = data.ndvi_summary[data.ndvi_summary["field_id"].eq(field_id)].copy()
    frame["date"] = pd.to_datetime(frame["date"], errors="coerce")
    frame["mean_ndvi"] = pd.to_numeric(frame["mean_ndvi"], errors="coerce")
    return (
        frame.dropna(subset=["date", "mean_ndvi"])
        .sort_values("date")
        .groupby("date", as_index=False)["mean_ndvi"]
        .mean()
    )


def _ssurgo_insights(data: FarmData, field_id: str | None) -> Any:
    summaries = _soil_summary_by_field(data)
    verified = _verified_drainage_by_field(data)
    available = [item for item in data.fields if item in summaries]
    if field_id and field_id not in summaries and field_id not in verified:
        return None
    if not field_id and not available and not verified:
        return None

    insights: list[str] = []
    metrics = (
        ("avg_om_pct", "Organic matter", "%"),
        ("avg_ph", "pH", ""),
        ("total_aws_inches", "Available water storage", " in"),
    )
    if field_id:
        current = summaries.get(field_id, {})
        peers = [item for item in available if item != field_id]
        for key, label, unit in metrics:
            value = pd.to_numeric(current.get(key), errors="coerce")
            if pd.isna(value) or not math.isfinite(float(value)):
                continue
            peer_values = pd.Series(
                [
                    pd.to_numeric(summaries[item].get(key), errors="coerce")
                    for item in peers
                ],
                dtype="float64",
            ).dropna()
            if not peer_values.empty:
                median = float(peer_values.median())
                relation = "above" if float(value) > median else "below" if float(value) < median else "at"
                insights.append(
                    f"{label}: {float(value):.2f}{unit}; {relation} the other summarized fields' median ({median:.2f}{unit}, n={len(peer_values)})."
                )
            else:
                insights.append(f"{label}: {float(value):.2f}{unit}; no peer summary is available for comparison.")
        drainage = verified.get(field_id)
        if drainage:
            soil_counts = pd.Series(
                [
                    verified.get(item, {}).get("drainage_class")
                    for item in data.fields
                ]
            ).dropna().value_counts()
            count = int(soil_counts.get(drainage["drainage_class"], 1))
            insights.append(
                f"Mapped drainage is {drainage['drainage_class'].lower()} ({count} of {int(soil_counts.sum())} fields with verified classes)."
            )
    else:
        for key, label, unit in metrics:
            values = pd.Series(
                [pd.to_numeric(summaries[item].get(key), errors="coerce") for item in available],
                dtype="float64",
            ).dropna()
            if values.empty:
                continue
            insights.append(
                f"{label} ranges from {values.min():.2f}{unit} to {values.max():.2f}{unit} across {len(values)} summarized fields (median {values.median():.2f}{unit})."
            )
        drainage_counts = pd.Series(
            [
                item.get("drainage_class")
                for item in verified.values()
            ]
        ).value_counts()
        if not drainage_counts.empty:
            most_common = str(drainage_counts.index[0])
            insights.append(
                f"Verified mapped drainage is most often {most_common.lower()} ({int(drainage_counts.iloc[0])} fields)."
            )
    if not insights:
        return None
    return html.Div(
        [html.Strong("Insights"), html.Ul([html.Li(item) for item in insights])],
        className="insight-callout",
    )


def _ndvi_insights(data: FarmData, field_id: str | None) -> Any:
    fields = [field_id] if field_id else data.fields
    series = {item: _ndvi_field_frame(data, item) for item in fields}
    series = {item: frame for item, frame in series.items() if not frame.empty}
    if not series:
        return None

    insights: list[str] = []
    if field_id:
        frame = series[field_id]
        first, last = frame.iloc[0], frame.iloc[-1]
        if len(frame) > 1:
            change = float(last["mean_ndvi"] - first["mean_ndvi"])
            direction = "increased" if change > 0 else "decreased" if change < 0 else "was unchanged"
            insights.append(
                f"Mean NDVI {direction} from {float(first['mean_ndvi']):.3f} on {first['date']:%b %d} to {float(last['mean_ndvi']):.3f} on {last['date']:%b %d} (change {change:+.3f})."
            )
            peak = frame.loc[frame["mean_ndvi"].idxmax()]
            low = frame.loc[frame["mean_ndvi"].idxmin()]
            insights.append(
                f"Within the observed dates, the highest mean was {float(peak['mean_ndvi']):.3f} ({peak['date']:%b %d}) and the lowest was {float(low['mean_ndvi']):.3f} ({low['date']:%b %d})."
            )
        else:
            insights.append(
                f"Mean NDVI was {float(last['mean_ndvi']):.3f} on {last['date']:%b %d}; one scene does not show a trend."
            )
        same_date = data.ndvi_summary.copy()
        same_date["date"] = pd.to_datetime(same_date["date"], errors="coerce")
        same_date["mean_ndvi"] = pd.to_numeric(same_date["mean_ndvi"], errors="coerce")
        peers = same_date[
            same_date["date"].eq(last["date"])
            & same_date["field_id"].isin(data.fields)
            & ~same_date["field_id"].eq(field_id)
        ]["mean_ndvi"].dropna()
        if not peers.empty:
            peer_median = float(peers.median())
            position = "above" if float(last["mean_ndvi"]) > peer_median else "below" if float(last["mean_ndvi"]) < peer_median else "at"
            insights.append(
                f"On {last['date']:%b %d}, this field's mean was {position} the other imaged fields' median ({peer_median:.3f}; n={len(peers)})."
            )
    else:
        date_means = pd.concat(
            [frame.assign(field_id=item) for item, frame in series.items()],
            ignore_index=True,
        ).groupby("date")["mean_ndvi"].median()
        if len(date_means) > 1:
            first_date, last_date = date_means.index[0], date_means.index[-1]
            change = float(date_means.iloc[-1] - date_means.iloc[0])
            direction = "increased" if change > 0 else "decreased" if change < 0 else "was unchanged"
            insights.append(
                f"Across represented fields, median NDVI {direction} from {float(date_means.iloc[0]):.3f} on {first_date:%b %d} to {float(date_means.iloc[-1]):.3f} on {last_date:%b %d} (change {change:+.3f})."
            )
        latest_date = max(frame["date"].max() for frame in series.values())
        latest_values = {
            item: float(frame.loc[frame["date"].eq(latest_date), "mean_ndvi"].iloc[-1])
            for item, frame in series.items()
            if frame["date"].eq(latest_date).any()
        }
        if latest_values:
            lowest = min(latest_values, key=latest_values.get)
            highest = max(latest_values, key=latest_values.get)
            insights.append(
                f"On the latest available date ({latest_date:%b %d}), represented-field means ranged from {latest_values[lowest]:.3f} ({field_display_name(data, lowest)}) to {latest_values[highest]:.3f} ({field_display_name(data, highest)})."
            )
    if not insights:
        return None
    return html.Div(
        [
            html.Strong("Insights"),
            html.Ul([html.Li(item) for item in insights]),
            html.Small(
                "NDVI patterns describe satellite reflectance; they do not identify yield, crop health, or cause."
            ),
        ],
        className="insight-callout",
    )


def _format_metric(value: Any, format_spec: str) -> str:
    number = pd.to_numeric(value, errors="coerce")
    return format(float(number), format_spec) if pd.notna(number) and math.isfinite(float(number)) else "Unavailable"


def _overview_citation(label: str, url: str) -> Any:
    return html.A(label, href=url, target="_blank", rel="noopener noreferrer")


def _executive_overview(data: FarmData) -> Any:
    """Build a deterministic, farm-wide narrative from the dashboard's current inputs."""
    sections: list[Any] = []
    rotation_rows = _rotation_records(data).set_index("field_id", drop=False)
    source_rotation = {
        normalize_id(row.get("field_id")): row
        for row in data.rotation.to_dict("records")
        if normalize_id(row.get("field_id"))
    }
    history: list[tuple[str, list[str], int | None]] = []
    for field_id in data.fields:
        row = rotation_rows.loc[field_id] if field_id in rotation_rows.index else None
        sequence = row.get("sequence") if row is not None else []
        if not isinstance(sequence, list) or len(sequence) < 2:
            continue
        categories = [
            "corn" if "corn" in str(crop).casefold()
            else "soy" if "soy" in str(crop).casefold()
            else "other"
            for crop in sequence
        ]
        if not all(category in {"corn", "soy"} for category in categories):
            continue
        source = source_rotation.get(field_id, {})
        end_value = pd.to_numeric(source.get("history_end_year"), errors="coerce")
        start_value = pd.to_numeric(source.get("history_start_year"), errors="coerce")
        end_year = int(end_value) if pd.notna(end_value) else None
        start_year = (
            int(start_value)
            if pd.notna(start_value)
            else end_year - len(sequence) + 1
            if end_year is not None
            else None
        )
        history.append((field_id, categories, start_year))

    if history:
        alternating = [
            item for item in history
            if all(left != right for left, right in zip(item[1], item[1][1:]))
        ]
        outliers = [item for item in history if item not in alternating]
        starts = [item[2] for item in history if item[2] is not None]
        ends = [
            source_rotation[item[0]].get("history_end_year")
            for item in history
            if pd.notna(pd.to_numeric(source_rotation[item[0]].get("history_end_year"), errors="coerce"))
        ]
        end_year = int(max(pd.to_numeric(ends, errors="coerce"))) if ends else None
        period = (
            str(min(starts))
            if starts and end_year == min(starts)
            else f"{min(starts)}–{end_year}"
            if starts and end_year
            else f"{len(history[0][1])} recorded crop years"
        )
        lines = [
            f"{len(alternating)} of {len(history)} fields with usable corn/soybean sequences alternate crops in the {period} records."
        ]
        if outliers:
            exception_phrases = []
            for field_id, categories, start_year in outliers:
                runs: list[tuple[str, int, int]] = []
                run_start = 0
                for index in range(1, len(categories) + 1):
                    if index == len(categories) or categories[index] != categories[run_start]:
                        if index - run_start > 1:
                            runs.append((categories[run_start], run_start, index - run_start))
                        run_start = index
                if runs:
                    crop, index, count = max(runs, key=lambda item: item[2])
                    crop_name = "corn" if crop == "corn" else "soybeans"
                    if start_year is not None:
                        first_year = start_year + index
                        last_year = first_year + count - 1
                        run_text = f"{count} consecutive years of {crop_name} ({first_year}–{last_year})"
                    else:
                        run_text = f"{count} consecutive years of {crop_name}"
                    exception_phrases.append(f"{field_display_name(data, field_id)}: {run_text}")
                else:
                    exception_phrases.append(
                        f"{field_display_name(data, field_id)} has a sequence that does not alternate"
                    )
            lines.append(
                "Review the exception"
                + ("s" if len(exception_phrases) > 1 else "")
                + ": "
                + "; ".join(exception_phrases)
                + ". This is a prompt to check current records and management, not evidence of poor performance or a planting recommendation."
            )
        else:
            lines.append(
                "The recorded pattern is useful for planning, but does not show field-level yield or confirm what was planted after the last year in the source record."
            )
        sections.append(
            html.Div(
                [html.H3("Crop history: a planning pattern, not a prescription"), *[html.P(line) for line in lines]],
                className="executive-overview-topic",
            )
        )
    else:
        sections.append(
            html.Div(
                [html.H3("Crop history"), html.P("No usable crop-sequence history is available, so no rotation pattern is inferred.")],
                className="executive-overview-topic",
            )
        )

    soil = _soil_summary_by_field(data)
    verified_drainage = _verified_drainage_by_field(data)
    poor_fields = [
        field_id for field_id, record in verified_drainage.items()
        if "poorly drained" in record["drainage_class"].casefold()
    ]
    poor_field_names = [field_display_name(data, item) for item in poor_fields]
    poor_names = (
        poor_field_names[0]
        if len(poor_field_names) == 1
        else " and ".join(poor_field_names)
        if len(poor_field_names) == 2
        else ", ".join(poor_field_names[:-1]) + ", and " + poor_field_names[-1]
    )
    poor_subject = poor_names
    poor_verb = "have" if len(poor_fields) > 1 else "has"
    soil_paragraphs: list[Any] = []
    if poor_fields:
        soil_paragraphs.append(
            html.P(
                [
                    f"{poor_subject} {poor_verb} verified poorly drained SSURGO classifications. This is a mapped soil tendency, not a reading of current saturation or trafficability. "
                    "Check actual ground conditions before taking heavy equipment onto these fields. ",
                    _overview_citation(
                        "USDA NRCS SSURGO",
                        "https://www.nrcs.usda.gov/resources/data-and-reports/soil-survey-geographic-database-ssurgo",
                    ),
                    " · ",
                    _overview_citation(
                        "Iowa State: minimizing compaction in wet soil",
                        "https://crops.extension.iastate.edu/cropnews/2016/09/how-minimize-soil-compaction-during-harvest-reasons-avoid",
                    ),
                ]
            )
        )
    if soil:
        metric_specs = (
            ("avg_om_pct", "Organic matter", "%"),
            ("avg_ph", "pH", ""),
            ("total_aws_inches", "Estimated available water storage", " inches"),
        )
        metric_lines = []
        for key, label, unit in metric_specs:
            values = [
                (field_id, pd.to_numeric(soil[field_id].get(key), errors="coerce"))
                for field_id in data.fields
                if field_id in soil
            ]
            values = [(field_id, float(value)) for field_id, value in values if pd.notna(value) and math.isfinite(float(value))]
            if not values:
                continue
            if len(values) <= 4:
                value_text = "; ".join(
                    f"{field_display_name(data, field_id)} {value:.2f}{unit}"
                    for field_id, value in values
                )
            else:
                numeric = [value for _, value in values]
                value_text = f"{min(numeric):.2f}–{max(numeric):.2f}{unit} across {len(values)} summarized fields"
            metric_lines.append(f"{label}: {value_text}.")
        if metric_lines:
            pH_values = [
                float(pd.to_numeric(soil[field_id].get("avg_ph"), errors="coerce"))
                for field_id in data.fields
                if field_id in soil
                and pd.notna(pd.to_numeric(soil[field_id].get("avg_ph"), errors="coerce"))
                and math.isfinite(float(pd.to_numeric(soil[field_id].get("avg_ph"), errors="coerce")))
            ]
            pH_note = (
                " The summarized pH values are similar when rounded to one decimal place; that small mapped difference is not a field-specific lime decision."
                if len(pH_values) > 1 and len({round(value, 1) for value in pH_values}) == 1
                else ""
            )
            soil_paragraphs.append(
                html.P(
                    [
                        f"Numeric SSURGO summaries are available for {len(soil)} of {len(data.fields)} fields. "
                        + " ".join(metric_lines)
                        + pH_note
                        + " These are mapped/modelled summaries, not recent field samples. Available water storage estimates profile capacity; it is not water currently in the field. "
                        "Use current representative soil tests—not these map summaries alone—for fertility or lime decisions. ",
                        _overview_citation(
                            "Iowa State: interpreting soil-test results",
                            "https://crops.extension.iastate.edu/cropnews/2021/10/soil-test-interpretations-fall-fertilization-and-liming-decisions-high-fertilizer",
                        ),
                    ]
                )
            )
            if len(soil) > 1:
                soil_paragraphs.append(
                    html.P(
                        "Differences among these map summaries are not a ranking of field productivity or soil health. "
                        "Estimated water-holding capacity and mapped drainage describe different soil properties; neither tells whether a field is wet today."
                    )
                )
    else:
        soil_paragraphs.append(
            html.P(
                f"No numeric SSURGO summary is available for this farm's {len(data.fields)} fields; missing coverage is not evidence of uniform or favorable soil."
            )
        )
    sections.append(
        html.Div(
            [html.H3("Soil maps identify questions to check"), *soil_paragraphs],
            className="executive-overview-topic",
        )
    )

    ndvi = data.ndvi_summary.copy()
    if not ndvi.empty and {"field_id", "date", "mean_ndvi"}.issubset(ndvi.columns):
        ndvi["date"] = pd.to_datetime(ndvi["date"], errors="coerce")
        ndvi["mean_ndvi"] = pd.to_numeric(ndvi["mean_ndvi"], errors="coerce")
        ndvi = ndvi.dropna(subset=["date", "mean_ndvi"])
        ndvi = ndvi[ndvi["field_id"].isin(data.fields)]
    if ndvi.empty:
        ndvi_children = [
            html.H3("Satellite readings are seasonal signals, not crop diagnoses"),
            html.P("No comparable NDVI summaries are available for this farm, so the overview draws no satellite conclusion."),
        ]
    else:
        by_date = ndvi.groupby("date")["mean_ndvi"].median().sort_index()
        latest_date = by_date.index[-1]
        latest = ndvi[ndvi["date"].eq(latest_date)]["mean_ndvi"]
        represented = ndvi["field_id"].nunique()
        ndvi_years = ndvi["date"].dt.year
        year_span = (
            f"{ndvi_years.min()}–{ndvi_years.max()}"
            if ndvi_years.min() != ndvi_years.max()
            else str(ndvi_years.min())
        )
        if len(by_date) > 1:
            delta = float(by_date.iloc[-1] - by_date.iloc[0])
            direction = "rose" if delta > 0 else "fell" if delta < 0 else "was unchanged"
            ndvi_trend = (
                f"Across {represented} represented fields, the median field mean {direction} "
                f"from {float(by_date.iloc[0]):.3f} on {by_date.index[0]:%b %d %Y} "
                f"to {float(by_date.iloc[-1]):.3f} on {latest_date:%b %d %Y}."
            )
        else:
            ndvi_trend = f"Only one comparable date is available ({latest_date:%b %d %Y}); it does not establish a trend."
        ndvi_children = [
            html.H3("Satellite readings are seasonal signals, not crop diagnoses"),
            html.P(
                f"The {(data.ndvi_sensor or 'satellite').title()} NDVI series covers {represented} of {len(data.fields)} fields "
                f"({year_span}). {ndvi_trend} "
                f"On the latest date, represented-field means ranged from {latest.min():.3f} to {latest.max():.3f}. "
                "Use the dates to guide comparisons with crop stage and field observations; NDVI alone does not establish yield, crop health, or cause."
            ),
        ]
    sections.append(html.Div(ndvi_children, className="executive-overview-topic"))

    weather = data.weather.copy()
    weather_dates = (
        pd.to_datetime(weather["date"], errors="coerce").dropna()
        if not weather.empty and "date" in weather
        else pd.Series(dtype="datetime64[ns]")
    )
    monthly_rain, rain_grids = _weather_monthly_grid_means(weather)
    weather_paragraphs: list[Any] = []
    if not weather_dates.empty:
        if not monthly_rain.empty:
            complete = int(monthly_rain["grid_count"].sum())
            candidate = int(monthly_rain["candidate_grids"].sum())
            grid_noun = "grid cell" if rain_grids == 1 else "grid cells"
            annual_rain = (
                monthly_rain.groupby("year")
                .agg(complete_months=("rain_mm", "count"), total_rain_mm=("rain_mm", "sum"))
            )
            full_seasons = annual_rain[annual_rain["complete_months"].eq(7)]
            season_text = (
                f"Complete April–October rainfall totals ranged from {full_seasons['total_rain_mm'].min() / 25.4:.1f} to "
                f"{full_seasons['total_rain_mm'].max() / 25.4:.1f} inches "
                f"({full_seasons['total_rain_mm'].min():.0f}–{full_seasons['total_rain_mm'].max():.0f} mm) in {len(full_seasons)} complete "
                f"{'season' if len(full_seasons) == 1 else 'seasons'}. "
                if not full_seasons.empty
                else "No year has a complete April–October rainfall total. "
            )
            weather_text = (
                f"NASA POWER daily records span {weather_dates.min():%Y}"
                + (
                    f"–{weather_dates.max():%Y}"
                    if weather_dates.min().year != weather_dates.max().year
                    else ""
                )
                + f". The April–October rainfall chart has {complete}/{candidate} complete grid-months, based on {rain_grids} {grid_noun}. "
                + season_text
                + "This is gridded regional context, not a field-by-field rain gauge; incomplete months are not treated as zero."
            )
            weather_paragraphs.append(
                html.P(weather_text)
            )
        daily, grid_count = _corn_gdd_daily(weather)
        if not daily.empty:
            valid = daily.dropna(subset=["tmin_f", "tmax_f"])
            valid = valid[valid["date"].dt.month.between(SEASON_START_MONTH, SEASON_END_MONTH)]
            below = int(valid["tmin_f"].lt(50).sum())
            above = int(valid["tmax_f"].gt(86).sum())
            grid_noun = "grid cell" if grid_count == 1 else "grid cells"
            weather_paragraphs.append(
                html.P(
                    [
                        f"During April–October in the available weather years, the corn GDD screen counts {below} days with lows below 50°F and {above} days with highs above 86°F "
                        f"({grid_count} NASA POWER {grid_noun}). These are model-limit counts, not evidence of crop stress; planting dates and growth stages are not available. ",
                        _overview_citation(
                            "Iowa State: calculating degree days",
                            "https://crops.extension.iastate.edu/cropnews/2008/04/calculating-degree-days",
                        ),
                    ]
                )
            )
    if not weather_paragraphs:
        weather_paragraphs.append(
            html.P("Weather data are unavailable, so no rainfall or temperature interpretation is included.")
        )
    sections.append(
        html.Div(
            [html.H3("Weather adds regional context"), *weather_paragraphs],
            className="executive-overview-topic",
        )
    )

    summary_bits = []
    if history:
        summary_bits.append(
            f"{len(alternating)} of {len(history)} crop histories alternate corn and soybeans"
        )
    if poor_fields:
        summary_bits.append(
            f"{poor_subject} {'warrant' if len(poor_fields) > 1 else 'warrants'} a ground-condition check before heavy traffic"
        )
    summary_bits.append(
        f"SSURGO summaries cover {len(soil)}/{len(data.fields)} fields and NDVI covers {ndvi['field_id'].nunique() if not ndvi.empty else 0}/{len(data.fields)}"
    )
    farm_read = "; ".join(summary_bits)
    if farm_read:
        farm_read = farm_read[0].upper() + farm_read[1:]
    sections.append(
        html.Div(
            [
                html.H3("The practical read for the farm"),
                html.P(
                    farm_read
                    + ". Treat these as screening and planning prompts: this dashboard contains no yield records, live soil-moisture readings, or crop-stage observations to establish field performance or current trafficability."
                ),
            ],
            className="executive-overview-takeaway",
        )
    )
    quality_notes = html.Details(
        [
            html.Summary("Data-quality notes"),
            html.Ul(
                [html.Li(warning) for warning in data.warnings]
                or [html.Li("No input-quality warnings were raised during dashboard loading.")]
            ),
        ],
        className="executive-overview-quality",
    )
    return html.Section(
        [
            html.H2(
                "Iowa Farm Dashboard — Farmer’s Executive Overview"
                if data.farm == "iowa-demo-farm"
                else f"{data.farm} — Farmer’s Executive Overview"
            ),
            html.P(
                "A repeatable interpretation of the records currently loaded above. Findings are farm-wide, coverage-aware, and are not yield predictions or field prescriptions.",
                className="section-note",
            ),
            html.Div(sections, className="executive-overview-content"),
            quality_notes,
        ],
        className="dashboard-section executive-overview",
    )


def _analysis_graph(graph_id: str, figure: go.Figure) -> Any:
    """Keep the graph container tall enough for Plotly's responsive renderer."""
    height = int(figure.layout.height or 440)
    return dcc.Graph(
        id=graph_id,
        figure=figure,
        config=PLOTLY_CONFIG,
        className="analysis-graph",
        style={"height": f"{height}px", "minHeight": f"{height}px", "width": "100%"},
    )


def create_app(data: FarmData) -> Dash:
    dashboard_title = (
        "Iowa Farm Dashboard"
        if data.farm == "iowa-demo-farm"
        else f"Grower Dashboard • {data.farm}"
    )
    app = Dash(
        __name__,
        title=dashboard_title,
        external_stylesheets=[
            "https://unpkg.com/leaflet@1.9.4/dist/leaflet.css",
        ],
        external_scripts=[
            "https://unpkg.com/leaflet@1.9.4/dist/leaflet.js",
        ],
    )
    layers = [name for name, available in (("soil", bool(data.soil_map_features)), ("ndvi", bool(data.ndvi_overlays))) if available]
    soil_label = f"SSURGO soil polygons ({len(data.soil_map_fields)}/{len(data.fields)} fields)"
    ndvi_label = f"NDVI snapshot ({len(data.ndvi_overlays)}/{len(data.fields)} fields)"
    if data.ndvi_sensor and data.ndvi_scene_date:
        ndvi_label += f" • {data.ndvi_sensor.title()} {data.ndvi_scene_date.isoformat()}"
    app.layout = html.Div(
        [
            html.Header(
                [html.Div("MY FARM ADVISOR • GROWER DASHBOARD", className="eyebrow"),
                 html.H1(dashboard_title),
                 html.P("Explore the whole farm on the map, then select a field to focus every metric and chart.", className="subtitle")],
                className="hero",
            ),
            dcc.Store(id="selected-field", data=None),
            dcc.Store(id="map-visible-fields", data=_visible_map_fields(data, False)),
            html.Section(
                [
                    html.H2(id="selection-heading", children="Farm overview"),
                    html.P("Select a field from the map or menu. Cards and charts update to that field.", className="section-note"),
                    html.P("Coverage describes available records, not field condition. Missing data is not zero or low risk.", className="section-note"),
                    _executive_callout(data),
                    html.Div(_summary_cards(data), id="kpi-cards", className="kpi-grid"),
                ],
                className="dashboard-section kpi-section",
            ),
            html.Section(
                [
                    html.Div(
                        [html.Div([html.H2("Farm fields"), html.P("Satellite basemap • outlines and labels stay visible. Toggle available field overlays or the wet-field comparison.", className="section-note")]),
                          dcc.Checklist(id="map-layer-toggles", options=[
                              {"label": " " + soil_label, "value": "soil", "disabled": not bool(data.soil_map_features)},
                              {"label": " " + ndvi_label, "value": "ndvi", "disabled": not bool(data.ndvi_overlays)},
                              {
                                  "label": f" Show only wet-field comparison data ({len(data.wet_fields)}/{len(data.fields)} fields)",
                                  "value": "wet",
                                  "disabled": not bool(data.wet_fields),
                              },
                          ], value=layers, inline=True, className="map-layer-toggles"),
                          html.Button(
                              "Recenter map",
                              id="recenter-map",
                              n_clicks=0,
                              className="reset-button",
                              type="button",
                          )],
                        className="map-heading",
                    ),
                    html.Div(f"Soil polygons: {len(data.soil_map_fields)}/{len(data.fields)} fields • NDVI snapshot: {len(data.ndvi_overlays)}/{len(data.fields)} fields",
                             id="map-coverage-caption", className="coverage-caption"),
                    html.Div(
                        id="field-map",
                        **{"data-map-state": _leaflet_map_state(data, set(layers), _visible_map_fields(data, False), None, True)},
                        style={"width": "100%", "height": "min(70vh, 780px)", "minHeight": "500px"},
                    ),
                    html.Div([html.Span("Field outline", className="map-legend-outline"),
                              html.Span("Selected field", className="map-legend-selected"),
                              html.Span("Unavailable overlay", className="map-legend-missing")], className="leaflet-legend"),
                    html.Div(
                        [
                            dcc.Dropdown(
                                id="field-picker",
                                options=[
                                    {"label": field_display_name(data, f), "value": f}
                                    for f in data.fields
                                ],
                                value=None,
                                placeholder="All fields • farm-wide view",
                                clearable=True,
                                className="field-picker",
                            ),
                            html.Button(
                                "Show all fields",
                                id="show-all-fields",
                                n_clicks=0,
                                className="reset-button",
                                type="button",
                            ),
                        ],
                        className="selection-toolbar field-selection-controls",
                    ),
                ],
                className="dashboard-section map-section",
            ),
            html.Section(
                [
                    html.H2("Field analysis"),
                    html.P("Charts show farm-wide values until a field is selected. Selection filters rotation, weather, NDVI, and soil together.", className="section-note"),
                    html.Div([
                        html.Div(
                            [
                                html.H3("Crop rotation"),
                                html.Div(
                                    rotation_timeline_table(data),
                                    id="rotation-chart",
                                ),
                            ],
                            className="chart-card chart-wide",
                        ),
                        html.Div(
                            [
                                html.H3("Farm-area weather context"),
                                html.P(
                                    "NASA POWER grid data provide area-level context, not a station reading or field-specific measurement. "
                                    "For this farm, selecting a field uses the same single grid cell as the farm-wide view.",
                                    className="section-note",
                                ),
                                _analysis_graph("weather-chart", weather_figure(data)),
                            ],
                            className="chart-card chart-wide",
                        ),
                        html.Div(
                            [
                                html.H3("Monthly temperature"),
                                html.P(
                                    "Year-by-month view of mean daily temperature. Hover for monthly mean daily highs and lows; values are shown in Fahrenheit.",
                                    className="section-note",
                                ),
                                _analysis_graph(
                                    "temperature-chart", _monthly_temperature_figure(data)
                                ),
                            ],
                            className="chart-card chart-wide",
                        ),
                        html.Div(
                            [
                                html.H3("Corn GDD threshold-day screens"),
                                html.P(
                                    "Monthly counts of days with low temperature below 50°F or high temperature above 86°F. These are model-limit screens, not crop-stress events; relevance depends on planting date and growth stage.",
                                    className="section-note",
                                ),
                                _analysis_graph(
                                    "temperature-threshold-chart",
                                    _corn_gdd_threshold_figure(data),
                                ),
                            ],
                            className="chart-card chart-wide",
                        ),
                        html.Div(
                            [
                                html.H3("Crop counts"),
                                _analysis_graph("crop-counts-chart", crop_counts_figure(data)),
                            ],
                            className="chart-card",
                        ),
                        html.Div(
                            [
                                html.H3(f"{data.ndvi_year or 'Seasonal'} NDVI season comparison"),
                                html.P(
                                    "NDVI is a unitless vegetation indicator, not a yield estimate or crop-health diagnosis. "
                                    "The chart title lists the satellite image dates and fields represented.",
                                    className="section-note",
                                ),
                                html.Div(_ndvi_insights(data, None), id="ndvi-insight"),
                                _analysis_graph("ndvi-chart", ndvi_figure(data)),
                            ],
                            className="chart-card",
                        ),
                        html.Div(
                            [
                                html.H3("SSURGO soil indicators"),
                                html.Div(_ssurgo_insights(data, None), id="ssurgo-insight"),
                                _analysis_graph("soil-chart", soil_indicators_figure(data)),
                            ],
                            className="chart-card chart-wide",
                        ),
                    ], className="chart-grid"),
                    html.Div(id="field-detail", children=_detail_panel(data, None)),
                ],
                className="dashboard-section analysis-section",
            ),
            _executive_overview(data),
            html.Footer("Sources: USDA CDL, USDA NRCS SSURGO, NASA POWER, satellite NDVI, and farm boundary/terrain runtime assets. See README, PROVENANCE, and DASHBOARD_INFO for lineage and limits.", className="footer"),
        ],
        className="page",
    )

    @app.callback(
        Output("selected-field", "data"),
        Input("field-picker", "value"),
        Input("show-all-fields", "n_clicks"),
        Input("map-layer-toggles", "value"),
        Input("recenter-map", "n_clicks"),
        State("selected-field", "data"), prevent_initial_call=True,
    )
    def choose_field(
        picker_value: str | None,
        reset_clicks: int,
        layer_values: list[str] | None,
        recenter_clicks: int,
        current: str | None,
    ) -> str | None:
        wet_only = "wet" in (layer_values or [])
        allowed_fields = set(data.wet_fields) if wet_only else set(data.fields)
        if ctx.triggered_id == "field-picker":
            return picker_value if picker_value in allowed_fields else None
        if ctx.triggered_id == "show-all-fields":
            return None
        if ctx.triggered_id == "recenter-map":
            return None
        if ctx.triggered_id == "map-layer-toggles":
            return current if current in allowed_fields else None
        return no_update

    @app.callback(
        Output("field-picker", "options"),
        Output("field-picker", "value"),
        Input("selected-field", "data"),
        Input("map-layer-toggles", "value"),
    )
    def sync_field_picker(
        field_id: str | None, layer_values: list[str] | None
    ) -> tuple[list[dict[str, str]], str | None]:
        allowed_fields = (
            data.wet_fields if "wet" in (layer_values or []) else data.fields
        )
        return (
            [
                {"label": field_display_name(data, item), "value": item}
                for item in allowed_fields
            ],
            field_id if field_id in allowed_fields else None,
        )

    @app.callback(
        Output("selection-heading", "children"), Output("kpi-cards", "children"),
        Output("rotation-chart", "children"), Output("crop-counts-chart", "figure"),
        Output("weather-chart", "figure"), Output("temperature-chart", "figure"),
        Output("temperature-threshold-chart", "figure"),
        Output("ndvi-chart", "figure"),
        Output("soil-chart", "figure"), Output("field-detail", "children"),
        Output("ssurgo-insight", "children"), Output("ndvi-insight", "children"),
        Input("selected-field", "data"),
    )
    def update_dashboard(field_id: str | None) -> tuple[Any, ...]:
        if field_id not in data.fields:
            field_id = None
        selected = [field_id] if field_id else None
        detail = _detail_panel(data, field_id) if field_id else html.Div(
            "Select a field on the map or from the menu to view field-specific SSURGO evidence and next steps.", className="empty-detail"
        )
        return (
            f"Field overview • {field_display_name(data, field_id)}" if field_id else "Farm overview",
            _summary_cards(data, field_id), rotation_timeline_table(data, selected),
            crop_counts_figure(data, selected), weather_figure(data, selected),
            _monthly_temperature_figure(data, selected),
            _corn_gdd_threshold_figure(data, selected),
            ndvi_figure(data, selected), soil_indicators_figure(data, selected), detail,
            _ssurgo_insights(data, field_id),
            _ndvi_insights(data, field_id),
        )

    @app.callback(
        Output("map-layer-toggles", "value"),
        Input("recenter-map", "n_clicks"),
        State("map-layer-toggles", "value"),
        prevent_initial_call=True,
    )
    def clear_wet_filter_on_recenter(
        recenter_clicks: int, values: list[str] | None
    ) -> list[str]:
        return list(layers)

    @app.callback(
        Output("field-map", "data-map-state"),
        Output("map-coverage-caption", "children"),
        Output("map-visible-fields", "data"),
        Input("map-layer-toggles", "value"),
        Input("selected-field", "data"),
        Input("recenter-map", "n_clicks"),
        State("map-visible-fields", "data"),
        prevent_initial_call=True,
    )
    def toggle_map_layers(
        values: list[str] | None,
        field_id: str | None,
        recenter_clicks: int,
        previous_visible_fields: list[str] | None,
    ) -> tuple[str, str, list[str]]:
        recentering = ctx.triggered_id == "recenter-map"
        enabled = set(values or [])
        if recentering:
            enabled.discard("wet")
        wet_only = "wet" in enabled
        visible_fields = _visible_map_fields(data, wet_only)
        selected = None if recentering else (
            field_id if field_id in visible_fields else None
        )
        caption = (
            "Showing only fields with verified poorly drained SSURGO evidence: "
            + ", ".join(field_display_name(data, item) for item in visible_fields)
            if wet_only
            else (
                f"Soil polygons: {len(data.soil_map_fields)}/{len(data.fields)} fields • "
                f"NDVI snapshot: {len(data.ndvi_overlays)}/{len(data.fields)} fields"
            )
        )
        fit_bounds = (
            recentering
            or ctx.triggered_id == "selected-field"
            or visible_fields != (previous_visible_fields or [])
        )
        return (
            _leaflet_map_state(data, enabled, visible_fields, selected, fit_bounds),
            caption,
            visible_fields,
        )

    return app

def _styles() -> str:
    return """
    * { box-sizing: border-box; }
    body { margin: 0; background: #eef3ef; color: #1f2937; font-family: Inter, ui-sans-serif, system-ui, sans-serif; }
    .page { max-width: 1640px; margin: 0 auto; padding: 20px; }
    .hero { background: #15382f; color: white; border-radius: 22px; padding: 34px 40px; margin-bottom: 20px; }
    .hero h1 { margin: 8px 0; font: 800 38px Inter, ui-sans-serif, system-ui, sans-serif; letter-spacing: -.03em; }
    .eyebrow { color: #a7f3d0; font-weight: 700; font-size: 12px; letter-spacing: .12em; }
    .subtitle { color: #d1fae5; font-size: 17px; margin: 0; }
    .dashboard-section { background: white; border-radius: 18px; padding: 24px; margin: 16px 0; box-shadow: 0 5px 24px #173b2b0c; }
    .kpi-section { padding-bottom: 20px; }
    .selection-toolbar, .map-heading { display: flex; justify-content: space-between; align-items: center; gap: 18px; flex-wrap: wrap; }
    .selection-toolbar .section-note, .map-heading .section-note { margin-bottom: 0; }
    .field-picker { flex: 1 1 260px; max-width: 390px; }
    .reset-button { border: 1px solid #b9c6bb; border-radius: 8px; background: #f4f8f5; padding: 10px 14px; color: #18352f; font-weight: 700; cursor: pointer; }
    .reset-button:hover { background: #e4efe7; }
    h2, h3, h4 { color: #18352f; font-family: Inter, ui-sans-serif, system-ui, sans-serif; }
    h2 { font-size: 22px; margin: 0 0 6px; }
    h3 { margin: 4px 0 10px; font-size: 17px; }
    .section-note { color: #53645e; line-height: 1.55; margin: 6px 0 18px; max-width: 1050px; }
    .kpi-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(155px, 1fr)); gap: 10px; margin-top: 12px; }
    .kpi-card { background: #f4f8f5; border: 1px solid #e3ece6; padding: 13px; border-radius: 13px; min-height: 82px; }
    .kpi-label { color: #64756d; font-size: 12px; font-weight: 600; }
    .kpi-value { color: #18352f; font: 700 19px Inter, ui-sans-serif, system-ui, sans-serif; margin-top: 8px; }
    .executive-callout { background: #fff8dc; border: 1px solid #e7c85c; border-left: 6px solid #d69e00; border-radius: 12px; padding: 18px 20px; margin: 14px 0; color: #59470b; line-height: 1.55; }
    .executive-callout h2 { color: #4c3a00; font-size: 19px; letter-spacing: .02em; margin: 0 0 7px; }
    .executive-callout p { margin: 6px 0; }
    .executive-callout-fields { font-weight: 700; }
    .executive-callout-note { color: #756522; font-size: 13px; }
    .control { max-width: 340px; margin: 8px 0 12px; }
    .coverage-caption { color: #64756d; font-size: 12px; padding: 4px 0 9px; }
    .map-layer-toggles { display: flex; align-items: center; gap: 18px; flex-wrap: wrap; color: #18352f; font-size: 13px; font-weight: 600; }
    .map-layer-toggles input { accent-color: #2f855a; margin-right: 4px; }
    .map-section { overflow: hidden; }
    .leaflet-container { background: #dbe5e4; border: 1px solid #cbd5d1; border-radius: 12px; z-index: 0; }
    .field-label-marker { background: transparent; border: 0; }
    .field-label-marker span { display: block; width: max-content; padding: 3px 6px; color: #fff; background: #142a21d9; border: 1px solid #ffffffdd; border-radius: 5px; font: 700 11px Inter, ui-sans-serif, system-ui, sans-serif; text-shadow: 0 1px 2px #000; box-shadow: 0 1px 4px #0007; text-align: center; }
    .field-hover-tooltip { min-width: 270px; max-width: 350px; white-space: normal; }
    .field-hover-tooltip strong { color: #18352f; }
    .field-hover-list { padding-left: 18px; margin: 6px 0 2px; }
    .field-hover-list li { margin: 4px 0; line-height: 1.35; }
    .insight-callout { background: #edf6ef; border-left: 4px solid #2f855a; border-radius: 7px; padding: 11px 13px; margin: 8px 0 12px; color: #33483d; font-size: 13px; line-height: 1.5; }
    .insight-callout strong { color: #18352f; }
    .insight-callout ul { margin: 5px 0; padding-left: 19px; }
    .insight-callout li { margin: 3px 0; }
    .insight-callout small { display: block; color: #62746b; margin-top: 6px; }
    .rotation-table-wrap { overflow-x: auto; }
    .rotation-table { width: 100%; border-collapse: separate; border-spacing: 4px; min-width: 440px; }
    .rotation-table th { background: #f2f6f3; color: #52645b; font-size: 12px; font-weight: 700; padding: 7px 10px; text-align: center; }
    .rotation-table th[scope="row"] { text-align: left; white-space: nowrap; }
    .rotation-table td { background: #f8faf9; border-radius: 7px; min-width: 100px; padding: 5px; text-align: center; }
    .rotation-crop-chip { display: block; border-radius: 5px; color: white; font-size: 12px; font-weight: 700; padding: 7px 8px; }
    .rotation-missing { color: #9aa8a0; }
    .rotation-legend { display: flex; flex-wrap: wrap; gap: 14px; align-items: center; color: #64756d; font-size: 11px; margin: 8px 4px 0; }
    .rotation-swatch { display: inline-block; width: 9px; height: 9px; border-radius: 2px; margin-right: 3px; }
    .rotation-swatch.corn { background: #d97706; }
    .rotation-swatch.soy { background: #15803d; }
    .rotation-swatch.other { background: #64748b; }
    .leaflet-legend { display: flex; gap: 18px; align-items: center; flex-wrap: wrap; padding-top: 11px; color: #52645b; font-size: 12px; }
    .map-legend-outline::before, .map-legend-selected::before, .map-legend-missing::before { content: ''; display: inline-block; width: 17px; height: 11px; margin-right: 6px; vertical-align: -1px; border-radius: 2px; }
    .map-legend-outline::before { border: 2px solid #fff; background: #64748b44; }
    .map-legend-selected::before { border: 2px solid #ffe45e; background: #ffe45e55; }
    .map-legend-missing::before { border: 1px dashed #94a3b8; background: #cbd5e155; }
    .chart-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); align-items: stretch; column-gap: 20px; row-gap: 22px; margin-top: 20px; }
    .chart-card { min-width: 0; background: #fbfdfb; border: 1px solid #e3ece6; border-radius: 14px; padding: 18px; overflow: visible; }
    .chart-card h3 { margin: 0 0 8px; }
    .chart-card .section-note { margin: 0 0 8px; }
    .analysis-graph { display: block; width: 100%; flex: 0 0 auto; }
    .chart-wide { grid-column: 1 / -1; }
    .field-table { width: 100%; border-collapse: collapse; font-size: 13px; overflow: hidden; }
    .field-table-container { width: 100%; overflow-x: auto; }
    .field-table th, .field-table td { border-bottom: 1px solid #e5ebe7; text-align: left; padding: 10px 9px; }
    .field-table th { color: #52645b; background: #f4f8f5; font-size: 12px; }
    .detail-panel { border: 1px solid #dce7df; background: #fbfdfb; border-radius: 14px; padding: 18px; margin-top: 14px; }
    .detail-table { max-width: 900px; }
    .detail-table th { width: 230px; }
    .detail-soil-graph { max-width: 1000px; }
    .source-evidence { overflow-x: auto; }
    .action-callout { background: #effaf2; border-left: 4px solid #2f855a; color: #264d3b; padding: 15px 18px; margin: 16px 0; border-radius: 8px; line-height: 1.55; }
    .neutral-callout { background: #f1f5f9; border-left: 4px solid #94a3b8; color: #475569; padding: 15px 18px; margin: 16px 0; border-radius: 8px; line-height: 1.55; }
    .empty-detail { color: #64748b; padding: 16px 4px; }
    .quality-section li { color: #596b63; margin: 5px 0; }
    .executive-overview-content { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 14px; }
    .executive-overview-topic, .executive-overview-takeaway { background: #fbfdfb; border: 1px solid #e3ece6; border-radius: 14px; padding: 16px 18px; }
    .executive-overview-topic h3, .executive-overview-takeaway h3 { margin: 0 0 8px; color: #18352f; font-size: 17px; }
    .executive-overview-topic p, .executive-overview-takeaway p { color: #43564d; line-height: 1.65; margin: 7px 0; }
    .executive-overview-topic a { color: #176b4d; font-weight: 600; }
    .executive-overview-takeaway { grid-column: 1 / -1; background: #fff9e8; border-color: #f0d78b; }
    .executive-overview-quality { margin-top: 16px; color: #596b63; }
    .executive-overview-quality summary { cursor: pointer; font-weight: 650; }
    .executive-overview-quality li { margin: 5px 0; }
    .footer { color: #64756d; padding: 18px 8px 26px; font-size: 12px; line-height: 1.5; }
    @media (max-width: 1050px) { .chart-grid { grid-template-columns: 1fr; } .chart-wide { grid-column: auto; } }
    @media (max-width: 760px) { .page { padding: 10px; } .hero { padding: 25px; } .hero h1 { font-size: 29px; } .dashboard-section { padding: 15px; } .chart-card { padding: 12px; } .selection-toolbar { align-items: stretch; } .field-picker { max-width: none; flex-basis: 100%; } .reset-button { width: 100%; } .map-layer-toggles { width: 100%; } .leaflet-container { min-height: 420px !important; } .executive-overview-content { grid-template-columns: 1fr; } .executive-overview-takeaway { grid-column: auto; } }
    """


def _print_preflight(data: FarmData) -> None:
    coverage = data.coverage()
    print(f"Farm: {data.grower}/{data.farm}")
    print(f"Inventory fields: {coverage['fields']}")
    print(f"Validated total acreage: {sum(data.acreage_by_field.values()):.1f}" if data.acreage_valid else "Validated total acreage: unavailable")
    print(
        "Coverage: "
        + ", ".join(
            f"{label}={coverage[key]}/{coverage['fields']}"
            for label, key in (
                ("rotation", "rotation"),
                ("weather", "weather"),
                ("NDVI raster fields", "ndvi"),
                ("NDVI map overlays", "ndvi_overlay"),
                ("SSURGO source files", "soil_source"),
                ("SSURGO map polygons", "soil_map"),
                ("soil summaries", "soil_summary"),
                ("verified drainage", "drainage_verified"),
                ("terrain summaries", "terrain"),
            )
        )
    )
    print(f"Fields with verified poorly-drained SSURGO summaries: {', '.join(data.wet_fields) or 'none'}")
    if data.ndvi_sensor and data.ndvi_year:
        print(f"Comparable NDVI selection: {data.ndvi_sensor} {data.ndvi_year}; {data.ndvi_summary['field_id'].nunique()} fields meet the scene rule.")
    for warning in data.warnings:
        print(f"WARNING: {warning}")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--grower", required=True, help="Canonical grower slug")
    parser.add_argument("--farm", required=True, help="Canonical farm slug")
    parser.add_argument(
        "--data-root",
        default=os.environ.get("DATA_PIPELINE_DATA_ROOT"),
        help="External data root containing data-pipeline/ (defaults to DATA_PIPELINE_DATA_ROOT)",
    )
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: local-only)")
    parser.add_argument("--port", type=int, default=8050, help="HTTP port (default: 8050)")
    parser.add_argument("--check-data", action="store_true", help="Validate inputs and print coverage without starting Dash")
    args = parser.parse_args(argv)
    if not args.data_root:
        parser.error("Set DATA_PIPELINE_DATA_ROOT or pass --data-root.")
    if not (1 <= args.port <= 65535):
        parser.error("--port must be between 1 and 65535.")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        data = load_farm_data(Path(args.data_root), args.grower, args.farm)
    except DataQualityError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    if args.check_data:
        _print_preflight(data)
        return 0
    app = create_app(data)
    app.index_string = (
        "<!DOCTYPE html><html><head>{%metas%}<title>{%title%}</title>"
        "{%favicon%}{%css%}<style>" + _styles() + "</style>"
        "</head><body>{%app_entry%}<footer>{%config%}{%scripts%}{%renderer%}</footer></body></html>"
    )
    print(f"Starting grower dashboard at http://{args.host}:{args.port}")
    app.run(host=args.host, port=args.port, debug=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
