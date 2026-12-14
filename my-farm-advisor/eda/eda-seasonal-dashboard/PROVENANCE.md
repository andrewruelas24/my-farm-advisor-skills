# Provenance

This workflow documentation and selection configuration were authored for
My Farm Advisor Assignment 3. The selection is based on read-only inspection
of runtime assets under `/home/coder/my-farm-advisor-runtime/data-pipeline`;
those generated/runtime assets are not copied into this repository.

Input records inspected:

- Field metadata and boundary for `assignment-illinois-grower /
  illinois-demo-farm / il-r1`.
- Farm CDL composition table
  `illinois_demo_cdl_2019_2023_full_composition.csv`.
- Field `weather/daily_weather.csv` and its metadata.
- Field Sentinel-2 NDVI and SCL scene rasters for 2021–2025.
- Existing repository dominant-crop rule in
  `my-farm-advisor/data-pipeline/src/scripts/reporting/generate_ndvi_composites.py`
  and Sentinel cloud-mask classes in
  `my-farm-advisor/data-pipeline/src/scripts/lib/satellite_imagery.py`.

No external skill was imported. No runtime pipeline was rerun, and no data was
downloaded.
