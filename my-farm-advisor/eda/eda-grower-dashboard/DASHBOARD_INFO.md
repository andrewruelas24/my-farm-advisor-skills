# Grower Dashboard Information

This document explains what the dashboard displays, where the information
comes from, what it can and cannot establish, and how AI is used in this
workflow. Dashboard values are descriptive summaries of the current external
farm runtime; this file does not replace farm records or field observations.

## Iowa runtime inventory verified for this review

Runtime root:

`/home/coder/my-farm-advisor-runtime/data-pipeline/growers/assignment-iowa-grower/farms/iowa-demo-farm/`

| Asset or analysis | Coverage | Interpretation |
|---|---:|---|
| Inventory and usable boundary polygons | 10/10 fields | Geodesic areas agree with reported boundary acreage within the dashboard's 5% tolerance. |
| Display field names | 10/10 fields | The UI labels fields Field 1 through Field 10 in stable sorted-ID order; canonical runtime IDs remain unchanged internally. |
| Validated area | 3,696.7 acres | Sum of all ten validated field polygons; source boundaries are not proof of ownership. |
| Crop rotation | 10/10 fields | Historical sequence table spans 2019–2023. Suggested next crops are historical heuristics only. |
| Daily NASA POWER weather | 10/10 fields | Records cover 2021–2025 and map to one unique POWER grid cell in this farm. |
| Monthly temperature chart | 10/10 fields | Uses NASA POWER daily T2M, T2M_MIN, and T2M_MAX values, summarized by month; selected fields use the same farm-area grid cell in this Iowa runtime. |
| NDVI raster assets | 3/10 fields | `ia-r1`–`ia-r3`; comparable chart uses Landsat 2025 and the shared in-season scene dates that pass field-pixel/quality screening. |
| SSURGO field source files | 10/10 fields | Source files exist; this does not mean every field has a numeric summary. |
| Numeric SSURGO summaries | 2/10 fields | `ia-r2`, `ia-r3`. |
| Verified drainage summaries | 2/10 fields | `ia-r2`, `ia-r3`, after matching summary dominant component and drainage class to full SSURGO rows. |
| SSURGO map-unit polygon overlay | 2/10 fields | Runtime soil GeoJSON contains map-unit polygons for `ia-r2` and `ia-r3`; the other fields are left without a soil polygon overlay. |
| Terrain summaries | 3/10 fields | `ia-r1`–`ia-r3`; terrain conditioning is unavailable. Treat slope/elevation as preliminary because uncorrected surface artifacts may remain; do not use these values for drainage or engineering decisions. |
| NDVI map snapshot | 3/10 fields | Common Landsat scene dated 2025-10-19 for `ia-r1`–`ia-r3`; overlay includes transparent masked/nodata pixels. |

### SSURGO drainage trace

The summary at `derived/tables/iowa_ssurgo_summary.csv` labels both `ia-r2`
and `ia-r3` with dominant soil **Webster** and drainage **Poorly drained**.
The source table `derived/tables/iowa_full_ssurgo.csv` contains, for each
field, two matching Webster horizon records:

| Field | mukey | Component | Share | Drainage class | Horizons |
|---|---:|---|---:|---|---|
| `ia-r2` | `408334` | Webster | 85% | Poorly drained | 0–25 cm; 25–51 cm |
| `ia-r3` | `408334` | Webster | 85% | Poorly drained | 0–25 cm; 25–51 cm |

The dashboard compares case-insensitive component name and drainage class
between the summary and full table and requires `soil_source=ssurgo`. If the
full table is absent or the component/class do not match, it suppresses the
drainage label and does not include the field in the wet-field filter. The
classification is soil-survey evidence, not a live moisture sensor.

## Sources and what they mean

| Dashboard item | Source | Plain-English meaning |
|---|---|---|
| Field inventory, boundaries, acreage | Runtime field inventory and farm boundary GeoJSON | Which fields are included and their polygon area; acreage is calculated geodesically and checked against reported acreage. |
| Map basemap and outline | Esri World Imagery tiles plus all valid farm field boundaries | Satellite imagery is the visual background; field outlines and labels remain on top. The basemap is third-party imagery and requires network access in the browser. |
| Crop timeline and corn/soy counts | Farm `derived/tables/*crop_rotation.csv`, based on annual CDL history | A compact year-by-field grid of recorded crop categories. It is not a future planting commitment. |
| Rainfall | NASA POWER `PRECTOTCORR` daily data, with grid assignment using the pipeline's 0.5° latitude / 0.625° longitude convention | Monthly precipitation totals, shown only for complete months; the farm series is an unweighted mean across complete unique grid cells, not a field-area-weighted average or station reading. |
| NDVI | Field Landsat or Sentinel NDVI rasters and available QA rasters | The chart plots scene-level field mean NDVI against each satellite acquisition date for a single year; it is not a multi-year history or season-long composite. Its title lists image dates and represented-field coverage. NDVI is a unitless vegetation greenness indicator; it is not a yield estimate, disease diagnosis, or crop-health diagnosis. |
| Temperature | NASA POWER daily `T2M`, `T2M_MIN`, and `T2M_MAX`, summarized to calendar-month means | A farm-area temperature heatmap in °F. Each cell shows the month's mean daily T2M; hover reports mean daily low/high and available readings. It is gridded context, not a station reading or field-specific measurement. |
| Corn GDD threshold-day screens | NASA POWER daily high/low temperature | Monthly counts of lows below the corn GDD base (50°F) and highs above its upper limit (86°F). These are model-limit screens, not crop-stress events; interpretation depends on crop timing and growth stage. Soybeans are not assigned corn GDD. |
| Iowa State GDD thresholds | [Calculating Degree Days, Integrated Crop Management](https://crops.extension.iastate.edu/cropnews/2008/04/calculating-degree-days) | Source for corn's 50°F minimum / 86°F maximum cardinal temperatures used to interpret threshold-day screens. |
| Soil indicators | Pipeline-provided USDA NRCS SSURGO summary values | Organic matter (%) describes soil organic material; pH is a unitless acidity/alkalinity measure; available water storage (inches) estimates plant-available water held in a soil profile. These are modelled soil-survey summaries, not field samples or current moisture readings. |
| Soil map overlay | Field `soil/ssurgo_soil_types.geojson` map-unit polygons, where features exist | Polygon colors distinguish map units by MUKEY; they are map-unit boundaries, not field-level lab measurements. Only fields with non-empty polygon assets are drawn. |
| Drainage class | SSURGO summary corroborated with matching full component/horizon records | A mapped soil drainage classification for the dominant component, not proof that the field is wet today. |
| Terrain | DEM summary and conditioning status | Elevation range (m) and median slope (%); status caveats are retained and these are not surveyed grades. |
| Executive field-entry callout | Verified poorly drained SSURGO component/horizon evidence | Identifies supported fields and prompts an actual soil-moisture and trafficability check before heavy equipment enters. This is a soil-survey screening flag, not a live moisture reading. |

## Farmer's Executive Overview

The dashboard generates this farm-wide narrative deterministically from the
same runtime tables and metrics used by its charts; it does not use an AI
model to compose or interpret the report. Identical input data and code
produce the same findings and wording. The overview:

- checks whether usable corn/soybean crop sequences alternate, identifies
  repeated consecutive crop runs when record years are available, and warns
  that the latest recorded crop is not a planting recommendation;
- names only drainage classes that pass the existing SSURGO summary-to-source
  verification, while distinguishing mapped drainage from current wetness;
- reports numeric soil-summary coverage and values without ranking fields as
  more productive or healthier; available water storage is not current
  soil-water content, and map summaries do not replace current soil tests;
- describes NDVI dates, coverage, median trend, and latest-date spread without
  treating the satellite signal as yield, crop health, or causal evidence;
- summarizes complete April–October rainfall coverage and complete-season
  totals where possible, plus corn GDD threshold-day counts. NASA POWER remains
  regional gridded context, and the GDD screens lack planting dates and growth
  stages needed for crop-stress interpretation.

Sections are retained with an explicit unavailable-data message when a source
is missing; unsupported conclusions are omitted. Data-quality warnings remain
available in a collapsed note below the overview. Linked agronomic references
are explanatory context, not evidence about this farm's outcomes.

## Figure and coverage rules

- **Rotation sequence:** a colored field-by-year table labeled 2019–2023; crop
  counts use the same five-year period. Missing sequence/count values remain
  unavailable. The suggested next crop is explicitly tagged heuristic in the
  field evidence panel.
- **Crop counts:** grouped corn and soybean years per field; the y-axis is
  number of years, not crop acreage or share.
- **NDVI time series:** one common sensor, year, and acquisition-date set
  across fields; in-season is April–October. At least three valid shared scenes
  are required for each represented field. Each line connects scene-level field
  means by acquisition date; it does not imply a season-long pixel-weighted
  mean. The chart lists image dates (or date range and scene count) and reports
  represented fields against the current selection.
- **Weather chart:** April–October monthly rainfall, mm/month. A grid-month is
  omitted if any expected daily precipitation value is absent or conflicting.
  The chart retains blank months and reports complete versus available
  grid-month coverage. Temperature uses a year-by-month heatmap of monthly
  mean daily T2M converted to °F; hover shows monthly mean daily lows/highs
  and observation count. Both are farm-area NASA POWER context, not
  field-specific or station data; this Iowa farm's fields share one grid cell.
- **Corn GDD threshold-day screens:** monthly counts of daily lows below 50°F
  and highs above 86°F, with the complete available date range, thresholds,
  and daily reading counts stated. These are counts relative to the GDD model
  limits, not stress events or crop-stage diagnoses. Soybean GDD is not shown:
  soybean development additionally depends on photoperiod and maturity group.
- **Field map:** all inventory field polygons remain visible unless the
  basemap is zoomed to a selected field. A selected field is highlighted;
  hover over a field label for evidence-based summaries and checks. Farm-wide
  view is restored with **Show all fields**. SSURGO and NDVI map
  overlays are independently toggled and report their coverage. The wet-field
  toggle filters the map to fields with verified poorly drained SSURGO
  evidence only; it does not measure current soil moisture. The dashboard uses
  the reference's direct Leaflet rendering with separate NDVI, SSURGO, and
  field panes; soil and boundary path simplification is disabled so detailed
  map-unit edges retain their supplied coordinates while zooming. **Recenter map**
  clears selection and wet-only filtering and fits the full inventory. A
  missing overlay does not mean dry, healthy, or low-risk.
- **Soil panels:** organic matter (%), pH (unitless), and total available water
  storage (inches), with the number of represented fields in each title. For
  one selected field, its horizontal bars are highlighted against the available
  farm summaries; the dotted line marks the selected value. No target range is
  implied. The SSURGO plain-English callout explains the mapped-data limits.
  Only this redesigned chart appears in the main analysis panel; selected-field
  wet-analysis details retain their comparison table and evidence without
  duplicating the graph.
- **Insights:** SSURGO summaries report available numeric values and verified
  drainage classes, with peer comparisons only when summaries exist. NDVI
  summaries report observed date-to-date changes and same-date field
  comparisons where possible. These panels are field-aware, omit unavailable
  measures, and disappear when no usable evidence is present; NDVI does not
  diagnose yield, crop health, or cause.
- **Executive field-entry callout and summary cards:** the callout names only
  fields with verified poorly drained SSURGO evidence and explicitly warns that
  it is not a live moisture reading. The farm overview retains field count,
  validated acreage, and NDVI-overlay coverage cards; selected-field cards show
  field-level metrics. The removed soil, drainage, weather, terrain, and
  rotation coverage cards remain available in their corresponding charts,
  evidence, or map layers rather than being repeated in the overview.

## Limitations and safe use

- Source coverage and analysis coverage are different. For example, all ten
  Iowa fields have SSURGO source files but only two have numeric SSURGO
  summaries.
- SSURGO map-unit and component information is generalized survey data. Even
  verified dominant-component drainage cannot establish current soil
  moisture, trafficability, ponding, or suitability for a specific operation.
- **Equipment prompt:** for fields with poorly drained soil-survey evidence,
  check actual current ground conditions before heavy equipment enters. The
  dashboard does not make a live wetness determination.
- Weather is a gridded estimate and this Iowa farm has one unique POWER grid
  cell. It should not be described as ten independent station observations.
- The runtime includes annual CDL crop labels, but no planting dates, crop
  stages, or yield records. Temperature and GDD therefore provide farm-area
  regional context only; they cannot be used here to explain field outcomes.
- NDVI is affected by acquisition timing, sensor resolution, clouds, field
  boundaries, and crop stage. Missing imagery is not evidence of low
  vegetation. The map uses a single common scene snapshot, while the linked
  NDVI chart summarizes multiple common scenes; the map layer is not a
  season-long composite.
- Terrain summaries for `ia-r1`–`ia-r3` have unavailable conditioning.
  Slope and elevation may retain uncorrected surface artifacts; treat them as
  preliminary and do not use them as final hydrologic or engineering outputs.
- Crop suggestions use only the available historical table. Confirm current
  planting plans, rotations, and agronomic constraints with grower records.
- Missing or mismatched records remain unavailable; the dashboard does not
  impute zeros or silently label missing fields as low risk.

## AI-use notes

- AI may help implement the dashboard, summarize documented data lineage, and
  explain chart labels in plain language. The deterministic Python code—not an
  AI model—loads the runtime tables, computes coverage/areas, screens imagery,
  aggregates weather, and checks summary-to-SSURGO drainage matches.
- No AI-generated prediction is presented as a measured field condition.
  Historical crop suggestions originate from the pipeline rotation table and
  remain heuristics.
- AI-generated explanations should be checked against the source tables and
  provenance before operational use. Do not upload private farm data to an
  external model unless the data owner has approved that disclosure.
- This dashboard is decision support, not a substitute for field scouting,
  soil sampling, grower confirmation, or professional agronomic judgment.
