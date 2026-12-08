# Seasonal Dashboard

This workflow will generate a seasonal field dashboard image for every year
supported by CDL, Sentinel NDVI, and daily weather for one selected field.
Selection is data-driven; a year's crop comes from that field-year's CDL
composition, not from NDVI or another year's crop. **This step records the
selection and reusable renderer; generated outputs remain in the external
runtime and are not tracked in this repository.

## Current selection

- **Field:** slug/source record ID `il-r1` (`assignment-illinois-grower` /
  `illinois-demo-farm`); `field.json` uses canonical `field_id=IL_R1`.
- **Prototype year:** 2023
- **Prototype CDL crop:** Corn, code `1`; 1,845 pixels and 98.19% reported share.
- **Reason:** Six usable in-season Sentinel-2 NDVI records span May 10–October 2,
  with a maximum 40-day interval between observations. Each NDVI raster has
  14,928 of 32,562 pixels marked valid (45.84% of the raster extent); this is
  footprint coverage, not a cloud-free percentage of the field. The matched
  season has all 214 weather dates and no missing precipitation, minimum
  temperature, or maximum temperature values.
- **Other jointly supported years:** 2021 and 2022. Their CDL-dominant crops
  differ: Corn (code 1) in 2021 and Soybeans (code 5) in 2022. Respect those
  year-specific CDL labels.
- **Seasonal window:** April 1–October 31, inclusive (214 calendar days).
  This is a consistent warm-season analysis window, not measured planting or
  harvest dates.

The CDL table contains multiple classes in each year. The existing repository
rule selects the class with the greatest reported `pct`; minor classes remain
present and the dominant label must not be described as the crop on every
pixel. In 2023, the remaining rows include Grass/Pasture (code 176, 0.96%),
Soybeans (code 5, 0.75%), and Forest (code 36, 0.05%).

## Inputs

Runtime root discovered during the selection audit:
`/home/coder/my-farm-advisor-runtime/data-pipeline`. Set
`DATA_PIPELINE_DATA_ROOT` to its parent (`/home/coder/my-farm-advisor-runtime`)
on this machine. The portable, runtime-relative input paths are recorded in
[`selection.yaml`](selection.yaml).

Exact prototype sources:

- CDL composition table:
  `/home/coder/my-farm-advisor-runtime/data-pipeline/growers/assignment-illinois-grower/farms/illinois-demo-farm/derived/tables/illinois_demo_cdl_2019_2023_full_composition.csv`
- Field metadata:
  `/home/coder/my-farm-advisor-runtime/data-pipeline/growers/assignment-illinois-grower/farms/illinois-demo-farm/fields/il-r1/field.json`
- Field boundary:
  `/home/coder/my-farm-advisor-runtime/data-pipeline/growers/assignment-illinois-grower/farms/illinois-demo-farm/fields/il-r1/boundary/field_boundary.geojson`
- Daily weather:
  `/home/coder/my-farm-advisor-runtime/data-pipeline/growers/assignment-illinois-grower/farms/illinois-demo-farm/fields/il-r1/weather/daily_weather.csv`
- Sentinel-2 NDVI:
  `/home/coder/my-farm-advisor-runtime/data-pipeline/growers/assignment-illinois-grower/farms/illinois-demo-farm/fields/il-r1/satellite/sentinel/2023/` (six dated scene subdirectories, `*_ndvi.tif`)
- Sentinel scene-classification layers (SCL), where present:
  the matching scene subdirectories under
  `/home/coder/my-farm-advisor-runtime/data-pipeline/growers/assignment-illinois-grower/farms/illinois-demo-farm/fields/il-r1/satellite/sentinel/2023/` (`*_scl.tif`)

Weather rows identify `field_id=il-r1` and one coordinate pair
(40.77969110732404, -87.80133813970892), which falls inside the selected
field boundary. The `field.json` identifier is `IL_R1`, while the boundary,
CDL, and weather records use `il-r1`; selection matching uses the shared slug
and source-record ID, and this case difference is recorded rather than
silently normalized. Its CSV columns include `date`, `T2M_MAX`, `T2M_MIN`, and
`PRECTOTCORR`; these support daily temperature extremes, precipitation
accumulation, and a cumulative GDD calculation once the dashboard documents
the configured capped GDD convention. No weather values are filled or imputed.

## Coverage and limitations

| Year | CDL dominant class (code; share) | Sentinel NDVI Apr–Oct | Dates | Largest gap |
|---|---|---:|---|---:|
| 2021 | Corn (1; 98.78%) | 6 | Apr 30–Sep 27 | 55 days |
| 2022 | Soybeans (5; 98.94%) | 5 | Jun 29–Oct 2 | 40 days |
| 2023 | Corn (1; 98.19%) | 6 | May 10–Oct 2 | 40 days |

For each of 2021–2025, `daily_weather.csv` contains 214 unique dates in the
selected window, with no duplicate or missing dates and no missing or
non-finite precipitation, `T2M_MIN`, or `T2M_MAX` values. Full file coverage
is January 1, 2021–December 31, 2025. The same field has Sentinel observations
in all five years, but the inspected CDL composition table ends in 2023.
Therefore the **currently jointly supported multi-year set is 2021–2023**;
2024–2025 cannot be treated as supported dashboard years from these inputs
until field-year CDL records are available. No pipeline was rerun and no data
was downloaded to fill that gap.

The prototype's six Sentinel scenes are dated May 10, June 9, July 19,
August 28, September 2, and October 2. The largest gap is 40 days. The
available SCL layers showed no Sentinel cloud/shadow classes (3, 8, 9, 10, or
11) in the inspected scene samples; NDVI valid pixels are reported separately
from SCL classes. Availability and quality are distinct: scenes exist on the
listed dates, but they do not provide continuous daily vegetation observations.
There is also a March 1 Sentinel NDVI scene in 2023; it is outside the stated
April–October seasonal window and is not counted in the six-observation
seasonal total.

## Candidate comparison

The selection prioritized complete required data, correct year-specific CDL
labels, usable seasonal Sentinel observations, and regularity of observation
dates—not a dramatic NDVI pattern.

| Candidate | CDL dominant class | Sentinel Apr–Oct | Weather Apr–Oct | Assessment |
|---|---|---:|---|---|
| **il-r1 / 2023** | Corn (1), 98.19% | 6; max gap 40 days | 214/214 dates; no missing precip/Tmin/Tmax | Selected; six scenes retained valid NDVI pixels and no sampled SCL cloud/shadow class. |
| il-r1 / 2021 | Corn (1), 98.78% | 6; max gap 55 days | Complete | Usable, but less regular dates. |
| il-r1 / 2022 | Soybeans (5), 98.94% | 5; max gap 40 days | Complete | Usable, but fewer observations and season begins June 29. |
| ia-r2 / 2021 | Corn (1), 98.71% | 7; max gap 55 days | Complete | More scenes, but a larger maximum gap than the selected candidate. |
| ia-r2 / 2022 | Soybeans (5), 98.31% | 7; one scene only 1.4% valid pixels | Complete | Lower usable observation coverage. |
| ia-r2 / 2023 | Corn (1), 98.71% | 7; one scene 0% valid pixels | Complete | Lower usable observation coverage. |

## Review / reproduce the source checks

Set `RUNTIME_ROOT` to
`$DATA_PIPELINE_DATA_ROOT/data-pipeline`. Inspect the selected config first,
then review its CDL rows and Sentinel inventory without running a pipeline:

```bash
cat my-farm-advisor/eda/eda-seasonal-dashboard/selection.yaml
awk -F, 'NR == 1 || ($1 == "il-r1" && ($2 == 2021 || $2 == 2022 || $2 == 2023))' \
  "$RUNTIME_ROOT/growers/assignment-illinois-grower/farms/illinois-demo-farm/derived/tables/illinois_demo_cdl_2019_2023_full_composition.csv"
find "$RUNTIME_ROOT/growers/assignment-illinois-grower/farms/illinois-demo-farm/fields/il-r1/satellite/sentinel/2023" \
  -type f \( -name '*_ndvi.tif' -o -name '*_scl.tif' \) -print | sort
head -1 "$RUNTIME_ROOT/growers/assignment-illinois-grower/farms/illinois-demo-farm/fields/il-r1/weather/daily_weather.csv"
```

## Metrics and missing-data policy

- The daily axis is April 1–October 31 inclusive. Weather is reindexed to that
  axis; missing dates/values remain null. Precipitation and GDD cumulative
  series become unavailable from the first missing required daily input rather
  than treating a gap as zero.
- Sentinel field-mean NDVI uses valid pixels inside the field-boundary polygon,
  excluding SCL cloud, shadow, cirrus, and snow classes 3, 8, 9, 10, and 11
  after nearest-neighbor reprojection to the NDVI grid when the matching SCL
  raster is available. NDVI remains null on non-scene dates; it is not
  daily-interpolated. The cumulative panel estimates trapezoidal area
  `(NDVI_i + NDVI_(i+1))/2 × elapsed_days` only between observed scenes no more
  than 45 days apart. It does not extrapolate before the first or after the
  last scene, and excluded gaps are reported in the CSV.
- Daily precipitation is `PRECTOTCORR` in mm/day, with cumulative mm starting
  April 1. Temperature plots daily `T2M`, `T2M_MIN`, and `T2M_MAX` in °C.
- Daily GDD is `max(0, ((min(Tmax, 30) + max(Tmin, 10))/2) - 10)`; cumulative
  °C-days start April 1. This capped convention follows repository corn-GDD
  practice. For the 2022 soybean CDL season it is generic thermal time, not a
  soybean stage or maturity prediction.
- Configurable event defaults: heavy rain ≥25 mm/day; hot Tmax ≥32°C for two
  consecutive days; cool T2M ≤15°C for three consecutive days; NDVI drop ≥0.15
  or rise ≥0.15 and ≥0.01 NDVI/day between observations no more than 45 days
  apart. Consecutive rain days are grouped. Callouts describe measured values
  and dates only; they do not attribute NDVI changes to weather.

## Assignment 3: seasonal field dashboard

**Workflow:** Seasonal Dashboard in
`my-farm-advisor/eda/eda-seasonal-dashboard/`. It renders shared-date NDVI,
precipitation, temperature/extremes, and cumulative-GDD panels.

**Prototype:** field `il-r1`, 2023, CDL Corn (code 1). Crop is selected from
the CDL composition table separately for each field-year.

**Inputs** (paths relative to `data-pipeline/`):
- Field metadata and boundary:
  `growers/assignment-illinois-grower/farms/illinois-demo-farm/fields/il-r1/field.json`
  and `growers/assignment-illinois-grower/farms/illinois-demo-farm/fields/il-r1/boundary/field_boundary.geojson`
- CDL composition:
  `growers/assignment-illinois-grower/farms/illinois-demo-farm/derived/tables/illinois_demo_cdl_2019_2023_full_composition.csv`
- NASA POWER daily weather:
  `growers/assignment-illinois-grower/farms/illinois-demo-farm/fields/il-r1/weather/daily_weather.csv`
- Sentinel-2 NDVI and matching SCL, when available:
  `growers/assignment-illinois-grower/farms/illinois-demo-farm/fields/il-r1/satellite/sentinel/<year>/*/*_{ndvi,scl}.tif`

The weather metrics are daily and cumulative precipitation (`PRECTOTCORR`),
daily mean/minimum/maximum temperature (`T2M`, `T2M_MIN`, `T2M_MAX`), and
cumulative GDD. GDD uses a 10°C base, 30°C Tmax cap, and capped-mean method:
`max(0, ((min(Tmax, 30) + max(Tmin, 10)) / 2) - 10)`. NDVI accumulation is
trapezoidal between scenes no more than 45 days apart; there is no daily NDVI
imputation.

**Rerun** from the repository root:

```bash
export DATA_PIPELINE_DATA_ROOT=/home/coder/my-farm-advisor-runtime
# Fetch the separate SPI cache if it is missing or needs refreshing.
python3 my-farm-advisor/eda/eda-seasonal-dashboard/scripts/fetch_spi_history.py
python3 my-farm-advisor/eda/eda-seasonal-dashboard/scripts/seasonal_dashboard.py --year 2023
# Run this field for all configured years: 2021, 2022, and 2023.
python3 my-farm-advisor/eda/eda-seasonal-dashboard/scripts/seasonal_dashboard.py --all-supported-years
```

Generated under `$DATA_PIPELINE_DATA_ROOT/data-pipeline/eda/seasonal-dashboard/`:
`il-r1_2023_seasonal_dashboard.png` and
`il-r1_2023_event_summary.json`. The summary includes measured event values,
units, dates, panel, callout text, and whether each callout is shown. The
inspected runtime also has 2021 and 2022 PNG/CSV outputs; their event-summary
JSON files are not currently present. SPI history is cached separately at
`eda/seasonal-dashboard/spi_precip_daily_1991_2025.csv`.

Optional SPI-3 uses NASA POWER daily point `PRECTOTCORR`, rolling three-month
totals, and calendar-ending-month Gamma maximum-likelihood fits with zero
probability adjustment against the 1991–2020 baseline. It is meteorological
precipitation context, not field soil moisture or crop stress. Sentinel
observations are sparse (six in-season scenes for 2023); the supported years
stop at 2023 because the available CDL table ends there, despite weather
coverage through 2025. Soybean GDD is generic thermal time, not a crop-stage
prediction.

Run the focused checks with
`python3 -m pytest my-farm-advisor/eda/eda-seasonal-dashboard/tests`.
