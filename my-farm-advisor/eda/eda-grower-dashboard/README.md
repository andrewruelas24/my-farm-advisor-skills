# Grower-Level Interactive Dashboard

An interactive, reusable Dash application for exploring canonical farm data.
The satellite-backed map uses Leaflet directly for field
outlines and labels; Plotly renders the linked analysis charts. Selecting a
field from the map or picker filters the KPI cards and every chart. The app is
read-only: farm inputs remain in the external data runtime, and it writes no
dashboard output into the repository.

## What the dashboard shows

1. **Executive field-entry callout and KPI cards** — the callout highlights
   verified poorly drained fields with a soil-moisture and trafficability check
   before heavy equipment enters. The overview cards retain field count,
   validated acreage, and NDVI overlay coverage; selecting a field shows its
   specific acreage, crop history, weather dates, NDVI, and soil coverage.
2. **Satellite field map** — Esri World Imagery basemap, all valid farm
    boundaries labeled Field 1 through Field 10, click-to-select, hover field
    insight summaries, plus toggles
    for SSURGO map-unit polygons, a comparable in-season NDVI snapshot, and a
    wet-field comparison that shows only fields with verified poorly drained
    SSURGO evidence. Each overlay reports coverage and stays unavailable where
    runtime data is absent. **Recenter map** clears field selection and the
    wet-only filter, then fits the full field set. Field selection and **Show
    all fields** controls are below the map and legend.
3. **Linked charts** — compact colored year-by-field crop rotation table, corn/soybean year counts,
   farm-area NASA POWER precipitation, a year-by-month Fahrenheit temperature
    heatmap, corn GDD threshold-day screens, an
   acquisition-date NDVI time series, and SSURGO soil indicators. They
   show all fields by default and filter to the selected field. Chart panels
   reserve enough height for axis labels and legends, with a single-column
   layout on narrower screens.
4. **Field-aware Insights** — SSURGO and NDVI boxes summarize observed values,
   changes, and comparisons where the data support them. They update with
   field selection and disappear when no usable evidence is available.
5. **Field evidence and next steps** — selected field details, verified
   drainage source trace, and a ground-condition check prompt where SSURGO
   evidence indicates poor drainage.
6. **Farmer’s Executive Overview** — a repeatable, farm-wide narrative derived
   from the loaded crop history, verified SSURGO summaries, NDVI time series,
   and NASA POWER weather. It interprets coverage and values in practical
   corn/soybean planning terms without presenting yield predictions, current
   wetness, or field prescriptions. Input-quality warnings remain available in
   a collapsed note beneath the overview.

## Setup

Set `DATA_PIPELINE_DATA_ROOT` to the absolute external runtime root that
contains `data-pipeline/`. For example:

```bash
export DATA_PIPELINE_DATA_ROOT=/home/coder/my-farm-advisor-runtime
```

Install the dashboard's dependencies into the My Farm Advisor runtime
environment (or another dedicated environment):

```bash
"$DATA_PIPELINE_DATA_ROOT/data-pipeline/.venv/bin/python" -m pip install \
  -r my-farm-advisor/eda/eda-grower-dashboard/requirements.txt
```

The dependency manifest is
[`requirements.txt`](requirements.txt). It includes Dash and Plotly for the
web UI/charts, Dash Leaflet for reusable geometry helpers,
Pandas and NumPy for tabular/numeric work, Shapely and PyProj for field
geometry and acreage checks, and Rasterio/Pillow for NDVI sampling and
in-memory overlay previews. Runtime installations should use the data-pipeline
virtual environment or a separate environment; do not install into the
repository checkout.

The runtime can also be bootstrapped using the data-pipeline install
instructions in `my-farm-advisor/data-pipeline/README.md`.

## Run

From the repository root:

```bash
export DATA_PIPELINE_DATA_ROOT=/home/coder/my-farm-advisor-runtime
"$DATA_PIPELINE_DATA_ROOT/data-pipeline/.venv/bin/python" \
  my-farm-advisor/eda/eda-grower-dashboard/scripts/grower_dashboard.py \
  --grower assignment-iowa-grower \
  --farm iowa-demo-farm
```

Open the printed local URL in the Coder preview/browser. Use `--host` and `--port` to change
the bind address or port. The app does not expose itself to a network unless
the operator explicitly binds a non-loopback host.

For Coder port forwarding, the default `127.0.0.1:8050` is local to the
workspace. If the Coder preview requires a workspace interface bind, use
`--host 0.0.0.0 --port 8050` only within the trusted Coder workspace, then
open the forwarded port in the Coder UI.

## Public deployment with Dokploy and Cloudflare

This folder includes a Dokploy-ready `Dockerfile` and `docker-compose.yml`.
The container serves the live Dash application with Gunicorn on port `8050`;
it is not a static HTML export. Keep farm data outside the image and repository:
the Compose service mounts the server-side runtime read-only at `/runtime`.

### Prepare the farm data on the Dokploy host

Copy the complete farm directory to this canonical path on the server:

```text
/opt/final-dashboard/runtime/data-pipeline/growers/assignment-iowa-grower/farms/iowa-demo-farm/
```

For the Iowa assignment runtime, the farm folder is approximately 275 MB. From
the machine that has the runtime directory, copy it with (replace the SSH user
and host with your Dokploy server):

```bash
ssh <user>@<dokploy-server> \
  'sudo mkdir -p /opt/final-dashboard/runtime/data-pipeline/growers/assignment-iowa-grower/farms'
rsync -a --info=progress2 \
  "${DATA_PIPELINE_DATA_ROOT:?Set this to the runtime root}/data-pipeline/growers/assignment-iowa-grower/farms/iowa-demo-farm/" \
  <user>@<dokploy-server>:/opt/final-dashboard/runtime/data-pipeline/growers/assignment-iowa-grower/farms/iowa-demo-farm/
```

Ensure the Dokploy Docker host can read the copied files. Do not put the runtime
folder in Git or bake it into the container image.

### Deploy in Dokploy

1. Push the dashboard changes to a Git remote that Dokploy can access.
2. Create a Docker Compose application from that repository. Set its Compose
   file/base directory to `my-farm-advisor/eda/eda-grower-dashboard/`.
3. Set the service environment variable `FARM_RUNTIME_DIR` to
   `/opt/final-dashboard/runtime`. The compose file defaults `GROWER` and
   `FARM` to `assignment-iowa-grower` and `iowa-demo-farm`.
4. Deploy the `dashboard` service and verify its health check at `/healthz`.
   Configure Dokploy's domain routing to the `dashboard` service on container
   port `8050`, with HTTPS enabled.

### Connect the Cloudflare domain

In Cloudflare DNS, point `final-dashboard.aranalytics-dashboard.com` to the
public endpoint Dokploy uses for HTTP(S) ingress (the server IP or the target
Dokploy specifies). Enable proxying if desired. In Dokploy, attach that exact
hostname to the dashboard service and issue its HTTPS certificate. Set
Cloudflare SSL/TLS mode to **Full (strict)** after Dokploy's certificate is
active.

This deployment is intentionally public and has no login. Anyone who knows the
URL can view the farm boundaries, crop history, soil summaries, and weather
context. Confirm that the data is approved for public access before deploying.
The map also needs outbound access to Leaflet's CDN and Esri imagery tiles.

Run a read-only input and metric preflight without starting the server:

```bash
"$DATA_PIPELINE_DATA_ROOT/data-pipeline/.venv/bin/python" \
  my-farm-advisor/eda/eda-grower-dashboard/scripts/grower_dashboard.py \
  --grower assignment-iowa-grower \
  --farm iowa-demo-farm \
  --check-data
```

## Data rules and interpretation

- Runtime inputs are read from
  `$DATA_PIPELINE_DATA_ROOT/data-pipeline/growers/<grower>/farms/<farm>/`.
  The farm's inventory, boundaries, tables, and field directories determine
  what is available; the app does not assume every farm has Iowa's assets.
- Acreage is computed geodesically from valid WGS84 boundary geometry and
  shown only when each inventory field has a valid matching polygon and its
  computed area agrees with the boundary's reported acreage within 5%.
  These source polygons are not proof of ownership.
- Rotation history is limited to the source table's years (for this assignment,
  2019–2023). Heuristic suggestions must be checked against newer planting
  records before operational use.
- Weather is NASA POWER point/grid data, not a set of independent weather
  stations. Monthly rainfall is omitted when any expected daily precipitation
  value is missing; missing values are never replaced with zero. Shared POWER
  grid cells are counted once per date for the farm-level weather series.
- Temperature displays convert NASA POWER Celsius readings to Fahrenheit.
  Corn GDD threshold-day counts use Iowa State's 50°F base / 86°F upper-limit
  method. They are screening indicators, not crop-stress diagnoses; the corn
  method is not applied to soybeans.
- NDVI is a vegetation indicator, not a direct yield or crop-health diagnosis.
  The comparison uses a common sensor, year, and scene dates, field-interior pixels, and
  available cloud/quality masks. It requires at least three usable in-season
  scenes per field; coverage counts and dates appear with the chart.
- SSURGO map-unit/component data are modeled soil information, not field
  sampling. A drainage summary is displayed as verified only when its summary
  source is SSURGO and both its drainage class and dominant soil name match
  component/horizon rows in `*full_ssurgo.csv`. The wet-field analysis requires
  this match and explicitly identifies its represented fields. Terrain
  summaries show source/conditioning caveats from their manifests.
- The soil panel displays the pipeline-provided field summaries without
  recomputing or combining them into a score: organic matter is reported in %,
  soil pH is unitless, and total available water storage is reported in
  inches. Organic matter describes soil organic material, pH describes
  acidity/alkalinity, and available water storage estimates plant-available
  water held in the soil profile; none is a direct measurement of current
  field moisture or a standalone soil-health verdict.
- The dashboard keeps one SSURGO soil-indicator chart: the redesigned
  farm/selected-field comparison in the main analysis panel. Wet-field detail
  retains its comparison table and source evidence without embedding duplicate
  soil charts.
- An absent record is displayed as unavailable. It does not mean zero,
  healthy, low-risk, or that the physical condition is absent. Weather and
  NDVI are displayed as context, not as evidence that one caused the other.

## Iowa assignment coverage example

The current runtime contains ten inventory fields with crop-rotation and
weather records. NDVI rasters and terrain summaries are available for
`ia-r1`, `ia-r2`, and `ia-r3`; the existing numeric SSURGO summaries cover
`ia-r2` and `ia-r3`. SSURGO source files can exist without a derived summary,
so the dashboard reports source coverage and summary coverage separately.
For `ia-r2` and `ia-r3`, the summary identifies dominant soil Webster and
Poorly drained; the full SSURGO table has matching mukey `408334`, component
share `85%`, and two horizon rows (0–25 cm and 25–51 cm) per field. These
records verify the displayed drainage classification, but do not measure
present-day soil moisture.

The field picker or map selection filters cards and charts; **Show all fields**
returns to farm-wide values. Map overlay toggles do not change the verified
coverage rules and do not classify fields with missing layers as dry or low
risk.

See [DASHBOARD_INFO.md](DASHBOARD_INFO.md) for chart-by-chart plain-English
interpretation, input sources, limitations, and AI-use notes.

## Final project workflow and outputs

From the repository root, set `DATA_PIPELINE_DATA_ROOT` to the runtime containing
`data-pipeline/`, then run the read-only preflight and start the dashboard:

```bash
"$DATA_PIPELINE_DATA_ROOT/data-pipeline/.venv/bin/python" \
  my-farm-advisor/eda/eda-grower-dashboard/scripts/grower_dashboard.py \
  --grower assignment-iowa-grower --farm iowa-demo-farm --check-data

"$DATA_PIPELINE_DATA_ROOT/data-pipeline/.venv/bin/python" \
  my-farm-advisor/eda/eda-grower-dashboard/scripts/grower_dashboard.py \
  --grower assignment-iowa-grower --farm iowa-demo-farm
```

The current runtime preflight reports 10 fields and 3,696.7 validated acres;
crop rotation and weather cover 10/10 fields, NDVI covers 3/10, and SSURGO
source files cover 10/10 while map polygons, numeric summaries, and verified
drainage cover 2/10. Terrain summaries cover 3/10 fields, but conditioning is
unavailable; treat those values as preliminary. The implemented output is an
interactive browser dashboard; the app writes no HTML or report file.

The `Dockerfile` and `docker-compose.yml` describe container packaging, but a
Dokploy deployment is not verified. The current public link uses the workspace
cf-pin tunnel, not Dokploy.
