# Provenance

This dashboard reads existing canonical My Farm Advisor runtime assets. It
does not download, vendor, or generate source datasets.

| Dashboard content | Expected source and lineage |
|---|---|
| Field inventory and boundaries | Farm `manifests/field-inventory.csv` and `boundary/field_boundaries.geojson`; field polygons originate from the farm boundary source recorded in farm manifests. |
| Crop sequence and crop counts | Farm `derived/tables/*crop_rotation.csv`, derived from annual CDL composition. |
| Year-by-year crop composition | Farm `derived/tables/*cdl_2019_2023_full_composition.csv`, sourced from USDA Cropland Data Layer (CDL). |
| Weather | Farm `derived/tables/*weather_2021_2025.csv` or field `weather/daily_weather.csv`; NASA POWER variables retain source units and dates. |
| Soil indicators and drainage | Farm `derived/tables/*ssurgo_summary.csv` and `*full_ssurgo.csv`, USDA NRCS SSURGO. A drainage class is shown as verified only if the summary's dominant soil name and drainage class match component/horizon rows in the full SSURGO table. Non-empty field `soil/ssurgo_soil_types.geojson` files provide map-unit polygons for the map overlay; polygon availability is reported separately from numeric-summary coverage. |
| NDVI | Field-level Landsat or Sentinel NDVI rasters under `fields/<field>/satellite/`; matching quality rasters are applied when supported. |
| Terrain | Farm `derived/tables/*dem_summary.csv` and field DEM terrain manifests. Manifest warnings and conditioning status are retained as caveats. |

The dashboard displays source file availability separately from analysis-ready
summaries. It does not infer values for fields without a corresponding usable
record. For each generated metric, the interface reports its units, period,
and/or number of fields represented.

For Iowa `ia-r2` and `ia-r3`, the summary's dominant soil is Webster and its
drainage class is Poorly drained. Both match full SSURGO rows for mukey 408334,
component share 85%, and horizons 0–25 cm and 25–51 cm. The runtime evidence
is inspected in detail in [DASHBOARD_INFO.md](DASHBOARD_INFO.md).
