---
name: eda-grower-dashboard
description: >
  Reusable interactive grower-level dashboard for field rotation, boundaries,
  weather, satellite vegetation, soil indicators, and terrain coverage.
license: Apache-2.0
metadata:
  author: Clayton Young / Superior Byte Works, LLC (@borealBytes)
  version: "0.1.0"
  skill-author: Clayton Young / Superior Byte Works, LLC (@borealBytes)
  skill-version: "0.1.0"
---

# Grower Dashboard

Use this workflow to explore farm-wide field coverage and drill into
field-level evidence in a Dash application with Plotly charts and maps.

## Start Here

- Read [README.md](README.md) for setup, inputs, run commands, and interpretation limits.
- Review [PROVENANCE.md](PROVENANCE.md) for data sources and lineage.
- Review [DASHBOARD_INFO.md](DASHBOARD_INFO.md) for plain-English chart meaning, verified Iowa evidence, limitations, and AI-use notes.
- Run `scripts/grower_dashboard.py` against a canonical grower and farm in the external runtime.
- Treat crop suggestions as historical heuristics; show absent coverage explicitly and never interpret missing data as zero or low risk.
- Only show SSURGO drainage labels as verified when the summary's drainage class and dominant soil name match `*full_ssurgo.csv` component/horizon records.
- Phrase equipment guidance as a prompt to check actual current field conditions; SSURGO and weather data are not live soil-moisture readings.
- Keep farm datasets, caches, and generated outputs outside this skill directory.
