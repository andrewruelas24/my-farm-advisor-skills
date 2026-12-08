---
name: eda-seasonal-dashboard
description: >
  Reusable field-season dashboard workflow using year-specific CDL crop,
  satellite NDVI, and daily weather inputs.
license: Apache-2.0
metadata:
  author: Clayton Young / Superior Byte Works, LLC (@borealBytes)
  version: "0.1.0"
  skill-author: Clayton Young / Superior Byte Works, LLC (@borealBytes)
  skill-version: "0.1.0"
---

# Seasonal Dashboard

Use this workflow to compare field-level vegetation and weather through a
crop-relevant season. It is designed to produce one image per supported year
for the same field, with crop identity taken from that field-year's CDL record.

## Start Here

- Read [README.md](README.md) for the current selection, inputs, limitations,
  and review steps.
- Read [selection.yaml](selection.yaml) for the field, prototype year,
  seasonal window, metrics, thresholds, and runtime-relative input paths.
- Do not infer crop identity from NDVI or carry a crop label across years.
- Run `scripts/seasonal_dashboard.py` for one configured year or
  `--all-supported-years`; it reselects that year's dominant CDL row.
- Review the aligned CSV and generated event callouts described in
  [README.md](README.md), especially sparse NDVI dates and excluded gaps.
- Generated imagery and intermediate outputs belong under the external
  data-pipeline runtime, never in this skill directory.
