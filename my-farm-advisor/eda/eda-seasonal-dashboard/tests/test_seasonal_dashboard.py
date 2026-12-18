from datetime import date
from pathlib import Path
import importlib.util

import numpy as np
import pandas as pd
import pytest


SCRIPT = Path(__file__).parents[1] / "scripts" / "seasonal_dashboard.py"
SPEC = importlib.util.spec_from_file_location("seasonal_dashboard", SCRIPT)
dashboard = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
SPEC.loader.exec_module(dashboard)


def _daily_precipitation_history(start="1989-01-01", end="2023-12-31"):
    dates = pd.date_range(start, end, freq="D")
    day_of_year = dates.day_of_year.to_numpy()
    values = 2.0 + (day_of_year % 19) * 0.35
    values[(day_of_year % 23) == 0] = 0.0
    return pd.DataFrame({"date": dates, "PRECTOTCORR": values})


def test_spi3_uses_30_baseline_samples_for_each_ending_month():
    spi = dashboard.calculate_spi3(
        _daily_precipitation_history(),
        target_year=2023,
        baseline_start_year=1991,
        baseline_end_year=2020,
        season_start_month=4,
        season_end_month=10,
    )
    assert spi["baseline_sample_n"].tolist() == [30] * 7
    assert spi["ending_month"].tolist() == list(range(4, 11))
    assert np.isfinite(spi["spi_3"]).all()


def test_spi3_rejects_missing_daily_history():
    history = _daily_precipitation_history()
    history = history.loc[history["date"] != pd.Timestamp("2000-05-03")]
    with pytest.raises(ValueError, match="missing calendar days"):
        dashboard.calculate_spi3(
            history,
            target_year=2023,
            baseline_start_year=1991,
            baseline_end_year=2020,
            season_start_month=4,
            season_end_month=10,
        )


def test_event_summary_preserves_event_callout_and_measurement():
    event = {
        "kind": "heavy_rain",
        "start": pd.Timestamp("2023-04-01"),
        "end": pd.Timestamp("2023-04-02"),
        "value": 30.0,
        "units": "mm total across event days",
        "panel": "precipitation",
        "text": "30.0 mm of rain fell Apr 1–Apr 2",
    }
    summary = dashboard.build_event_summary([event], field_slug="il-r1", year=2023)
    assert summary["field_year"] == "il-r1_2023"
    assert summary["events"][0]["callout"] == event["text"]
    assert summary["events"][0]["supporting_panel"] == "precipitation"
    assert summary["events"][0]["value"] == 30.0
    assert summary["events"][0]["units"] == "mm total across event days"


def test_spi_event_callout_uses_plain_language():
    events = dashboard.spi_events(
        pd.DataFrame(
            {
                "date": [pd.Timestamp("2023-06-30")],
                "spi_3": [-2.88],
                "precip_3month_mm": [130.6],
                "baseline_sample_n": [30],
                "zero_probability": [0.0],
            }
        ),
        {"dry_event_threshold": -1.0},
    )
    assert events[0]["text"] == "Three-month rain was unusually low in June"
    assert events[0]["value"] == -2.88


def test_panel_captions_use_plain_language_and_measured_values():
    dates = pd.date_range("2023-04-01", periods=2)
    aligned = pd.DataFrame(
        {
            "PRECTOTCORR": [1.0, 57.9],
            "T2M_MAX": [20.0, 36.3],
            "gdd_cumulative_c_day": [5.0, 1969.4],
        },
        index=dates,
    )
    observations = pd.DataFrame(
        {
            "date": pd.to_datetime(["2023-07-19", "2023-10-02"]),
            "ndvi_mean": [0.59, 0.15],
        }
    )
    spi = pd.DataFrame(
        {
            "date": [pd.Timestamp("2023-06-30")],
            "spi_3": [-2.88],
        }
    )
    captions = dashboard.build_panel_captions(aligned, observations, spi)
    assert captions["ndvi"] == (
        "Plant cover: 0.59 Jul 19 → 0.15 Oct 2"
    )
    assert captions["precipitation"] == (
        "3-month rain much lower than usual in Jun; "
        "daily peak: 57.9 mm on Apr 2"
    )
    assert captions["temperature"] == "Season high: 36.3°C on Apr 2"
    assert captions["gdd"] == "Warmth built up: 1,969 degree-days by Apr 2"


def test_capped_gdd_uses_base_floor_and_upper_cap():
    high = pd.Series([20.0, 40.0, 8.0])
    low = pd.Series([5.0, 15.0, 2.0])
    result = dashboard.compute_gdd(high, low, base_temp_c=10, max_temp_c=30)
    assert result.tolist() == [5.0, 12.5, 0.0]


def test_trapezoid_integral_excludes_large_gap_without_extrapolation():
    observations = pd.DataFrame(
        {
            "date": pd.to_datetime(["2023-04-01", "2023-04-11", "2023-06-10"]),
            "ndvi_mean": [0.2, 0.6, 0.9],
        }
    )
    totals, segments, gaps = dashboard.integrate_ndvi(observations, max_gap_days=45)
    assert totals.tolist() == [0.0, 4.0, 4.0]
    assert len(segments) == 1
    assert segments[0]["gap_days"] == 10
    assert gaps[0]["gap_days"] == 60


def test_cumulative_weather_stops_after_missing_value():
    values = pd.Series([1.0, 2.0, np.nan, 4.0])
    assert dashboard._complete_cumulative(values).tolist()[:2] == [1.0, 3.0]
    assert dashboard._complete_cumulative(values).iloc[2:].isna().all()


def test_events_respect_duration_and_ndvi_gap_thresholds():
    dates = pd.date_range("2023-04-01", periods=6)
    daily = pd.DataFrame(
        {
            "PRECTOTCORR": [0, 25, 30, 0, 0, 0],
            "T2M_MAX": [30, 32, 33, 31, 32, 34],
            "T2M": [20, 20, 14, 14, 14, 20],
        },
        index=dates,
    )
    observations = pd.DataFrame(
        {
            "date": pd.to_datetime(["2023-04-01", "2023-04-11", "2023-06-10"]),
            "ndvi_mean": [0.2, 0.5, 0.1],
        }
    )
    thresholds = {
        "heavy_rain_mm_day": 25,
        "hot_tmax_c": 32,
        "hot_min_consecutive_days": 2,
        "cool_t2m_c": 15,
        "cool_min_consecutive_days": 3,
        "ndvi_dip_delta": 0.15,
        "rapid_ndvi_rise_delta": 0.15,
        "rapid_ndvi_rise_min_rate_per_day": 0.01,
    }
    events = dashboard.detect_events(daily, observations, thresholds, 45)
    kinds = [event["kind"] for event in events]
    assert kinds.count("heavy_rain") == 1
    assert kinds.count("hot_spell") == 2
    assert kinds.count("cool_period") == 1
    # The 60-day observation interval is outside the event/integration window.
    assert kinds.count("ndvi_rapid_increase") == 1
    assert kinds.count("ndvi_dip") == 0
    assert all(event["text"] for event in events)
    assert all(not any(term in event["text"] for term in ("Tmax", "T2M", "NDVI")) for event in events)
    assert any("Daily highs reached" in event["text"] for event in events)
    assert any("Plant-cover reading rose" in event["text"] for event in events)
    assert any("Apr" in event["text"] for event in events)


def test_event_priority_prefers_larger_measured_events():
    severe_rain = {"kind": "heavy_rain", "total": 80.0, "peak": 50.0}
    light_rain = {"kind": "heavy_rain", "total": 25.0, "peak": 25.0}
    assert dashboard._event_priority(severe_rain) > dashboard._event_priority(light_rain)


def test_panel_callout_selection_represents_each_temperature_event_kind():
    events = [
        {"kind": "cool_period", "days": 5, "peak": 11.0},
        {"kind": "cool_period", "days": 3, "peak": 12.0},
        {"kind": "hot_spell", "days": 2, "peak": 35.0},
        {"kind": "hot_spell", "days": 2, "peak": 33.0},
    ]
    selected = dashboard._select_panel_callouts("temperature", events, limit=3)
    assert {event["kind"] for event in selected} == {"cool_period", "hot_spell"}
    assert next(event for event in selected if event["kind"] == "hot_spell")["peak"] == 35.0
    assert next(event for event in selected if event["kind"] == "cool_period")["days"] == 5


def test_aligned_axis_is_daily_and_ndvi_is_sparse():
    dates = pd.date_range("2023-04-01", "2023-04-04")
    weather = pd.DataFrame(
        {
            "PRECTOTCORR": [1.0, 2.0, 3.0, 4.0],
            "T2M": [15.0] * 4,
            "T2M_MAX": [20.0] * 4,
            "T2M_MIN": [10.0] * 4,
            "weather_record_present": [True] * 4,
        },
        index=dates,
    )
    observations = pd.DataFrame(
        {
            "date": pd.to_datetime(["2023-04-02", "2023-04-04"]),
            "ndvi_mean": [0.3, 0.5],
            "ndvi_valid_pixel_count": [10, 10],
            "ndvi_field_pixel_count": [12, 12],
            "ndvi_field_valid_fraction": [0.83, 0.83],
            "scene_cloud_cover_pct": [0.0, 0.0],
            "scl_cloud_shadow_pixel_count": [0, 0],
            "scene_id": ["a", "b"],
            "ndvi_path": ["a.tif", "b.tif"],
        }
    )
    aligned, _, _ = dashboard.align_daily(
        weather,
        observations,
        start=date(2023, 4, 1),
        end=date(2023, 4, 4),
        gdd_parameters={"base_temp_c": 10, "max_temp_c": 30},
        max_ndvi_gap_days=45,
    )
    assert len(aligned) == 4
    assert aligned.index.equals(dates)
    assert aligned["ndvi_mean"].notna().sum() == 2
    assert aligned.loc["2023-04-01", "ndvi_mean"] != aligned.loc["2023-04-01", "ndvi_mean"]
    assert aligned["precip_cumulative_mm"].tolist() == [1, 3, 6, 10]
    assert not aligned["weather_precip_missing"].any()


def test_missing_ranges_are_grouped_into_contiguous_periods():
    dates = pd.date_range("2023-04-01", periods=5)
    ranges = dashboard._contiguous_date_ranges(
        dates, pd.Series([False, True, True, False, True])
    )
    assert ranges == [(dates[1], dates[2]), (dates[4], dates[4])]


def test_weather_duplicate_dates_fail_instead_of_being_summed(tmp_path):
    weather_path = tmp_path / "weather.csv"
    pd.DataFrame(
        {
            "field_id": ["il-r1", "il-r1"],
            "lat": [40.0, 40.0],
            "lon": [-87.0, -87.0],
            "date": ["2023-04-01", "2023-04-01"],
            "PRECTOTCORR": [2.0, 3.0],
            "T2M": [15.0, 15.0],
            "T2M_MAX": [20.0, 20.0],
            "T2M_MIN": [10.0, 10.0],
        }
    ).to_csv(weather_path, index=False)
    try:
        dashboard._load_weather(
            weather_path,
            "il-r1",
            tmp_path / "unused-boundary.geojson",
            date(2023, 4, 1),
            date(2023, 4, 2),
        )
    except ValueError as exc:
        assert "duplicate dates" in str(exc)
    else:
        raise AssertionError("Duplicate daily precipitation must not be aggregated")


def test_dashboard_axes_share_identical_limits(tmp_path, monkeypatch):
    captured_figures = []
    monkeypatch.setattr(dashboard.plt, "close", captured_figures.append)
    dates = pd.date_range("2023-04-01", periods=4)
    weather = pd.DataFrame(
        {
            "PRECTOTCORR": [1.0, 2.0, np.nan, 4.0],
            "T2M": [15.0] * 4,
            "T2M_MAX": [20.0] * 4,
            "T2M_MIN": [10.0] * 4,
            "weather_record_present": [True] * 4,
        },
        index=dates,
    )
    observations = pd.DataFrame(
        {
            "date": pd.to_datetime(["2023-04-02", "2023-04-04"]),
            "ndvi_mean": [0.3, 0.5],
            "ndvi_valid_pixel_count": [10, 10],
            "ndvi_field_pixel_count": [12, 12],
            "ndvi_field_valid_fraction": [0.83, 0.83],
            "scene_cloud_cover_pct": [0.0, 0.0],
            "scl_cloud_shadow_pixel_count": [0, 0],
            "scene_id": ["a", "b"],
            "ndvi_path": ["a.tif", "b.tif"],
        }
    )
    aligned, segments, gaps = dashboard.align_daily(
        weather,
        observations,
        start=date(2023, 4, 1),
        end=date(2023, 4, 4),
        gdd_parameters={"base_temp_c": 10, "max_temp_c": 30},
        max_ndvi_gap_days=1,
    )
    assert aligned.loc[dates[2], "weather_precip_missing"]
    assert aligned.loc[dates[2]:, "precip_cumulative_mm"].isna().all()
    output = tmp_path / "dashboard.png"
    dashboard.render_dashboard(
        aligned,
        observations,
        segments,
        [],
        field_slug="il-r1",
        year=2023,
        crop={"name": "Corn", "code": 1},
        window_start=date(2023, 4, 1),
        window_end=date(2023, 4, 4),
        gdd_parameters={"base_temp_c": 10, "max_temp_c": 30},
        ndvi_max_gap_days=1,
        excluded_ndvi_gaps=gaps,
        event_thresholds={
            "heavy_rain_mm_day": 25,
            "hot_tmax_c": 32,
            "cool_t2m_c": 15,
        },
        max_callouts=3,
        spi_context=None,
        spi_config={"dry_event_threshold": -1},
        output_path=output,
    )
    assert output.is_file()
    assert len(captured_figures) == 1
    figure = captured_figures[0]
    x_limits = [axis.get_xlim() for axis in figure.axes]
    assert all(limits == x_limits[0] for limits in x_limits)
    positions = [axis.get_position().bounds for axis in figure.axes]
    assert all(
        np.allclose((position[0], position[2]), (positions[0][0], positions[0][2]))
        for position in positions
    )
    assert figure.axes[0].get_title(loc="right").startswith("Plant cover:")
    assert figure.axes[1].get_title(loc="right").startswith("Daily peak:")
    assert figure.axes[2].get_title(loc="right").startswith("Season high:")
    assert figure.axes[3].get_title(loc="right").startswith("Warmth built up:")
    assert any(
        patch.get_label() == "Plant-cover total not estimated across gaps >1 days"
        for patch in figure.axes[0].patches
    )
    assert any(
        patch.get_label() == "Missing daily precipitation; cumulative stops"
        for patch in figure.axes[1].patches
    )
    monkeypatch.undo()
    dashboard.plt.close(figure)
