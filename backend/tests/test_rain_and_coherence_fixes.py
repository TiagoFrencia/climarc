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
    generate_executive_summary,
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


def test_goes19_multiband_btd_cooling_and_approaching_storm():
    """
    Tests GOES-19 multi-band Split-Window BTD (13-15), 20-min cooling rate,
    and GLM storm cluster approaching vector calculation.
    """
    import io
    import numpy as np
    from PIL import Image
    import backend.app.services.hail_service as hs
    from backend.app.services.hail_service import scan_goes19_band13

    hs._SATELLITE_SCAN_CACHE.clear()
    px, py = 143, 63  # Rio Cuarto pixel on z=6 tile (20, 38)

    def _png_gray(arr):
        buf = io.BytesIO()
        Image.fromarray(arr.astype(np.uint8), mode="L").save(buf, format="PNG")
        return buf.getvalue()

    def _png_rgba(arr):
        buf = io.BytesIO()
        Image.fromarray(arr.astype(np.uint8), mode="RGBA").save(buf, format="PNG")
        return buf.getvalue()

    # Case A: Optically thick approaching convective storm with -12 C cooling in 20m
    b13_now = np.full((256, 256), 90, dtype=np.uint8)
    b13_prev = np.full((256, 256), 90, dtype=np.uint8)
    b15_now = np.full((256, 256), 90, dtype=np.uint8)
    b08_now = np.full((256, 256), 115, dtype=np.uint8)

    # Local anvil cooling from gray=145 (-37.7C) to gray=166 (-51.7C) => -14C cooling
    b13_prev[py - 4:py + 5, px - 4:px + 5] = 145
    b13_now[py - 4:py + 5, px - 4:px + 5] = 166
    b15_now[py - 4:py + 5, px - 4:px + 5] = 167  # BTD 13-15 = +0.7 C (thick!)
    b08_now[py - 4:py + 5, px - 4:px + 5] = 164  # BTD 08-13 = -1.3 C (deep moist)

    # GLM lightning moving closer from SW: (-20 px W, +20 px S) -> (-12 px W, +12 px S)
    glm_prev = np.zeros((256, 256, 4), dtype=np.uint8)
    glm_now = np.zeros((256, 256, 4), dtype=np.uint8)
    glm_prev[py + 18:py + 23, px - 22:px - 17, 3] = 200
    glm_now[py + 10:py + 15, px - 14:px - 9, 3] = 220

    class FakeResp:
        def __init__(self, status_code=200, content=b"", json_data=None):
            self.status_code = status_code
            self.content = content
            self._json = json_data

        def json(self):
            return self._json

    async def fake_get(url, **_kwargs):
        if "api/times?products=G19-ABI-FD-BAND13" in url:
            return FakeResp(json_data={"G19-ABI-FD-BAND13": ["20261130.070020", "20261130.071020", "20261130.072020"]})
        if "api/times?products=glmgroupdensity" in url:
            return FakeResp(json_data={"glmgroupdensity": ["20261130.070020", "20261130.071020", "20261130.072020"]})
        if "G19-ABI-FD-BAND13" in url and "072020" in url:
            return FakeResp(content=_png_gray(b13_now))
        if "G19-ABI-FD-BAND13" in url and "070020" in url:
            return FakeResp(content=_png_gray(b13_prev))
        if "G19-ABI-FD-BAND08" in url:
            return FakeResp(content=_png_gray(b08_now))
        if "G19-ABI-FD-BAND15" in url:
            return FakeResp(content=_png_gray(b15_now))
        if "glmgroupdensity" in url and "072020" in url:
            return FakeResp(content=_png_rgba(glm_now))
        if "glmgroupdensity" in url and "070020" in url:
            return FakeResp(content=_png_rgba(glm_prev))
        return FakeResp(status_code=404)

    class FakeClient:
        async def get(self, url, **kwargs):
            return await fake_get(url, **kwargs)

    res = asyncio.run(scan_goes19_band13(client=FakeClient()))
    assert res["available"] is True
    assert res["optically_thick_storm_cloud"] is True
    assert res["thin_cirrus_only"] is False
    assert res["rapid_convective_growth"] is True
    assert res["cooling_rate_20m_c"] <= -10.0
    assert res["approaching_storm_detected"] is True
    assert res["approaching_bearing_cardinal"] == "SO"
    assert 15 <= res["approaching_eta_min"] <= 60

    # Case B: Thin non-precipitating high cirrus (large positive BTD 13-15 >= +4.0 C, no GLM)
    hs._SATELLITE_SCAN_CACHE.clear()
    b13_cirrus = np.full((256, 256), 152, dtype=np.uint8)  # -42.4 C
    b15_cirrus = np.full((256, 256), 160, dtype=np.uint8)  # -47.7 C => BTD13-15 = +5.3 C
    b08_dry = np.full((256, 256), 115, dtype=np.uint8)     # -17.9 C
    glm_empty = np.zeros((256, 256, 4), dtype=np.uint8)

    class CirrusClient:
        async def get(self, url, **_kwargs):
            if "api/times?products=G19-ABI-FD-BAND13" in url:
                return FakeResp(json_data={"G19-ABI-FD-BAND13": ["20261130.072020"]})
            if "api/times?products=glmgroupdensity" in url:
                return FakeResp(json_data={"glmgroupdensity": ["20261130.072020"]})
            if "G19-ABI-FD-BAND13" in url:
                return FakeResp(content=_png_gray(b13_cirrus))
            if "G19-ABI-FD-BAND08" in url:
                return FakeResp(content=_png_gray(b08_dry))
            if "G19-ABI-FD-BAND15" in url:
                return FakeResp(content=_png_gray(b15_cirrus))
            if "glmgroupdensity" in url:
                return FakeResp(content=_png_rgba(glm_empty))
            return FakeResp(status_code=404)

    res_cirrus = asyncio.run(scan_goes19_band13(client=CirrusClient()))
    assert res_cirrus["thin_cirrus_only"] is True
    assert res_cirrus["btd_13_15_c"] >= 3.2


def test_upwind_rain_sentinel_and_minutely_15_nowcast():
    """
    Upwind rain at SAOR blowing NE (wdir=225) must alert Rio Cuarto,
    while downwind rain at SAOL blowing away must be ignored.
    15-min NWP spike and cirrus suppression must tune rain_nowcast accurately.
    """
    from backend.app.services.sentinel_service import detect_upwind_rain_signal

    # SAOR (SW of SAOC) reporting TSRA with SW wind blowing directly toward SAOC
    metar_upwind = {
        "SAOC": {"icao": "SAOC", "age_minutes": 15.0, "wx_codes": [], "raw_metar": "METAR SAOC 300700Z 02010KT CAVOK 22/17 Q1010"},
        "SAOR": {"icao": "SAOR", "age_minutes": 20.0, "wx_codes": ["TSRA"], "wind_direction_deg": 230.0, "wind_speed_kmh": 32.0, "raw_metar": "METAR SAOR 300700Z 23017KT 4000 TSRA 19/18 Q1012"},
    }
    sig = detect_upwind_rain_signal(metar_upwind)
    assert sig["detected"] is True
    assert sig["station_icao"] == "SAOR"
    assert sig["is_thunderstorm"] is True

    # SAOL (SE of SAOC) reporting RA with NW wind (315 deg) blowing AWAY from SAOC
    metar_away = {
        "SAOC": {"icao": "SAOC", "age_minutes": 15.0, "wx_codes": [], "raw_metar": "METAR SAOC 300700Z CAVOK"},
        "SAOL": {"icao": "SAOL", "age_minutes": 20.0, "wx_codes": ["RA"], "wind_direction_deg": 320.0, "wind_speed_kmh": 25.0, "raw_metar": "METAR SAOL 300700Z 32014KT RA 18/17 Q1011"},
    }
    assert detect_upwind_rain_signal(metar_away)["detected"] is False

    now_utc = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    ts0 = now_utc.strftime("%Y-%m-%dT%H:00:00Z")
    ts_m15_30 = (now_utc + timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ")

    om_hourly = [{
        "timestamp_utc": ts0,
        "models": {
            "ecmwf_ifs025": {"temperature_c": 22.0, "relative_humidity_pct": 85.0, "precip_mm": 0.0, "precip_prob_pct": 20.0, "weather_code": 2, "wind_speed_kmh": 15.0},
            "icon_seamless": {"temperature_c": 22.0, "relative_humidity_pct": 85.0, "precip_mm": 0.0, "precip_prob_pct": 20.0, "weather_code": 2, "wind_speed_kmh": 15.0},
            "gfs_seamless": {"temperature_c": 22.0, "relative_humidity_pct": 85.0, "precip_mm": 0.0, "precip_prob_pct": 20.0, "weather_code": 2, "wind_speed_kmh": 15.0},
        },
        "cloud_cover_low_pct": 60.0,
        "cloud_cover_mid_pct": 70.0,
        "cloud_cover_high_pct": 80.0,
    }]
    om_m15 = [
        {"timestamp_utc": ts0, "precip_mm": 0.0, "max_precip_mm": 0.0, "weather_code": 2},
        {"timestamp_utc": ts_m15_30, "precip_mm": 0.8, "max_precip_mm": 1.2, "weather_code": 80},
    ]

    ens_app = generate_ensemble_forecast(
        city_key="rio_cuarto",
        open_meteo_data={"hourly": om_hourly, "minutely_15": om_m15, "daily": []},
        wrf_data={"wrf_available": False, "cities": {}},
        metar_data={"icao": "SAOC", "age_minutes": 420.0, "temp_c": 21.0, "dewp_c": 19.0, "sky_condition": "overcast", "wx_codes": [], "raw_metar": "METAR SAOC"},
        reference_time=now_utc,
        enable_ml=False,
        satellite_scan={"available": True, "approaching_storm_detected": True, "approaching_distance_km": 28.0, "approaching_eta_min": 25, "approaching_bearing_cardinal": "SO", "glm_lightning_nearby": True},
        upwind_rain_sentinel=sig,
    )
    rn = ens_app["current"]["rain_nowcast"]
    assert rn["status"] == "inminente"
    assert rn["eta_minutes"] == 25
    assert ens_app["hourly"][0]["precip_prob_pct"] >= 75.0
    assert ens_app["hourly"][0]["precip_mm"] >= 0.8
    assert ens_app["current"]["weather_code"] == 95
    exec_sum = generate_executive_summary(ens_app["current"], ens_app["hourly"], ens_app["daily"])
    assert "25 min" in exec_sum

    # Dry surface + thin cirrus suppression must cap prob <= 20%
    om_cirrus = [{
        "timestamp_utc": ts0,
        "models": {
            "ecmwf_ifs025": {"temperature_c": 26.0, "relative_humidity_pct": 35.0, "precip_mm": 0.1, "precip_prob_pct": 45.0, "weather_code": 61, "wind_speed_kmh": 12.0},
            "icon_seamless": {"temperature_c": 26.0, "relative_humidity_pct": 35.0, "precip_mm": 0.1, "precip_prob_pct": 45.0, "weather_code": 61, "wind_speed_kmh": 12.0},
            "gfs_seamless": {"temperature_c": 26.0, "relative_humidity_pct": 35.0, "precip_mm": 0.1, "precip_prob_pct": 45.0, "weather_code": 61, "wind_speed_kmh": 12.0},
        },
        "cloud_cover_low_pct": 5.0,
        "cloud_cover_mid_pct": 10.0,
        "cloud_cover_high_pct": 95.0,
    }]
    ens_cirrus = generate_ensemble_forecast(
        city_key="rio_cuarto",
        open_meteo_data={"hourly": om_cirrus, "minutely_15": [], "daily": []},
        wrf_data={"wrf_available": False, "cities": {}},
        metar_data={"icao": "SAOC", "age_minutes": 180.0, "wx_codes": [], "raw_metar": ""},
        reference_time=now_utc,
        enable_ml=False,
        satellite_scan={"available": True, "thin_cirrus_only": True, "btd_13_15_c": 4.8},
    )
    assert ens_cirrus["current"]["rain_nowcast"]["cirrus_filtered"] is True
    assert ens_cirrus["hourly"][0]["precip_prob_pct"] <= 20.0
    assert ens_cirrus["current"]["weather_code"] <= 3


def test_fresh_clear_metar_does_not_mask_imminent_storm_or_hail():
    """
    Coherence guard: even if METAR reports CAVOK ('clear') within 60 min, an imminent
    approaching storm (< 35 min) or imminent hail alert in /api/weather must NOT render
    'Despejado' / 'Noche despejada' alongside a storm/hail banner.
    """
    now_utc = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    ts0 = now_utc.strftime("%Y-%m-%dT%H:00:00Z")

    om_hourly = [{
        "timestamp_utc": ts0,
        "models": {
            "ecmwf_ifs025": {"temperature_c": 22.0, "relative_humidity_pct": 67.0, "precip_mm": 0.0, "precip_prob_pct": 10.0, "weather_code": 0, "wind_speed_kmh": 18.0},
            "icon_seamless": {"temperature_c": 22.0, "relative_humidity_pct": 67.0, "precip_mm": 0.0, "precip_prob_pct": 10.0, "weather_code": 0, "wind_speed_kmh": 18.0},
            "gfs_seamless": {"temperature_c": 22.0, "relative_humidity_pct": 67.0, "precip_mm": 0.0, "precip_prob_pct": 10.0, "weather_code": 0, "wind_speed_kmh": 18.0},
        },
    }]
    fresh_clear_metar = {
        "icao": "SAOC",
        "age_minutes": 25.0,
        "temp_c": 22.0,
        "dewp_c": 16.0,
        "sky_condition": "clear",
        "wx_codes": [],
        "raw_metar": "METAR SAOC 300700Z 34010KT CAVOK 22/16 Q1011",
    }
    sat_imminent = {
        "available": True,
        "approaching_storm_detected": True,
        "approaching_distance_km": 18.0,
        "approaching_eta_min": 20,
        "approaching_bearing_cardinal": "SO",
        "glm_lightning_nearby": True,
        "optically_thick_storm_cloud": True,
    }
    ens = generate_ensemble_forecast(
        city_key="rio_cuarto",
        open_meteo_data={"hourly": om_hourly, "minutely_15": [], "daily": []},
        wrf_data={"wrf_available": False, "cities": {}},
        metar_data=fresh_clear_metar,
        reference_time=now_utc,
        enable_ml=False,
        satellite_scan=sat_imminent,
    )
    assert ens["current"]["weather_code"] >= 80
    assert ens["current"]["rain_nowcast"]["status"] == "inminente"

    # Also test main.py /api/weather coherence guard when imminent_hail_alert=True
    from fastapi.testclient import TestClient
    import backend.app.main as main_mod
    from backend.app.main import app

    client = TestClient(app)
    with (
        patch.object(main_mod, "get_cached_payload", return_value=None),
        patch.object(main_mod, "set_cached_payload", return_value=None),
        patch.object(main_mod, "fetch_metar_observations", new=AsyncMock(return_value={"SAOC": fresh_clear_metar})),
        patch.object(main_mod, "fetch_open_meteo_forecast", new=AsyncMock(return_value={"hourly": om_hourly, "minutely_15": [], "daily": []})),
        patch.object(main_mod, "read_wrf_forecast", new=AsyncMock(return_value={"wrf_available": False, "cities": {}})),
        patch.object(main_mod, "fetch_smn_alerts", new=AsyncMock(return_value={"alerts": []})),
        patch.object(main_mod, "evaluate_hail_risk", new=AsyncMock(return_value={
            "level": "extremo",
            "probability_pct": 65,
            "score": 65,
            "imminent_hail_alert": True,
            "peak_window_local": "Próximos 15 - 60 min",
            "stage2_details": {"available": True, "center_brightness_temp_c": -60.0},
        })),
    ):
        resp = client.get("/api/weather?city=rio_cuarto")
        assert resp.status_code == 200
        payload = resp.json()
        assert payload["current"]["weather_code"] >= 95
        assert payload["hourly"][0]["weather_code"] >= 95
