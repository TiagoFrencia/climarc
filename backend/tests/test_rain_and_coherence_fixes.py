import asyncio
from datetime import datetime, timezone, timedelta
from unittest.mock import patch, AsyncMock

from backend.app.database import (
    init_db,
    save_forecast_snapshots,
    save_metar_record,
    get_model_accuracy_leaderboard,
    get_db_session,
)
from backend.app.services.metar_service import extract_wx_codes
from backend.app.services.ensemble_engine import (
    generate_ensemble_forecast,
    parse_metar_phenomenon,
    summarize_overnight_window,
)
from backend.app.services.local_alerts_detector import detect_local_alerts, slice_upcoming_hours
from backend.app.services.sentinel_service import detect_approaching_front
from backend.app.services.hail_service import _latlon_to_tile_pixel_z6, evaluate_hail_risk
from backend.app.services.telegram_bot_handler import build_ahora_response, build_noche_response
from backend.app.services.alerts_service import evaluate_alert_conditions, generate_daily_briefing_html


def test_metar_recent_weather_excluded():
    """RE TSRA / RETSRA / RMK groups must never be treated as active precipitation or storms."""
    raw_saor = "METAR SAOR 300600Z 27007KT 9999 FEW035 FEW050CB OVC200 20/18 Q1015 RE TSRA"
    assert extract_wx_codes(raw_saor, wx_string="TSRA") == []

    w_code, _, is_precip = parse_metar_phenomenon({"raw_metar": raw_saor, "wx_string": "TSRA", "wx_codes": ["TSRA"]})
    assert w_code is None
    assert is_precip is False

    # Sentinel front detector must not trigger on RE +TSRA
    front = detect_approaching_front({
        "SAOC": {"icao": "SAOC", "temp_c": 22.0, "wind_speed_kmh": 10.0, "wx_codes": [], "raw_metar": "METAR SAOC 300600Z CAVOK"},
        "SAOR": {"icao": "SAOR", "temp_c": 20.0, "wind_speed_kmh": 13.0, "wind_direction_deg": 270.0, "wx_codes": extract_wx_codes(raw_saor), "raw_metar": raw_saor},
    })
    assert front["detected"] is False


def test_weather_code_zero_not_falsy_and_rain_coherence():
    """ECMWF weather_code=0 must not fall through to ICON=80, and dry/rainy steps must remain coherent."""
    ref = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
    om = {
        "hourly": [
            {
                # Step 0: ECMWF says 0 (clear), ICON says 80 (showers, 0.5mm), GFS says 1 (0mm, 81% prob)
                "timestamp_utc": "2026-12-01T10:00:00Z",
                "models": {
                    "ecmwf_ifs025": {"temperature_c": 20.0, "precip_mm": 0.0, "precip_prob_pct": 10.0, "weather_code": 0, "wind_speed_kmh": 10.0, "cape_jkg": 100.0},
                    "icon_seamless": {"temperature_c": 20.0, "precip_mm": 0.0, "precip_prob_pct": 5.0, "weather_code": 80, "wind_speed_kmh": 10.0, "cape_jkg": 100.0},
                    "gfs_seamless": {"temperature_c": 20.0, "precip_mm": 0.0, "precip_prob_pct": 81.0, "weather_code": 1, "wind_speed_kmh": 10.0, "cape_jkg": 100.0},
                },
            },
            {
                # Step 1: Genuine ensemble rain (1.6 mm), even if ECMWF said wc=1, must promote to rain code
                "timestamp_utc": "2026-12-01T11:00:00Z",
                "models": {
                    "ecmwf_ifs025": {"temperature_c": 19.0, "precip_mm": 1.0, "precip_prob_pct": 70.0, "weather_code": 1, "wind_speed_kmh": 15.0, "cape_jkg": 200.0},
                    "icon_seamless": {"temperature_c": 19.0, "precip_mm": 3.0, "precip_prob_pct": 85.0, "weather_code": 63, "wind_speed_kmh": 15.0, "cape_jkg": 200.0},
                    "gfs_seamless": {"temperature_c": 19.0, "precip_mm": 1.5, "precip_prob_pct": 75.0, "weather_code": 61, "wind_speed_kmh": 15.0, "cape_jkg": 200.0},
                },
            },
        ],
        "daily": [],
    }
    res = generate_ensemble_forecast(
        city_key="rio_cuarto",
        open_meteo_data=om,
        wrf_data={"wrf_available": False, "cities": {}},
        metar_data=None,
        reference_time=ref,
        enable_ml=False,
    )

    h0, h1 = res["hourly"][0], res["hourly"][1]
    assert h0["precip_mm"] == 0.0
    assert h0["precip_prob_pct"] <= 25.0
    assert h0["weather_code"] == 0  # Must preserve ECMWF 0, not ICON 80

    assert h1["precip_mm"] >= 1.5
    assert h1["weather_code"] >= 51  # Promoted from dry 1 to rain code


def test_daily_local_timezone_and_past_today_max():
    """Daily[0] must preserve today's daytime high even when queried at night, and aggregate in UTC-3."""
    # Reference time is 2026-11-30 23:00Z (20:00 local in Córdoba)
    ref = datetime(2026, 11, 30, 23, 0, tzinfo=timezone.utc)
    hourly = []
    # Build 48h starting 2026-11-30T00:00Z
    base = datetime(2026, 11, 30, 0, 0, tzinfo=timezone.utc)
    for i in range(48):
        dt = base + timedelta(hours=i)
        # Afternoon peak of 31.0 C at 18:00Z (15:00 local on Nov 30)
        temp = 31.0 if dt.strftime("%Y-%m-%dT%H") == "2026-11-30T18" else 18.0
        # Late evening rain of 4.0 mm at 01:00Z Dec 1 (= 22:00 local Nov 30!)
        rain = 4.0 if dt.strftime("%Y-%m-%dT%H") == "2026-12-01T01" else 0.0
        hourly.append({
            "timestamp_utc": dt.strftime("%Y-%m-%dT%H:00:00Z"),
            "models": {
                "ecmwf_ifs025": {"temperature_c": temp, "precip_mm": rain, "precip_prob_pct": 80.0 if rain else 0.0, "weather_code": 63 if rain else 1, "wind_speed_kmh": 12.0},
                "icon_seamless": {"temperature_c": temp, "precip_mm": rain, "precip_prob_pct": 80.0 if rain else 0.0, "weather_code": 63 if rain else 1, "wind_speed_kmh": 12.0},
                "gfs_seamless": {"temperature_c": temp, "precip_mm": rain, "precip_prob_pct": 80.0 if rain else 0.0, "weather_code": 63 if rain else 1, "wind_speed_kmh": 12.0},
            },
        })
    daily = [
        {"date": "2026-11-30", "models": {"ecmwf_ifs025": {}, "icon_seamless": {}, "gfs_seamless": {}}},
        {"date": "2026-12-01", "models": {"ecmwf_ifs025": {}, "icon_seamless": {}, "gfs_seamless": {}}},
    ]

    res = generate_ensemble_forecast(
        city_key="rio_cuarto",
        open_meteo_data={"hourly": hourly, "daily": daily},
        wrf_data={"wrf_available": False, "cities": {}},
        metar_data=None,
        reference_time=ref,
        enable_ml=False,
    )

    d0 = res["daily"][0]
    d1 = res["daily"][1]
    assert d0["temperature_max_c"] == 31.0  # Earlier afternoon peak preserved
    assert d0["precipitation_sum_mm"] == 4.0  # 22:00 local rain attributed to Nov 30, not Dec 1
    assert d1["precipitation_sum_mm"] == 0.0


def test_snapshot_no_metar_leakage(tmp_path):
    """ensemble_ml snapshot at step 0 must record ML forecast before METAR nowcast blending."""
    db_path = str(tmp_path / "leak.db")
    init_db(custom_path=db_path)
    ref = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
    om = {
        "hourly": [{
            "timestamp_utc": "2026-11-30T12:00:00Z",
            "models": {
                "ecmwf_ifs025": {"temperature_c": 20.0, "precip_mm": 0.0, "wind_speed_kmh": 10.0},
                "icon_seamless": {"temperature_c": 20.0, "precip_mm": 0.0, "wind_speed_kmh": 10.0},
                "gfs_seamless": {"temperature_c": 20.0, "precip_mm": 0.0, "wind_speed_kmh": 10.0},
            },
        }],
        "daily": [],
    }
    metar = {
        "icao": "SAOC",
        "age_minutes": 10.0,
        "temp_c": 30.0,  # 10 C hotter than NWP!
        "wind_speed_kmh": 10.0,
        "humidity_pct": 50.0,
        "qnh_hpa": 1012.0,
        "raw_metar": "METAR SAOC 301200Z 18005KT CAVOK 30/15 Q1012",
    }
    res = generate_ensemble_forecast(
        city_key="rio_cuarto",
        open_meteo_data=om,
        wrf_data={"wrf_available": False, "cities": {}},
        metar_data=metar,
        reference_time=ref,
        enable_ml=False,
        custom_db_path=db_path,
    )
    # UI current gets 70% METAR blend (27.0 C)
    assert res["current"]["temperature_c"] == 27.0
    with get_db_session(custom_path=db_path) as session:
        row = session.execute(
            "SELECT predicted_temp_c FROM forecast_snapshots WHERE model_source = 'ensemble_ml'"
        ).fetchone()
        # Stored snapshot must be 20.0 C (pre-nowcast), NOT 27.0 C
        assert row["predicted_temp_c"] == 20.0


def test_alerts_slice_upcoming_hours_ignores_past():
    """Alerts must ignore storms/gusts from earlier hours in the day and evaluate upcoming hours."""
    now_utc = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    past_3h = (now_utc - timedelta(hours=3)).strftime("%Y-%m-%dT%H:00:00Z")
    future_1h = (now_utc + timedelta(hours=1)).strftime("%Y-%m-%dT%H:00:00Z")

    om_hourly = [
        {"timestamp_utc": past_3h, "models": {"ecmwf_ifs025": {"wind_gust_kmh": 95.0, "precip_mm": 20.0, "precip_prob_pct": 95.0}}},
        {"timestamp_utc": future_1h, "models": {"ecmwf_ifs025": {"wind_gust_kmh": 15.0, "precip_mm": 0.0, "precip_prob_pct": 5.0}}},
    ]
    alerts_local = detect_local_alerts("rio_cuarto", open_meteo_hourly=om_hourly)
    assert alerts_local == []

    alerts_srv = evaluate_alert_conditions("rio_cuarto", open_meteo_hourly=om_hourly)
    assert alerts_srv == []

    # Stale METAR (>60 min) must not fire active storm alert
    stale_metar = {"icao": "SAOC", "age_minutes": 180.0, "raw_metar": "METAR SAOC 300000Z +TSRA", "wx_codes": ["+TSRA"]}
    assert detect_local_alerts("rio_cuarto", metar_data=stale_metar) == []


def test_overnight_summary_and_telegram_canonical_keys():
    """Canonical temperature_c / apparent_temperature_c keys must be read (no 15.0 C fallback)."""
    eval_items = [
        {
            "models": {
                "ecmwf_ifs025": {"temperature_c": 22.0, "apparent_temperature_c": 23.0, "precip_mm": 0.0, "precip_prob_pct": 10.0, "wind_gust_kmh": 18.0},
                "icon_seamless": {"temperature_c": 21.0, "apparent_temperature_c": 21.5, "precip_mm": 0.0, "precip_prob_pct": 5.0, "wind_gust_kmh": 20.0},
                "gfs_seamless": {"temperature_c": 23.0, "apparent_temperature_c": 23.5, "precip_mm": 0.0, "precip_prob_pct": 10.0, "wind_gust_kmh": 15.0},
            }
        }
    ]
    stats = summarize_overnight_window(eval_items)
    assert stats["min_temp_c"] == 22.0
    assert stats["min_apparent_c"] == 22.7

    async def _run():
        mock_metar = {
            "SAOC": {
                "icao": "SAOC",
                "temp_c": 24.0,
                "wind_speed_kmh": 18.0,
                "wind_direction_deg": 180.0,
                "qnh_hpa": 1012.0,
                "sky_condition": "clear",
                "wx_codes": [],
                "raw_metar": "METAR SAOC 301500Z 18010KT CAVOK 24/12 Q1012",
            }
        }
        with patch("backend.app.services.telegram_bot_handler.fetch_metar_observations", new=AsyncMock(return_value=mock_metar)):
            ahora_html = await build_ahora_response()
            assert "Sur" in ahora_html
            assert "CAVOK" in ahora_html

        fake_om = {"hourly": [{"timestamp_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:00:00Z"), **eval_items[0]}]}
        with patch("backend.app.services.telegram_bot_handler.fetch_open_meteo_forecast", new=AsyncMock(return_value=fake_om)):
            noche_html = await build_noche_response()
            assert "22.0 °C" in noche_html
            assert "15.0 °C" not in noche_html

    asyncio.run(_run())


def test_db_rain_audit_and_goes19_coords(tmp_path):
    """DB leaderboard must compute rain_accuracy_pct & rain_csi_pct, and tile coords must map RC/CBA."""
    db_path = str(tmp_path / "rain_audit.db")
    init_db(custom_path=db_path)

    now_utc = datetime.now(timezone.utc)
    t1 = (now_utc - timedelta(hours=2)).strftime("%Y-%m-%dT%H:00:00Z")
    t2 = (now_utc - timedelta(hours=1)).strftime("%Y-%m-%dT%H:00:00Z")

    save_metar_record("SAOC", t1, 18.0, 20.0, 1010.0, "METAR SAOC 300100Z 18010KT 4000 RA OVC020 18/17 Q1010", custom_path=db_path)
    save_metar_record("SAOC", t2, 20.0, 12.0, 1012.0, "METAR SAOC 300200Z 18006KT CAVOK 20/14 Q1012 RE TSRA", custom_path=db_path)

    save_forecast_snapshots("rio_cuarto", [
        {"target_time_utc": t1, "predicted_temp_c": 18.5, "predicted_wind_kmh": 18.0, "predicted_precip_mm": 1.2, "model_source": "ecmwf_ifs025"},
        {"target_time_utc": t2, "predicted_temp_c": 20.0, "predicted_wind_kmh": 12.0, "predicted_precip_mm": 0.0, "model_source": "ecmwf_ifs025"},
    ], custom_path=db_path)

    lb = get_model_accuracy_leaderboard(city="rio_cuarto", icao="SAOC", days=7, custom_path=db_path)
    ec = next(x for x in lb if x["model_source"] == "ecmwf_ifs025")
    assert ec["rain_samples_count"] == 2
    assert ec["rain_accuracy_pct"] == 100.0
    assert ec["rain_csi_pct"] == 100.0

    # Tile verification for Río Cuarto and Córdoba
    rc_tx, rc_ty, rc_px, rc_py = _latlon_to_tile_pixel_z6(-33.1232, -64.3493)
    assert (rc_tx, rc_ty, rc_px, rc_py) == (20, 38, 143, 63)
    cba_tx, cba_ty, _, _ = _latlon_to_tile_pixel_z6(-31.4201, -64.1888)
    assert (cba_tx, cba_ty) == (20, 37)


def test_nighttime_stale_metar_goes_glm_storm_and_hail_immediate_filter():
    """
    When SAOC is closed overnight (>60 min) and NWP models say clear/0mm,
    live GOES-19 (-56 C) + GLM lightning must override clear sky to active storm (wc=95),
    while Stage 2 hail must NOT trigger 65% imminent hail if 0-3h convective hail potential is 0%.
    """
    now_utc = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    om_hourly = []
    for h in range(18):
        ts = (now_utc + timedelta(hours=h)).strftime("%Y-%m-%dT%H:00:00Z")
        # Immediate 0-3h: calm/dry in NWP. 12-15h later: mild 12% afternoon instability.
        is_afternoon = (12 <= h <= 15)
        om_hourly.append({
            "timestamp_utc": ts,
            "models": {
                "ecmwf_ifs025": {"temperature_c": 22.0, "precip_mm": 0.5 if is_afternoon else 0.0, "precip_prob_pct": 50.0 if is_afternoon else 5.0, "weather_code": 0, "wind_speed_kmh": 15.0, "cape_jkg": 1000.0 if is_afternoon else 80.0},
                "icon_seamless": {"temperature_c": 22.0, "precip_mm": 0.5 if is_afternoon else 0.0, "precip_prob_pct": 50.0 if is_afternoon else 5.0, "weather_code": 0, "wind_speed_kmh": 15.0, "cape_jkg": 1000.0 if is_afternoon else 80.0},
                "gfs_seamless": {"temperature_c": 22.0, "precip_mm": 0.5 if is_afternoon else 0.0, "precip_prob_pct": 50.0 if is_afternoon else 5.0, "weather_code": 0, "wind_speed_kmh": 15.0, "cape_jkg": 1000.0 if is_afternoon else 80.0},
            },
            "wind_speed_500hPa_kmh": 55.0 if is_afternoon else 25.0,
            "wind_direction_500hPa_deg": 270.0,
            "freezing_level_height_m": 3600.0,
        })

    stale_saoc = {
        "icao": "SAOC",
        "age_minutes": 420.0,
        "temp_c": 27.0,
        "wind_speed_kmh": 24.0,
        "sky_condition": "broken",
        "wx_codes": [],
        "raw_metar": "METAR SAOC 300000Z 02013KT 9999 FEW040 BKN100 27/15 Q1011",
    }
    sat_scan = {
        "available": True,
        "severe_core_detected": True,
        "extreme_core_detected": False,
        "min_brightness_temp_c": -62.9,
        "center_brightness_temp_c": -56.4,
        "local_min_brightness_temp_c": -60.3,
        "local_cold_coverage_pct": 100.0,
        "glm_local_pixels": 28,
        "glm_sector_pixels": 294,
        "glm_lightning_overhead": True,
        "glm_lightning_nearby": True,
    }

    ens = generate_ensemble_forecast(
        city_key="rio_cuarto",
        open_meteo_data={"hourly": om_hourly, "daily": []},
        wrf_data={"wrf_available": False, "cities": {}},
        metar_data=stale_saoc,
        reference_time=now_utc,
        enable_ml=False,
        center_brightness_temp_c=-56.4,
        satellite_scan=sat_scan,
    )
    assert ens["current"]["weather_code"] == 95
    assert ens["current"]["is_precipitating_now"] is True
    assert ens["hourly"][0]["precip_prob_pct"] >= 85.0

    # Cloud-only (-25 C, no lightning) must switch clear 0 -> overcast 3
    ens_cloudy = generate_ensemble_forecast(
        city_key="rio_cuarto",
        open_meteo_data={"hourly": om_hourly, "daily": []},
        wrf_data={"wrf_available": False, "cities": {}},
        metar_data=stale_saoc,
        reference_time=now_utc,
        enable_ml=False,
        center_brightness_temp_c=-25.0,
        satellite_scan={"center_brightness_temp_c": -25.0, "local_min_brightness_temp_c": -25.0, "glm_lightning_overhead": False, "glm_lightning_nearby": False},
    )
    assert ens_cloudy["current"]["weather_code"] == 3

    # Stage 2 hail must NOT fire 65% imminent alert when immediate 0-3h hail risk is 0%
    async def _run_hail():
        import backend.app.services.hail_service as hs
        with patch.object(hs, "scan_goes19_band13", new=AsyncMock(return_value=sat_scan)):
            res_hail = await evaluate_hail_risk(
                {"hourly": om_hourly},
                {"cities": {"rio_cuarto": {"hourly": []}}},
                {"SAOC": stale_saoc},
                city_key="rio_cuarto",
            )
            assert res_hail["imminent_hail_alert"] is False
            assert res_hail["probability_pct"] < 65

    asyncio.run(_run_hail())
