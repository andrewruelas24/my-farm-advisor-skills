from __future__ import annotations

import csv
import json
import sys
import tempfile
import unittest
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pandas as pd
from pyproj import Geod
from shapely.geometry import Polygon, mapping

SCRIPT_DIR = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPT_DIR))

import grower_dashboard as dashboard  # noqa: E402


class GrowerDashboardTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.runtime = Path(self.temp.name)
        self.farm_path = (
            self.runtime
            / "data-pipeline"
            / "growers"
            / "test-grower"
            / "farms"
            / "test-farm"
        )
        (self.farm_path / "manifests").mkdir(parents=True)
        (self.farm_path / "boundary").mkdir()
        tables = self.farm_path / "derived" / "tables"
        tables.mkdir(parents=True)
        for field_id in ("field-a", "field-b"):
            (self.farm_path / "fields" / field_id / "soil").mkdir(parents=True)
            soil_path = self.farm_path / "fields" / field_id / "soil" / "ssurgo_soil_types.geojson"
            soil_path.write_text("{}", encoding="utf-8")

        with (self.farm_path / "manifests" / "field-inventory.csv").open("w", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(["field_id"])
            writer.writerows([["field-a"], ["field-b"]])

        geod = Geod(ellps="WGS84")
        features = []
        for field_id, west in (("field-a", -93.5), ("field-b", -93.49)):
            polygon = Polygon(
                [
                    (west, 42.0),
                    (west + 0.005, 42.0),
                    (west + 0.005, 42.005),
                    (west, 42.005),
                    (west, 42.0),
                ]
            )
            acres = abs(geod.geometry_area_perimeter(polygon)[0]) / 4046.8564224
            features.append(
                {
                    "type": "Feature",
                    "properties": {"field_id": field_id, "area_acres": acres, "county": "Test"},
                    "geometry": mapping(polygon),
                }
            )
        (self.farm_path / "boundary" / "field_boundaries.geojson").write_text(
            json.dumps({"type": "FeatureCollection", "features": features}),
            encoding="utf-8",
        )

        rotation_rows = []
        for field_id in ("field-a", "field-b"):
            rotation_rows.append(
                {
                    "field_id": field_id,
                    "rotation_sequence": "Corn -> Soybeans -> Corn -> Soybeans -> Corn",
                    "corn_years": 3,
                    "soybean_years": 2,
                    "predicted_next_crop": "Soybeans",
                    "rotation_confidence": "high",
                }
            )
        pd.DataFrame(rotation_rows).to_csv(tables / "test_crop_rotation.csv", index=False)
        pd.DataFrame(
            [
                {
                    "field_id": "field-a",
                    "soil_source": "ssurgo",
                    "drainage_class": "Poorly drained",
                    "avg_om_pct": 4.1,
                    "avg_ph": 6.5,
                    "total_aws_inches": 5.2,
                    "dominant_soil": "Test soil",
                }
            ]
        ).to_csv(tables / "test_ssurgo_summary.csv", index=False)
        pd.DataFrame(
            [
                {
                    "field_id": "field-a",
                    "mukey": "test-mukey",
                    "compname": "Test soil",
                    "comppct_r": 80,
                    "drainagecl": "Poorly drained",
                    "hzdept_r": 0,
                    "hzdepb_r": 25,
                    "soil_source": "ssurgo",
                },
                {
                    "field_id": "field-a",
                    "mukey": "test-mukey",
                    "compname": "Test soil",
                    "comppct_r": 80,
                    "drainagecl": "Poorly drained",
                    "hzdept_r": 25,
                    "hzdepb_r": 51,
                    "soil_source": "ssurgo",
                },
            ]
        ).to_csv(tables / "test_full_ssurgo.csv", index=False)
        pd.DataFrame(
            [
                {
                    "field_id": "field-a",
                    "status": "complete",
                    "synthetic_fixture": False,
                    "conditioning_status": "complete",
                    "slope_percent_p50": 1.3,
                    "elevation_min_m": 200,
                    "elevation_max_m": 210,
                }
            ]
        ).to_csv(tables / "test_dem_summary.csv", index=False)

        dates = pd.date_range("2023-04-01", "2023-10-31")
        weather = pd.DataFrame(
            [
                {
                    "field_id": field_id,
                    "lat": 42.0,
                    "lon": -93.5,
                    "date": observed,
                    "PRECTOTCORR": 1.0,
                    "T2M": 15.0,
                    "T2M_MIN": 10.0,
                    "T2M_MAX": 20.0,
                }
                for field_id in ("field-a", "field-b")
                for observed in dates
            ]
        )
        weather.to_csv(tables / "test_weather_2021_2025.csv", index=False)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_coverage_area_and_wet_field_detection(self) -> None:
        data = dashboard.load_farm_data(self.runtime, "test-grower", "test-farm")
        self.assertEqual(data.coverage()["fields"], 2)
        self.assertEqual(data.coverage()["rotation"], 2)
        self.assertEqual(data.coverage()["weather"], 2)
        self.assertEqual(data.coverage()["soil_summary"], 1)
        self.assertEqual(data.coverage()["terrain"], 1)
        self.assertTrue(data.acreage_valid)
        self.assertGreater(sum(data.acreage_by_field.values()), 0)
        self.assertEqual(data.wet_fields, ["field-a"])
        self.assertEqual(dashboard.field_display_name(data, "field-a"), "Field 1")
        self.assertEqual(dashboard.field_display_name(data, "field-b"), "Field 2")
        self.assertEqual(dashboard._visible_map_fields(data, wet_only=True), ["field-a"])
        wet_map_layers = dashboard._field_map_layers(
            data,
            dashboard._visible_map_fields(data, wet_only=True),
            None,
        )
        self.assertEqual(len(wet_map_layers), 2)  # one boundary and its label
        self.assertEqual(
            dashboard._terrain_conditioning_label("skipped_backend_unavailable"),
            "Terrain conditioning unavailable",
        )
        trace = dashboard._verified_drainage_by_field(data)["field-a"]
        self.assertEqual(trace["rows"][0]["mukey"], "test-mukey")
        self.assertEqual(len(trace["rows"]), 2)

        data.dem.loc[:, "conditioning_status"] = "skipped_backend_unavailable"
        terrain_detail = json.dumps(
            dashboard._detail_panel(data, "field-a").to_plotly_json(),
            default=str,
        )
        self.assertIn("Terrain conditioning unavailable", terrain_detail)
        self.assertIn("slope and elevation may include uncorrected surface artifacts", terrain_detail)
        self.assertNotIn("skipped_backend_unavailable", terrain_detail)

    def test_unmatched_summary_drainage_is_not_shown_as_verified(self) -> None:
        data = dashboard.load_farm_data(self.runtime, "test-grower", "test-farm")
        data.soil.loc[data.soil["field_id"].eq("field-a"), "drainage_class"] = "Well drained"
        self.assertEqual(data.wet_fields, [])
        figure = dashboard.field_map_figure(data, layer="drainage")
        self.assertEqual(figure.data[0].fillcolor, dashboard.COLORS["missing"])

    def test_missing_rain_does_not_become_zero(self) -> None:
        rows = pd.DataFrame(
            [
                {
                    "field_id": "field-a",
                    "lat": 42.0,
                    "lon": -93.5,
                    "date": pd.Timestamp("2023-04-01") + timedelta(days=offset),
                    "PRECTOTCORR": None if offset == 0 else 1.0,
                }
                for offset in range(30)
            ]
        )
        monthly, _ = dashboard._weather_monthly_grid_means(rows)
        self.assertFalse(monthly.empty)
        self.assertTrue(monthly["rain_mm"].isna().all())
        self.assertTrue(monthly["grid_count"].eq(0).all())

    def test_recenter_callback_fits_inventory_and_clears_wet_filter(self) -> None:
        data = dashboard.load_farm_data(self.runtime, "test-grower", "test-farm")
        app = dashboard.create_app(data)
        client = app.server.test_client()
        map_key = next(key for key in app.callback_map if "field-map.data-map-state" in key)
        map_callback = next(
            callback
            for callback in app._callback_list
            if "field-map.data-map-state" in callback["output"]
        )
        self.assertTrue(map_callback["prevent_initial_call"])
        map_outputs = [
            {"id": output.component_id, "property": output.component_property}
            for output in app.callback_map[map_key]["output"]
        ]
        map_response = client.post(
            "/_dash-update-component",
            json={
                "output": map_key,
                "outputs": map_outputs,
                "inputs": [
                    {"id": "map-layer-toggles", "property": "value", "value": ["soil", "wet"]},
                    {"id": "selected-field", "property": "data", "value": "field-a"},
                    {"id": "recenter-map", "property": "n_clicks", "value": 3},
                ],
                "state": [
                    {
                        "id": "map-visible-fields",
                        "property": "data",
                        "value": data.fields,
                    }
                ],
                "changedPropIds": ["recenter-map.n_clicks"],
            },
        )
        self.assertEqual(map_response.status_code, 200)
        map_update = json.loads(
            map_response.get_json()["response"]["field-map"]["data-map-state"]
        )
        self.assertEqual(map_update["bounds"], dashboard._map_bounds(data))
        self.assertTrue(map_update["fit_bounds"])
        self.assertEqual(map_update["visible_fields"], data.fields)
        self.assertEqual(
            len(map_update["fields"]),
            len(data.fields),
        )

        filter_key = next(
            key for key in app.callback_map if key.startswith("map-layer-toggles.value")
        )
        filter_response = client.post(
            "/_dash-update-component",
            json={
                "output": filter_key,
                "outputs": {"id": "map-layer-toggles", "property": "value"},
                "inputs": [{"id": "recenter-map", "property": "n_clicks", "value": 3}],
                "state": [{"id": "map-layer-toggles", "property": "value", "value": ["soil", "wet"]}],
                "changedPropIds": ["recenter-map.n_clicks"],
            },
        )
        self.assertEqual(filter_response.status_code, 200)
        self.assertEqual(
            filter_response.get_json()["response"]["map-layer-toggles"]["value"],
            [
                name
                for name, available in (
                    ("soil", bool(data.soil_map_features)),
                    ("ndvi", bool(data.ndvi_overlays)),
                )
                if available
            ],
        )

    def test_plotly_views_and_dash_routes_render(self) -> None:
        data = dashboard.load_farm_data(self.runtime, "test-grower", "test-farm")
        overview_cards = json.dumps(
            [card.to_plotly_json() for card in dashboard._summary_cards(data)],
            default=str,
        )
        for removed_card in (
            "Terrain summaries",
            "Verified drainage",
            "SSURGO map units",
            "Weather",
            "Rotation history",
            "Numeric soil summaries",
        ):
            self.assertNotIn(removed_card, overview_cards)
        callout = json.dumps(
            dashboard._executive_callout(data).to_plotly_json(),
            ensure_ascii=False,
            default=str,
        )
        self.assertIn("CHECK FIELD CONDITIONS BEFORE ENTRY", callout)
        self.assertIn("CHECK FIELD CONDITIONS BEFORE ENTRY ⚠️", callout)
        self.assertIn("Field 1 · SSURGO drainage class: Poorly drained", callout)
        self.assertIn(
            "Check soil moisture and trafficability before sending heavy equipment into the field.",
            callout,
        )
        self.assertIn("Heavy traffic on wet soil increases compaction risk.", callout)
        self.assertIn("Drainage information is available for 1 of 2 fields.", callout)

        rotation_table = dashboard.rotation_timeline_table(data)
        rotation_json = json.dumps(rotation_table.to_plotly_json(), default=str)
        self.assertIn("2019", rotation_json)
        self.assertIn("2023", rotation_json)
        self.assertIn("Soybeans", rotation_json)
        self.assertEqual(len(dashboard.crop_counts_figure(data).data), 2)
        field_rotation = dashboard.rotation_timeline_table(data, ["field-a"])
        self.assertIn("Field 1", json.dumps(field_rotation.to_plotly_json(), default=str))
        self.assertGreaterEqual(dashboard.weather_figure(data).layout.height, 440)
        graph = dashboard._analysis_graph("test-chart", dashboard.weather_figure(data))
        self.assertEqual(graph.style["height"], "440px")
        self.assertEqual(dashboard.weather_figure(data, ["field-a"]).data[0].name, "2023")
        self.assertIn(
            "Farm-area rainfall context",
            dashboard.weather_figure(data, ["field-a"]).layout.title.text,
        )
        self.assertIn("Farm-area rainfall context", dashboard.weather_figure(data).layout.title.text)
        self.assertIn("1 NASA POWER grid cell", dashboard.weather_figure(data).layout.title.text)
        self.assertNotIn("unique grid cells", dashboard.weather_figure(data).layout.title.text)
        temperature = dashboard._monthly_temperature_figure(data)
        self.assertIn("Farm-area monthly temperature", temperature.layout.title.text)
        self.assertIn("1 NASA POWER grid cell", temperature.layout.title.text)
        self.assertEqual(len(temperature.data), 1)
        self.assertIn("°F", temperature.layout.title.text)
        self.assertAlmostEqual(float(temperature.data[0].z[0][3]), 59.0)
        daily_gdd, grid_count = dashboard._corn_gdd_daily(data.weather)
        self.assertEqual(grid_count, 1)
        self.assertAlmostEqual(float(daily_gdd.iloc[0]["daily_gdd"]), 9.0)
        test_weather = data.weather.copy()
        april_first = pd.to_datetime(test_weather["date"]).eq(pd.Timestamp("2023-04-01"))
        test_weather.loc[april_first, "T2M_MIN"] = 5.0  # 41°F, floored to 50°F.
        test_weather.loc[april_first, "T2M_MAX"] = 31.0  # 87.8°F, capped to 86°F.
        clipped_daily, _ = dashboard._corn_gdd_daily(test_weather)
        april_first_gdd = clipped_daily.loc[
            clipped_daily["date"].eq(pd.Timestamp("2023-04-01")), "daily_gdd"
        ].iloc[0]
        self.assertAlmostEqual(float(april_first_gdd), 18.0)
        threshold = dashboard._corn_gdd_threshold_figure(data)
        threshold_titles = " ".join(
            annotation.text for annotation in threshold.layout.annotations
        )
        self.assertIn("Tmin < 50°F", threshold_titles)
        self.assertIn("Tmax > 86°F", threshold_titles)
        test_weather.loc[april_first, "T2M_MIN"] = 5.0
        test_weather.loc[april_first, "T2M_MAX"] = 31.0
        threshold = dashboard._corn_gdd_threshold_figure(
            replace(data, weather=test_weather)
        )
        self.assertEqual(float(threshold.data[0].z[0][3]), 1.0)
        self.assertEqual(float(threshold.data[1].z[0][3]), 1.0)
        ndvi_dates = pd.date_range("2025-05-01", periods=3, freq="10D")
        data.ndvi_sensor = "landsat"
        data.ndvi_year = 2025
        data.ndvi_summary = pd.DataFrame(
            [
                {
                    "field_id": field_id,
                    "date": observed,
                    "mean_ndvi": 0.5,
                    "valid_pixels": 80,
                    "field_pixels": 100,
                }
                for field_id in ("field-a", "field-b")
                for observed in ndvi_dates
            ]
        )
        ndvi = dashboard.ndvi_figure(data)
        self.assertIn("2025 in-season NDVI comparison", ndvi.layout.title.text)
        self.assertIn("image dates:", ndvi.layout.title.text)
        self.assertIn("Fields represented: 2/2", ndvi.layout.title.text)
        self.assertEqual({trace.name for trace in ndvi.data}, {"Field 1", "Field 2"})
        self.assertEqual(len(ndvi.data[0].x), 3)
        self.assertEqual(ndvi.layout.xaxis.title.text, "Satellite acquisition date")
        self.assertEqual(ndvi.data[0].mode, "lines+markers")
        self.assertEqual(len(dashboard.field_map_figure(data).data), 2)
        self.assertEqual(len(dashboard.field_map_figure(data, included_fields=data.wet_fields).data), 1)
        self.assertEqual(len(dashboard.field_map_figure(data, included_fields=[]).data), 0)
        self.assertEqual(len(dashboard._field_collection(data)["features"]), 2)
        self.assertEqual(len(dashboard._field_labels(data)), 2)
        self.assertIsNotNone(dashboard._detail_panel(data, "field-a"))
        wet_detail = dashboard._detail_panel(data, data.wet_fields[0])
        wet_detail_json = json.dumps(wet_detail.to_plotly_json(), default=str)
        self.assertIn("Wet-field comparison", wet_detail_json)
        self.assertNotIn('"type": "Graph"', wet_detail_json)
        hover_text = json.dumps(
            dashboard._field_map_layers(data, data.fields, None)[0].to_plotly_json(),
            default=str,
        )
        self.assertIn('"smoothFactor": 0', hover_text)
        self.assertIn("Field insights", hover_text)
        self.assertIn("poorly drained", hover_text)
        self.assertIn("Historical rotation heuristic lists Soybeans next", hover_text)
        soil_insights = json.dumps(
            dashboard._ssurgo_insights(data, "field-a").to_plotly_json(),
            default=str,
        )
        self.assertIn("Insights", soil_insights)
        self.assertIn("Organic matter", soil_insights)
        self.assertIn("4.10", soil_insights)
        self.assertNotIn("map-based estimate", soil_insights)
        data.soil = pd.concat(
            [
                data.soil,
                pd.DataFrame(
                    [
                        {
                            "field_id": "field-b",
                            "soil_source": "ssurgo",
                            "drainage_class": "Well drained",
                            "avg_om_pct": 8.0,
                            "avg_ph": 6.8,
                            "total_aws_inches": 4.0,
                            "dominant_soil": "Other soil",
                        }
                    ]
                ),
            ],
            ignore_index=True,
        )
        peer_insights = json.dumps(
            dashboard._ssurgo_insights(data, "field-a").to_plotly_json(),
            default=str,
        )
        self.assertIn("other summarized fields' median (8.00%", peer_insights)
        ndvi_insights = json.dumps(
            dashboard._ndvi_insights(data, "field-a").to_plotly_json(),
            default=str,
        )
        self.assertIn("Insights", ndvi_insights)
        self.assertIn("unchanged", ndvi_insights)
        self.assertIn("0.500", ndvi_insights)
        soil_selected = dashboard.soil_indicators_figure(data, ["field-a"])
        self.assertIn("highlighted against available fields", soil_selected.layout.title.text)
        self.assertEqual(len(soil_selected.data), 3)
        no_evidence = dashboard.load_farm_data(self.runtime, "test-grower", "test-farm")
        no_evidence.rotation = pd.DataFrame()
        no_evidence.weather = pd.DataFrame()
        no_evidence.soil = no_evidence.soil.iloc[0:0]
        no_evidence.ndvi_summary = pd.DataFrame()
        self.assertIsNone(dashboard._ssurgo_insights(no_evidence, "field-b"))
        self.assertIsNone(dashboard._ndvi_insights(no_evidence, "field-b"))
        empty_hover = dashboard._field_map_layers(
            no_evidence, ["field-b"], None
        )[0].to_plotly_json()
        self.assertIsNone(empty_hover.get("props", {}).get("children"))
        self.assertEqual(dashboard._field_action_summaries(no_evidence, "field-b"), [])
        app = dashboard.create_app(data)
        client = app.server.test_client()
        self.assertEqual(client.get("/").status_code, 200)
        layout = client.get("/_dash-layout")
        self.assertEqual(layout.status_code, 200)
        self.assertIn(b"field-map", layout.data)
        self.assertIn(b"map-layer-toggles", layout.data)
        self.assertIn(b"Grower Dashboard", layout.data)
        self.assertIn(b"CHECK FIELD CONDITIONS BEFORE ENTRY", layout.data)
        self.assertIn(b"Farmer", layout.data)
        self.assertIn(b"Executive Overview", layout.data)
        self.assertIn(b"Field 1", layout.data)
        self.assertIn(b"wet-field comparison data", layout.data)
        self.assertIn(b"temperature-chart", layout.data)
        self.assertNotIn(b"gdd-chart", layout.data)
        self.assertNotIn(b"Corn growing degree days", layout.data)
        self.assertIn(b"temperature-threshold-chart", layout.data)
        self.assertEqual(layout.data.count(b'"soil-chart"'), 1)
        self.assertIn(b"Farm-area weather context", layout.data)
        self.assertIn(b"recenter-map", layout.data)
        self.assertIn(b'data-map-state', layout.data)
        self.assertIn(b'visible_fields', layout.data)
        self.assertIn(b'fit_bounds', layout.data)
        self.assertIn(b"rotation-table", layout.data)
        self.assertIn(b"ssurgo-insight", layout.data)
        self.assertIn(b"Data-quality notes", layout.data)
        self.assertIn(b"ndvi-insight", layout.data)
        layout_text = layout.get_data(as_text=True)
        farm_fields_start = layout_text.index("Farm fields")
        field_analysis_start = layout_text.index("Field analysis")
        farm_fields_markup = layout_text[farm_fields_start:field_analysis_start]
        self.assertGreater(farm_fields_markup.index("field-picker"), farm_fields_markup.index("Field outline"))
        self.assertGreater(farm_fields_markup.index("show-all-fields"), farm_fields_markup.index("Field outline"))
        self.assertEqual(client.get("/_dash-dependencies").status_code, 200)
        asset_response = client.get("/assets/grower_leaflet_map.js")
        self.assertEqual(asset_response.status_code, 200)
        self.assertIn(b"window.dash_clientside.set_props", asset_response.data)
        asset_response.close()

    def test_soil_overlay_keeps_each_feature_in_shared_svg_pane_and_style(self) -> None:
        data = dashboard.load_farm_data(self.runtime, "test-grower", "test-farm")
        soil_features = [
            {
                "type": "Feature",
                "properties": {"field_id": "field-a", "mukey": key},
                "geometry": mapping(
                    Polygon(
                        [
                            (-93.5, 42.0),
                            (-93.499, 42.0),
                            (-93.499, 42.001),
                            (-93.5, 42.001),
                            (-93.5, 42.0),
                        ]
                    )
                ),
            }
            for key in ("123", "456")
        ]
        data = replace(data, soil_map_features=soil_features)

        layers = dashboard._soil_map_overlay(data, True)
        self.assertEqual(len(layers), 2)
        for layer, feature in zip(layers, soil_features):
            props = layer.to_plotly_json()["props"]
            self.assertEqual(props["data"]["features"], [feature])
            self.assertNotIn("pane", props)
            self.assertEqual(props["style"]["weight"], 0.7)
            self.assertEqual(props["style"]["fillOpacity"], 0.58)
            self.assertEqual(props["style"]["fillColor"], dashboard._soil_color(feature["properties"]["mukey"]))
            self.assertEqual(props["options"], {"smoothFactor": 0})
        self.assertEqual(dashboard._soil_color("123"), "hsl(90 58% 58%)")

    def test_executive_overview_is_data_driven_and_retains_quality_notes(self) -> None:
        data = dashboard.load_farm_data(self.runtime, "test-grower", "test-farm")
        data.rotation.loc[data.rotation["field_id"].eq("field-b"), "rotation_sequence"] = (
            "Soybeans -> Corn -> Corn -> Corn -> Soybeans"
        )
        data.rotation.loc[data.rotation["field_id"].eq("field-b"), "history_start_year"] = 2019
        data.rotation.loc[data.rotation["field_id"].eq("field-b"), "history_end_year"] = 2023
        data.warnings.append("Fixture warning remains available.")

        overview = dashboard._executive_overview(data)
        overview_text = json.dumps(overview.to_plotly_json(), default=str)

        self.assertIn("Farmer", overview_text)
        self.assertIn("Executive Overview", overview_text)
        self.assertIn("1 of 2 fields", overview_text)
        self.assertIn("Field 2: 3 consecutive years of corn", overview_text)
        self.assertIn("2020", overview_text)
        self.assertIn("2022", overview_text)
        self.assertIn("Field 1", overview_text)
        self.assertIn("verified poorly drained SSURGO classifications", overview_text)
        self.assertIn("Numeric SSURGO summaries are available for 1 of 2 fields", overview_text)
        self.assertIn("NASA POWER daily records span", overview_text)
        self.assertIn("No comparable NDVI summaries are available", overview_text)
        self.assertIn("Data-quality notes", overview_text)
        self.assertIn("Fixture warning remains available.", overview_text)


if __name__ == "__main__":
    unittest.main()
