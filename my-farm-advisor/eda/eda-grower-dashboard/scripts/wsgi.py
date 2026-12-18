"""Production WSGI entrypoint for the Dokploy container."""

import os
from pathlib import Path

from flask import jsonify

import grower_dashboard


runtime_root = Path(os.environ.get("DATA_PIPELINE_DATA_ROOT", "/runtime"))
grower = os.environ.get("GROWER", "assignment-iowa-grower")
farm = os.environ.get("FARM", "iowa-demo-farm")
farm_data = grower_dashboard.load_farm_data(runtime_root, grower, farm)
app = grower_dashboard.create_app(farm_data)
app.index_string = (
    "<!DOCTYPE html><html><head>{%metas%}<title>{%title%}</title>"
    "{%favicon%}{%css%}<style>"
    + grower_dashboard._styles()
    + "</style></head><body>{%app_entry%}<footer>{%config%}{%scripts%}"
    "{%renderer%}</footer></body></html>"
)
server = app.server


@server.get("/healthz")
def healthz():
    return jsonify(status="ok", grower=grower, farm=farm)
