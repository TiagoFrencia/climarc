"""
ClimaRC v2.1 - Two-Stage Calibrated Hail Probability Engine (Módulo Antigranizo)
Stage 1: Conditional Atmospheric Hail Probability (1 to 18 hours)
  P(Hail) = P(Convective Storm Initiation) * P(Hail Growth & Survival | Storm)
  - Ensemble CAPE consensus (median/mean blend across ECMWF IFS, ICON, GFS) + Lifted Index
  - Convective Inhibition (CIN) cap suppression & dry/no-trigger gates
  - 0-6 km Deep-Layer Vertical Wind Shear (vectorial difference between 10m and 500 hPa winds)
  - Freezing Level Height (0°C isotherm melting/survival curve for Córdoba)
  - Mid-level 700-500 hPa Lapse Rate (when available from NWP)
  - Convective Trigger (precipitation probability, convective showers, WMO 95/96/99, WRF 3x3 core)
  - Produces calibrated probability (0-99%), level (sin_riesgo, moderado, alto, extremo), and peak window.

Stage 2: Live GOES-19 Band 13 Satellite Scanner (15 to 60 minutes)
  - Downloads lightweight calibrated grayscale tile (z=6, x=20, y=38) from SSEC RealEarth (~25-35 KB)
  - Scans ~60 km sector to the West, Southwest, South, and over Río Cuarto
  - Calibrated brightness thresholds derived directly from RealEarth legend:
      * Pixel >= 179: Cloud-top temperature < -60 °C (severe convective storm top)
      * Pixel >= 195: Cloud-top temperature < -70 °C (extreme overshooting convective top)
  - Anti-false-positive filter (MANDATORY):
      * Only triggers imminent hail alert and Stage 2 probability boost if:
        (a) Surface sentinel station reports literal GR/GS, OR
        (b) Stage 2 detects severe cold cores AND Stage 1 potential is >= moderado (rejects harmless cirrus).
"""

import io
import math
import time
import logging
from statistics import median
from datetime import datetime, timezone, timedelta
from typing import Dict, Any, List, Optional, Tuple

import httpx
import numpy as np
from PIL import Image

from ..config import settings

logger = logging.getLogger(__name__)

CORDOBA_TZ = timezone(timedelta(hours=-3))

# RealEarth Endpoints
REALEARTH_TIMES_URL = "https://realearth.ssec.wisc.edu/api/times?products=G19-ABI-FD-BAND13"
REALEARTH_TILE_TEMPLATE = "https://realearth.ssec.wisc.edu/tiles/G19-ABI-FD-BAND13/6/{tx}/{ty}.png?time={time}"
REALEARTH_BAND08_TILE_TEMPLATE = "https://realearth.ssec.wisc.edu/tiles/G19-ABI-FD-BAND08/6/{tx}/{ty}.png?time={time}"
REALEARTH_BAND15_TILE_TEMPLATE = "https://realearth.ssec.wisc.edu/tiles/G19-ABI-FD-BAND15/6/{tx}/{ty}.png?time={time}"
REALEARTH_GLM_TIMES_URL = "https://realearth.ssec.wisc.edu/api/times?products=glmgroupdensity"
REALEARTH_GLM_TILE_TEMPLATE = "https://realearth.ssec.wisc.edu/tiles/glmgroupdensity/6/{tx}/{ty}.png?time={time}"

# Calibrated Thresholds from RealEarth Legend (Gray = 88 - 1.51 * T_c)
PIXEL_THRESHOLD_COLD_CLOUD = 149  # -40 °C
PIXEL_THRESHOLD_SEVERE = 179      # -60 °C
PIXEL_THRESHOLD_EXTREME = 195     # -70 °C

_CARDINALS_8 = ["N", "NE", "E", "SE", "S", "SO", "O", "NO"]


def _parse_realearth_time(time_str: str) -> Optional[datetime]:
    """Parses RealEarth timestamp string (e.g. '20261130.072021') to UTC datetime."""
    try:
        return datetime.strptime(time_str.strip(), "%Y%m%d.%H%M%S").replace(tzinfo=timezone.utc)
    except Exception:
        return None


def _bearing_cardinal_from_delta(dx_east_px: float, dy_south_px: float) -> str:
    """Converts tile pixel delta (+x East, +y South) from city to storm into 8-point cardinal bearing."""
    dy_north = -dy_south_px
    deg = (math.degrees(math.atan2(dx_east_px, dy_north)) + 360.0) % 360.0
    return _CARDINALS_8[int((deg + 22.5) // 45.0) % 8]


def _extract_weighted_centroid(
    mask_weights: np.ndarray,
    px: int,
    py: int,
    radius_px: int = 44,
    min_pixels: int = 4,
) -> Optional[Tuple[float, float, float]]:
    """
    Computes weighted centroid (cx, cy, dist_px) of active pixels within radius_px around (px, py).
    Returns None if fewer than min_pixels match.
    """
    h, w = mask_weights.shape[:2]
    x0, x1 = max(0, px - radius_px), min(w, px + radius_px + 1)
    y0, y1 = max(0, py - radius_px), min(h, py + radius_px + 1)
    sub = mask_weights[y0:y1, x0:x1]
    if sub.size == 0:
        return None
    ys, xs = np.nonzero(sub > 0)
    if len(xs) < min_pixels:
        return None
    abs_xs = xs.astype(np.float64) + x0
    abs_ys = ys.astype(np.float64) + y0
    dists = np.sqrt((abs_xs - px) ** 2 + (abs_ys - py) ** 2)
    in_circle = dists <= float(radius_px)
    if int(np.sum(in_circle)) < min_pixels:
        return None
    abs_xs = abs_xs[in_circle]
    abs_ys = abs_ys[in_circle]
    weights = sub[ys[in_circle], xs[in_circle]].astype(np.float64)
    w_sum = float(np.sum(weights))
    if w_sum <= 0:
        return None
    cx = float(np.sum(abs_xs * weights) / w_sum)
    cy = float(np.sum(abs_ys * weights) / w_sum)
    dist_px = math.sqrt((cx - px) ** 2 + (cy - py) ** 2)
    return cx, cy, dist_px

# In-memory cache for satellite scan keyed by tile/pixel sector
_SATELLITE_SCAN_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_SATELLITE_SCAN_TTL: float = 600.0  # 10 minutes cache


def _latlon_to_tile_pixel_z6(lat: float, lon: float) -> Tuple[int, int, int, int]:
    """Converts (lat, lon) to Web Mercator z=6 tile (tx, ty) and pixel (px, py) within 256x256 tile."""
    n = 64.0  # 2^6
    x_frac = ((lon + 180.0) / 360.0) * n
    lat_rad = math.radians(max(-85.0, min(85.0, lat)))
    y_frac = (1.0 - math.asinh(math.tan(lat_rad)) / math.pi) / 2.0 * n
    tx = int(math.floor(x_frac))
    ty = int(math.floor(y_frac))
    px = max(0, min(255, int((x_frac - tx) * 256.0)))
    py = max(0, min(255, int((y_frac - ty) * 256.0)))
    return tx, ty, px, py


def calculate_wind_shear_0_6km(
    wspd_10m_kmh: Optional[float],
    wdir_10m_deg: Optional[float],
    wspd_500hpa_kmh: Optional[float],
    wdir_500hpa_deg: Optional[float],
) -> float:
    """
    Computes 0-6 km deep layer vertical wind shear (km/h) as the true vectorial difference
    between 10m surface wind and 500 hPa (~5.5-6 km altitude) mid-tropospheric wind.
    """
    if wspd_10m_kmh is None:
        wspd_10m_kmh = 0.0
    if wspd_500hpa_kmh is None:
        return round(float(wspd_10m_kmh), 1)

    dir_10 = wdir_10m_deg if wdir_10m_deg is not None else 0.0
    dir_500 = wdir_500hpa_deg if wdir_500hpa_deg is not None else dir_10

    # Meteorological wind: direction FROM which wind blows
    rad_10 = math.radians(dir_10)
    u_10 = -wspd_10m_kmh * math.sin(rad_10)
    v_10 = -wspd_10m_kmh * math.cos(rad_10)

    rad_500 = math.radians(dir_500)
    u_500 = -wspd_500hpa_kmh * math.sin(rad_500)
    v_500 = -wspd_500hpa_kmh * math.cos(rad_500)

    du = u_500 - u_10
    dv = v_500 - v_10

    shear_mag = math.sqrt(du * du + dv * dv)
    return round(shear_mag, 1)


def compute_stage1_hail_probability(
    cape: float,
    shear_kmh: float,
    freezing_level_m: Optional[float],
    precip_prob: float,
    precip_mm: float,
    wrf_nearby_mm: float,
    precip_prob_mean: Optional[float] = None,
    precip_mm_mean: Optional[float] = None,
    showers_mm: float = 0.0,
    cin_jkg: Optional[float] = None,
    lifted_index: Optional[float] = None,
    delta_t_700_500_c: Optional[float] = None,
    wmo_codes: Optional[List[Optional[float]]] = None,
) -> float:
    """
    Calculates calibrated Stage 1 hail probability (0.0 to 95.0%) for a single forecast step
    using conditional probability: P(Hail) = P(Storm Initiation) * P(Hail | Storm).

    Prevents false alarms on dry/capped days where latent CAPE exists without convective initiation,
    and requires both sufficient buoyancy (CAPE) and organization (0-6 km shear) for high risk.
    """
    prob_max = max(0.0, min(100.0, float(precip_prob)))
    prob_avg = max(0.0, min(100.0, float(precip_prob_mean if precip_prob_mean is not None else prob_max)))
    eff_prob = 0.65 * prob_avg + 0.35 * prob_max

    mm_max = max(0.0, float(precip_mm))
    mm_avg = max(0.0, float(precip_mm_mean if precip_mm_mean is not None else mm_max))
    showers_val = max(0.0, float(showers_mm))
    wrf_val = max(0.0, float(wrf_nearby_mm))

    valid_wmo = [int(round(c)) for c in (wmo_codes or []) if c is not None]
    has_wmo_hail = any(c in (96, 99) for c in valid_wmo)
    has_wmo_extreme_hail = any(c == 99 for c in valid_wmo)
    has_wmo_ts = any(c in (95, 96, 99) for c in valid_wmo)

    # 1. Convective Storm Initiation Factor P(Storm) in [0.0, 1.0]
    prob_sig = eff_prob / 100.0
    conv_rain = max(showers_val, mm_avg * 1.15, wrf_val * 0.45)
    rain_sig = min(1.0, 1.0 - math.exp(-conv_rain / 2.8))
    p_storm = max(prob_sig * 0.88, 0.50 * prob_sig + 0.50 * rain_sig)

    if has_wmo_hail:
        p_storm = max(p_storm, 0.88)
    elif has_wmo_ts:
        p_storm = max(p_storm, 0.68)

    # Strict dry / no-trigger gates (latent CAPE alone cannot produce hail without initiation)
    if prob_max <= 5.0 and mm_max < 0.1 and wrf_val < 0.2 and showers_val < 0.1 and not has_wmo_ts:
        p_storm = min(p_storm, 0.02)
    elif prob_max < 15.0 and mm_max < 0.3 and wrf_val < 0.5 and showers_val < 0.2 and not has_wmo_ts:
        p_storm = min(p_storm, 0.06)

    # CIN capping inversion suppression (unless convective storm already broke the cap)
    if cin_jkg is not None and cin_jkg > 50.0 and not has_wmo_ts and wrf_val < 2.0 and showers_val < 1.0:
        cin = float(cin_jkg)
        if cin <= 150.0:
            cin_mult = 1.0 - ((cin - 50.0) / 100.0) * 0.35
        elif cin <= 300.0:
            cin_mult = 0.65 - ((cin - 150.0) / 150.0) * 0.40
        else:
            cin_mult = 0.20
        p_storm *= cin_mult

    # 2. Conditional Hail Growth & Survival Factor P(Hail | Storm)
    cape_val = max(0.0, float(cape))
    if cape_val < 300.0:
        cape_factor = (cape_val / 300.0) * 0.08
    elif cape_val < 800.0:
        cape_factor = 0.08 + ((cape_val - 300.0) / 500.0) * 0.17
    elif cape_val < 1500.0:
        cape_factor = 0.25 + ((cape_val - 800.0) / 700.0) * 0.33
    elif cape_val < 2500.0:
        cape_factor = 0.58 + ((cape_val - 1500.0) / 1000.0) * 0.27
    else:
        cape_factor = min(0.98, 0.85 + ((cape_val - 2500.0) / 1300.0) * 0.13)

    if lifted_index is not None and lifted_index <= -4.0:
        cape_factor = min(0.98, cape_factor + min(0.06, (-float(lifted_index) - 4.0) * 0.02))

    shear_val = max(0.0, float(shear_kmh))
    if shear_val < 20.0:
        shear_factor = 0.15 + (shear_val / 20.0) * 0.10
    elif shear_val < 40.0:
        shear_factor = 0.25 + ((shear_val - 20.0) / 20.0) * 0.27
    elif shear_val < 65.0:
        shear_factor = 0.52 + ((shear_val - 40.0) / 25.0) * 0.28
    elif shear_val < 95.0:
        shear_factor = 0.80 + ((shear_val - 65.0) / 30.0) * 0.18
    else:
        shear_factor = 0.98

    # Multiplicative coupling (both strong updraft and deep-layer shear required)
    updraft_org = (cape_factor ** 0.55) * (shear_factor ** 0.45)

    # Freezing level height (optimal hail growth & ground survival in Córdoba: 2,800 - 3,900 m ASL)
    if freezing_level_m is None:
        freezing_factor = 0.85
    else:
        fl = float(freezing_level_m)
        if 2800.0 <= fl <= 3900.0:
            freezing_factor = 1.0
        elif 2200.0 <= fl < 2800.0:
            freezing_factor = 0.75 + ((fl - 2200.0) / 600.0) * 0.25
        elif fl < 2200.0:
            freezing_factor = 0.65
        elif 3900.0 < fl <= 4400.0:
            freezing_factor = 1.0 - ((fl - 3900.0) / 500.0) * 0.22
        elif 4400.0 < fl <= 5000.0:
            freezing_factor = 0.78 - ((fl - 4400.0) / 600.0) * 0.30
        else:
            freezing_factor = 0.45

    # Mid-level 700-500 hPa lapse rate factor (steep lapse boosts hail growth)
    if delta_t_700_500_c is None:
        lapse_factor = 0.95
    else:
        dt = float(delta_t_700_500_c)
        if dt >= 20.0:
            lapse_factor = 1.06
        elif dt >= 16.0:
            lapse_factor = 0.86 + ((dt - 16.0) / 4.0) * 0.20
        else:
            lapse_factor = max(0.70, 0.86 - ((16.0 - dt) / 4.0) * 0.16)

    p_hail_given_storm = min(0.95, updraft_org * freezing_factor * lapse_factor * 1.05)

    if has_wmo_hail:
        wmo_floor = 0.88 if has_wmo_extreme_hail else 0.72
        p_hail_given_storm = max(p_hail_given_storm, wmo_floor)

    if cape_val < 350.0 and not has_wmo_hail:
        p_hail_given_storm = min(p_hail_given_storm, 0.12)

    prob_pct = p_storm * p_hail_given_storm * 100.0

    # Reality gates for severe hail categories
    if cape_val < 1100.0 and not has_wmo_hail:
        prob_pct = min(prob_pct, 34.0)
    if shear_val < 40.0 and not has_wmo_hail:
        prob_pct = min(prob_pct, 34.0)

    return round(min(95.0, max(0.0, prob_pct)), 1)


def compute_stage1_step_score(
    cape: float,
    shear_kmh: float,
    freezing_level_m: Optional[float],
    precip_prob: float,
    precip_mm: float,
    wrf_nearby_mm: float,
) -> float:
    """Backward-compatible alias returning calibrated Stage 1 hail probability (0-95%)."""
    return compute_stage1_hail_probability(
        cape=cape,
        shear_kmh=shear_kmh,
        freezing_level_m=freezing_level_m,
        precip_prob=precip_prob,
        precip_mm=precip_mm,
        wrf_nearby_mm=wrf_nearby_mm,
    )


def score_to_level(probability_pct: float) -> str:
    """Maps calibrated hail probability (%) to standardized risk categories."""
    if probability_pct >= 65.0:
        return "extremo"
    elif probability_pct >= 35.0:
        return "alto"
    elif probability_pct >= 10.0:
        return "moderado"
    else:
        return "sin_riesgo"


async def scan_goes19_band13(
    client: Optional[httpx.AsyncClient] = None,
    lat: float = -33.1232,
    lon: float = -64.3493,
) -> Dict[str, Any]:
    """
    Stage 2 Satellite Scanner:
    Downloads the latest G19-ABI-FD-BAND13 grayscale calibrated tile for the target coordinates (z=6).
    Extracts sector pixels covering the target and ~60 km W, SW, S.
    Returns detected cloud top temperatures and core presence.
    """
    tx, ty, px, py = _latlon_to_tile_pixel_z6(lat, lon)
    cache_key = f"{tx}:{ty}:{px}:{py}"
    now_ts = time.time()
    cached_entry = _SATELLITE_SCAN_CACHE.get(cache_key)
    if cached_entry is not None and (now_ts - cached_entry[0]) < _SATELLITE_SCAN_TTL:
        return cached_entry[1]

    close_client = False
    if client is None:
        client = httpx.AsyncClient(timeout=15.0)
        close_client = True

    result: Dict[str, Any] = {
        "available": False,
        "severe_core_detected": False,
        "extreme_core_detected": False,
        "severe_pixels_count": 0,
        "extreme_pixels_count": 0,
        "severe_pixels_pct": 0.0,
        "min_brightness_temp_c": None,
        "center_brightness_temp_c": None,
        "local_min_brightness_temp_c": None,
        "local_cold_coverage_pct": 0.0,
        "glm_local_pixels": 0,
        "glm_sector_pixels": 0,
        "glm_lightning_overhead": False,
        "glm_lightning_nearby": False,
        "band08_center_temp_c": None,
        "band15_center_temp_c": None,
        "btd_13_15_c": None,
        "btd_08_13_c": None,
        "optically_thick_storm_cloud": False,
        "thin_cirrus_only": False,
        "cooling_rate_20m_c": None,
        "rapid_convective_growth": False,
        "approaching_storm_detected": False,
        "approaching_distance_km": None,
        "approaching_eta_min": None,
        "approaching_bearing_cardinal": None,
        "storm_speed_kmh": None,
        "timestamp_str": None,
    }

    try:
        # 1. Fetch latest times for GOES-19 Band 13 and GLM Lightning concurrently
        import asyncio
        r_times, r_glm_times = await asyncio.gather(
            client.get(REALEARTH_TIMES_URL, headers={"User-Agent": settings.USER_AGENT}),
            client.get(REALEARTH_GLM_TIMES_URL, headers={"User-Agent": settings.USER_AGENT}),
            return_exceptions=True,
        )
        if isinstance(r_times, Exception) or r_times.status_code != 200:
            return result

        times_data = r_times.json()
        t_list = times_data.get("G19-ABI-FD-BAND13", [])
        if not t_list:
            return result

        latest_time = t_list[-1]
        prev_time = t_list[-3] if len(t_list) >= 3 else (t_list[-2] if len(t_list) >= 2 else None)

        tile_url = REALEARTH_TILE_TEMPLATE.format(tx=tx, ty=ty, time=latest_time)
        b08_url = REALEARTH_BAND08_TILE_TEMPLATE.format(tx=tx, ty=ty, time=latest_time)
        b15_url = REALEARTH_BAND15_TILE_TEMPLATE.format(tx=tx, ty=ty, time=latest_time)
        prev_tile_url = REALEARTH_TILE_TEMPLATE.format(tx=tx, ty=ty, time=prev_time) if prev_time else None

        glm_tile_url = None
        glm_prev_tile_url = None
        glm_latest_time = None
        glm_prev_time = None
        if not isinstance(r_glm_times, Exception) and r_glm_times.status_code == 200:
            try:
                glm_list = r_glm_times.json().get("glmgroupdensity", [])
                if glm_list:
                    glm_latest_time = glm_list[-1]
                    glm_tile_url = REALEARTH_GLM_TILE_TEMPLATE.format(tx=tx, ty=ty, time=glm_latest_time)
                    if len(glm_list) >= 3:
                        glm_prev_time = glm_list[-3]
                        glm_prev_tile_url = REALEARTH_GLM_TILE_TEMPLATE.format(tx=tx, ty=ty, time=glm_prev_time)
                    elif len(glm_list) >= 2:
                        glm_prev_time = glm_list[-2]
                        glm_prev_tile_url = REALEARTH_GLM_TILE_TEMPLATE.format(tx=tx, ty=ty, time=glm_prev_time)
            except Exception:
                glm_tile_url = None

        # 2. Download Band 13, Band 08, Band 15, previous Band 13 (~20m ago), and GLM tiles concurrently
        async def _safe_get(url: Optional[str]):
            if not url:
                return None
            return await client.get(url, headers={"User-Agent": settings.USER_AGENT})

        r_tile, r_glm_tile, r_b08, r_b15, r_prev_tile, r_glm_prev = await asyncio.gather(
            _safe_get(tile_url),
            _safe_get(glm_tile_url),
            _safe_get(b08_url),
            _safe_get(b15_url),
            _safe_get(prev_tile_url),
            _safe_get(glm_prev_tile_url),
            return_exceptions=True,
        )

        if r_tile is None or isinstance(r_tile, Exception) or r_tile.status_code != 200 or len(r_tile.content) < 80:
            return result

        # 3. Process Band 13 with Pillow and NumPy
        img = Image.open(io.BytesIO(r_tile.content)).convert("L")
        arr = np.array(img)

        if arr.shape[0] < 256 or arr.shape[1] < 256:
            return result

        # Extract sector ~60 km W, SW, S of target coordinate
        x_min = max(0, px - 33)
        x_max = min(256, px + 12)
        y_min = max(0, py - 8)
        y_max = min(256, py + 32)
        sector = arr[y_min:y_max, x_min:x_max]
        sector_size = max(1, sector.size)

        severe_pixels = int(np.sum(sector >= PIXEL_THRESHOLD_SEVERE))
        extreme_pixels = int(np.sum(sector >= PIXEL_THRESHOLD_EXTREME))
        severe_pct = round((severe_pixels / sector_size) * 100.0, 2)

        # Min brightness temp (max pixel brightness)
        max_px = int(np.max(sector))
        min_temp_c = round((88.0 - max_px) / 1.51, 1)

        # Local ~20 km box centered on target coordinate
        lx_min = max(0, px - 10)
        lx_max = min(256, px + 11)
        ly_min = max(0, py - 10)
        ly_max = min(256, py + 11)
        local_box = arr[ly_min:ly_max, lx_min:lx_max]
        local_min_temp_c = round((88.0 - int(np.max(local_box))) / 1.51, 1) if local_box.size else min_temp_c
        local_cold_coverage_pct = round((int(np.sum(local_box >= PIXEL_THRESHOLD_COLD_CLOUD)) / max(1, local_box.size)) * 100.0, 1)

        # Center brightness temp for clear-sky physical check (3x3 px block centered on target)
        cx_min = max(0, px - 1)
        cx_max = min(256, px + 2)
        cy_min = max(0, py - 1)
        cy_max = min(256, py + 2)
        center_block = arr[cy_min:cy_max, cx_min:cx_max]
        mean_center_px = float(np.mean(center_block))
        center_brightness_temp_c = round((88.0 - mean_center_px) / 1.51, 1)

        # 3b. Multi-Spectral GOES-19 Analysis (Band 08 6.2um WV + Band 15 12.3um Dirty IR)
        def _decode_gray_tile(resp) -> Optional[np.ndarray]:
            if resp is None or isinstance(resp, Exception) or getattr(resp, "status_code", 0) != 200 or len(resp.content) < 80:
                return None
            im = Image.open(io.BytesIO(resp.content)).convert("L")
            a = np.array(im)
            return a if a.shape[0] >= 256 and a.shape[1] >= 256 else None

        arr_b08 = _decode_gray_tile(r_b08)
        arr_b15 = _decode_gray_tile(r_b15)
        arr_prev = _decode_gray_tile(r_prev_tile)

        b08_center_temp_c: Optional[float] = None
        b15_center_temp_c: Optional[float] = None
        btd_13_15_c: Optional[float] = None
        btd_08_13_c: Optional[float] = None

        # Evaluate BTD at the coldest local cloud pixel if cold cloud exists overhead/nearby, else center 3x3
        cold_mask = local_box >= 120  # <= ~-21 C
        if np.any(cold_mask):
            rel_idx = int(np.argmax(local_box))
            ry, rx = divmod(rel_idx, local_box.shape[1])
            ref_y, ref_x = ly_min + ry, lx_min + rx
            b13_ref_c = (88.0 - float(arr[ref_y, ref_x])) / 1.51
        else:
            ref_y, ref_x = None, None
            b13_ref_c = center_brightness_temp_c

        if arr_b08 is not None:
            mean_b08_center = float(np.mean(arr_b08[cy_min:cy_max, cx_min:cx_max]))
            b08_center_temp_c = round((88.0 - mean_b08_center) / 1.51, 1)
            b08_ref_c = (88.0 - float(arr_b08[ref_y, ref_x])) / 1.51 if ref_y is not None else b08_center_temp_c
            btd_08_13_c = round(b08_ref_c - b13_ref_c, 1)

        if arr_b15 is not None:
            mean_b15_center = float(np.mean(arr_b15[cy_min:cy_max, cx_min:cx_max]))
            b15_center_temp_c = round((88.0 - mean_b15_center) / 1.51, 1)
            b15_ref_c = (88.0 - float(arr_b15[ref_y, ref_x])) / 1.51 if ref_y is not None else b15_center_temp_c
            # Split Window BTD = TB13 - TB15: small/near-zero (<= 2.2 C) = optically thick rain/storm cloud;
            # large positive (>= 3.2 C) = thin semi-transparent non-precipitating high cirrus.
            btd_13_15_c = round(b13_ref_c - b15_ref_c, 1)

        # 4. Process GLM Lightning tiles (now and previous ~20m)
        def _decode_glm_alpha(resp) -> Optional[np.ndarray]:
            if resp is None or isinstance(resp, Exception) or getattr(resp, "status_code", 0) != 200 or len(resp.content) <= 100:
                return None
            try:
                g_img = Image.open(io.BytesIO(resp.content)).convert("RGBA")
                g_arr = np.array(g_img)
                if g_arr.shape[0] >= 256 and g_arr.shape[1] >= 256:
                    return g_arr[:, :, 3]
            except Exception:
                return None
            return None

        glm_alpha_now = _decode_glm_alpha(r_glm_tile)
        glm_alpha_prev = _decode_glm_alpha(r_glm_prev)
        glm_local_pixels = int(np.sum(glm_alpha_now[ly_min:ly_max, lx_min:lx_max] > 0)) if glm_alpha_now is not None else 0
        glm_sector_pixels = int(np.sum(glm_alpha_now[y_min:y_max, x_min:x_max] > 0)) if glm_alpha_now is not None else 0

        glm_lightning_overhead = glm_local_pixels >= 3
        glm_lightning_nearby = glm_lightning_overhead or glm_sector_pixels >= 8

        # Optical cloud-type classification using Band 08 + 13 + 15 + GLM
        has_cold_cloud = (local_min_brightness_temp_c := local_min_temp_c) <= -25.0
        thin_cirrus_only = bool(
            not glm_lightning_nearby
            and has_cold_cloud
            and btd_13_15_c is not None
            and btd_13_15_c >= 3.2
        )
        optically_thick_storm_cloud = bool(
            glm_lightning_overhead
            or (
                not thin_cirrus_only
                and has_cold_cloud
                and (
                    (btd_13_15_c is not None and btd_13_15_c <= 2.4)
                    or (btd_08_13_c is not None and btd_08_13_c >= -4.5)
                    or (btd_13_15_c is None and local_min_brightness_temp_c <= -45.0)
                )
            )
        )

        # 5. Temporal 20-min Cloud-Top Cooling Rate & Storm Advection Tracking (~90 km radius)
        cooling_rate_20m_c: Optional[float] = None
        rapid_convective_growth = False
        km_per_px = 40075.0 * max(0.2, math.cos(math.radians(lat))) / (64.0 * 256.0)

        t_now_dt = _parse_realearth_time(latest_time)
        t_prev_dt = _parse_realearth_time(prev_time) if prev_time else None
        ir_dt_min = ((t_now_dt - t_prev_dt).total_seconds() / 60.0) if (t_now_dt and t_prev_dt) else 20.0
        if ir_dt_min <= 0 or ir_dt_min > 90.0:
            ir_dt_min = 20.0

        if arr_prev is not None:
            prev_local_box = arr_prev[ly_min:ly_max, lx_min:lx_max]
            if prev_local_box.size > 0:
                prev_local_min_c = (88.0 - int(np.max(prev_local_box))) / 1.51
                raw_cool = local_min_temp_c - prev_local_min_c
                cooling_rate_20m_c = round(raw_cool * (20.0 / ir_dt_min), 1)
                if cooling_rate_20m_c <= -6.0 and local_min_temp_c <= -20.0 and not thin_cirrus_only:
                    rapid_convective_growth = True

        # Approaching storm vector: prefer GLM lightning clusters, fall back to convective IR cores (< -45C)
        approaching_storm_detected = False
        approaching_distance_km: Optional[float] = None
        approaching_eta_min: Optional[int] = None
        approaching_bearing_cardinal: Optional[str] = None
        storm_speed_kmh: Optional[float] = None

        c_now = None
        c_prev = None
        track_dt_min = ir_dt_min

        if glm_alpha_now is not None and glm_alpha_prev is not None and not glm_lightning_overhead:
            c_now = _extract_weighted_centroid(glm_alpha_now, px, py, radius_px=44, min_pixels=4)
            c_prev = _extract_weighted_centroid(glm_alpha_prev, px, py, radius_px=52, min_pixels=4)
            gt_now = _parse_realearth_time(glm_latest_time) if glm_latest_time else None
            gt_prev = _parse_realearth_time(glm_prev_time) if glm_prev_time else None
            if gt_now and gt_prev:
                g_dt = (gt_now - gt_prev).total_seconds() / 60.0
                if 5.0 <= g_dt <= 90.0:
                    track_dt_min = g_dt

        if (c_now is None or c_prev is None) and arr_prev is not None and not thin_cirrus_only:
            # Cold convective core mask (>= 156 ~ -45 C)
            mask_now = np.where(arr >= 156, arr - 155, 0)
            mask_prev = np.where(arr_prev >= 156, arr_prev - 155, 0)
            c_now = _extract_weighted_centroid(mask_now, px, py, radius_px=44, min_pixels=5)
            c_prev = _extract_weighted_centroid(mask_prev, px, py, radius_px=52, min_pixels=5)
            track_dt_min = ir_dt_min

        if c_now is not None and c_prev is not None:
            cx_now, cy_now, dist_now_px = c_now
            cx_prev, cy_prev, dist_prev_px = c_prev
            dist_now_km = dist_now_px * km_per_px
            dist_prev_km = dist_prev_px * km_per_px
            disp_km = math.sqrt((cx_now - cx_prev) ** 2 + (cy_now - cy_prev) ** 2) * km_per_px
            dt_hours = track_dt_min / 60.0
            closing_kmh = (dist_prev_km - dist_now_km) / dt_hours
            total_speed_kmh = disp_km / dt_hours
            # Physically plausible storm cell motion approaching target (not already overhead)
            if 2.5 <= dist_now_km <= 90.0 and 12.0 <= closing_kmh <= 125.0 and 12.0 <= total_speed_kmh <= 135.0:
                approaching_storm_detected = True
                approaching_distance_km = round(dist_now_km, 1)
                approaching_eta_min = max(5, min(90, int(round((dist_now_km / closing_kmh) * 60.0))))
                approaching_bearing_cardinal = _bearing_cardinal_from_delta(cx_now - px, cy_now - py)
                storm_speed_kmh = round(total_speed_kmh, 1)

        # Detection criteria: at least 4 contiguous or total severe pixels in the sector (~16 km² cell)
        has_severe = severe_pixels >= 4
        has_extreme = extreme_pixels >= 2

        result = {
            "available": True,
            "severe_core_detected": has_severe,
            "extreme_core_detected": has_extreme,
            "severe_pixels_count": severe_pixels,
            "extreme_pixels_count": extreme_pixels,
            "severe_pixels_pct": severe_pct,
            "min_brightness_temp_c": min_temp_c,
            "center_brightness_temp_c": center_brightness_temp_c,
            "local_min_brightness_temp_c": local_min_temp_c,
            "local_cold_coverage_pct": local_cold_coverage_pct,
            "glm_local_pixels": glm_local_pixels,
            "glm_sector_pixels": glm_sector_pixels,
            "glm_lightning_overhead": glm_lightning_overhead,
            "glm_lightning_nearby": glm_lightning_nearby,
            "band08_center_temp_c": b08_center_temp_c,
            "band15_center_temp_c": b15_center_temp_c,
            "btd_13_15_c": btd_13_15_c,
            "btd_08_13_c": btd_08_13_c,
            "optically_thick_storm_cloud": optically_thick_storm_cloud,
            "thin_cirrus_only": thin_cirrus_only,
            "cooling_rate_20m_c": cooling_rate_20m_c,
            "rapid_convective_growth": rapid_convective_growth,
            "approaching_storm_detected": approaching_storm_detected,
            "approaching_distance_km": approaching_distance_km,
            "approaching_eta_min": approaching_eta_min,
            "approaching_bearing_cardinal": approaching_bearing_cardinal,
            "storm_speed_kmh": storm_speed_kmh,
            "timestamp_str": latest_time,
        }

        _SATELLITE_SCAN_CACHE[cache_key] = (now_ts, result)
        return result

    except Exception as exc:
        logger.warning(f"Error scanning GOES-19 Band 13: {exc}")
        return result
    finally:
        if close_client:
            await client.aclose()


def _ensemble_blend(values: List[float]) -> float:
    """Blends median and mean to suppress single-model CAPE outliers while retaining ensemble consensus."""
    if not values:
        return 0.0
    if len(values) == 1:
        return float(values[0])
    return 0.5 * float(median(values)) + 0.5 * (sum(values) / len(values))


async def evaluate_hail_risk(
    open_meteo_data: Dict[str, Any],
    wrf_data: Dict[str, Any],
    metar_map: Dict[str, Dict[str, Any]],
    client: Optional[httpx.AsyncClient] = None,
    city_key: str = "rio_cuarto",
    lat: Optional[float] = None,
    lon: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Unified 2-Stage Calibrated Hail Probability Engine:
    1. Conditional Atmospheric Hail Probability (Stage 1) for the next 18 hours.
    2. Real-time GOES-19 Satellite Cold-Core Scanner (Stage 2, Río Cuarto corridor).
    3. Sentinel surface observations (SAOC/SAOR or SACO) for confirmed hail.
    4. Anti-false-positive filtering: rejects high harmless cirrus and dry/capped CAPE.
    """
    om_hourly = open_meteo_data.get("hourly", [])
    wrf_city = wrf_data.get("cities", {}).get(city_key, {})
    wrf_hourly_list = wrf_city.get("hourly", [])
    wrf_map = {item["timestamp_utc"]: item for item in wrf_hourly_list}

    # Step 1: Evaluate Stage 1 for future hours (next 18h for hero risk, up to 48h for hourly strip)
    now_local = datetime.now(CORDOBA_TZ)
    future_hourly_18h = []
    future_hourly_48h = []
    immediate_timestamps = set()
    for h_item in om_hourly:
        t_utc_str = h_item.get("timestamp_utc", "")
        try:
            dt_utc = datetime.fromisoformat(t_utc_str.replace("Z", "+00:00"))
            dt_loc = dt_utc.astimezone(CORDOBA_TZ)
            if (dt_loc >= now_local - timedelta(minutes=45)) and (dt_loc <= now_local + timedelta(hours=48)):
                future_hourly_48h.append(h_item)
                if dt_loc <= now_local + timedelta(hours=18):
                    future_hourly_18h.append(h_item)
                if dt_loc <= now_local + timedelta(hours=3):
                    immediate_timestamps.add(t_utc_str)
        except Exception:
            pass

    # Fallback if timestamps are synthetic (unit test fixtures)
    using_synthetic_window = not bool(future_hourly_18h)
    eval_window_18h = future_hourly_18h if future_hourly_18h else (om_hourly[:18] if len(om_hourly) >= 18 else om_hourly)
    eval_window_48h = future_hourly_48h if future_hourly_48h else om_hourly[:48]
    eval_18h_timestamps = {h.get("timestamp_utc") for h in eval_window_18h if h.get("timestamp_utc")}
    if using_synthetic_window:
        immediate_timestamps = {h.get("timestamp_utc") for h in eval_window_18h[:3] if h.get("timestamp_utc")}

    steps_scores: List[Tuple[str, float, float, float, float]] = []
    immediate_scores: List[float] = []
    hourly_probabilities: Dict[str, int] = {}
    max_cape = 0.0
    max_shear = 0.0
    avg_frz_lvl = 3500.0
    frz_counts = 0
    frz_sum = 0.0
    best_step_cape_ens = 0.0
    best_step_shear = 0.0

    for h_item in eval_window_48h:
        t_utc = h_item.get("timestamp_utc")
        in_18h = (t_utc in eval_18h_timestamps) if eval_18h_timestamps else True
        models = h_item.get("models", {})
        m_ifs = models.get("ecmwf_ifs025", {})
        m_icon = models.get("icon_seamless", {})
        m_gfs = models.get("gfs_seamless", {})
        physical_models = [m_ifs, m_icon, m_gfs]

        # CAPE: track max for diagnostics, use ensemble consensus for accuracy
        capes = [float(m["cape_jkg"]) for m in physical_models if m.get("cape_jkg") is not None]
        step_cape_max = max(capes) if capes else 0.0
        step_cape_ens = _ensemble_blend(capes)

        # 10m wind and 500hPa wind for shear
        w10 = m_ifs.get("wind_speed_kmh") or m_icon.get("wind_speed_kmh") or m_gfs.get("wind_speed_kmh") or 15.0
        d10 = m_ifs.get("wind_direction_deg") or m_icon.get("wind_direction_deg") or m_gfs.get("wind_direction_deg") or 0.0

        w500 = h_item.get("wind_speed_500hPa_kmh")
        if w500 is None:
            w500 = m_ifs.get("wind_speed_500hPa_kmh") or m_icon.get("wind_speed_500hPa_kmh") or m_gfs.get("wind_speed_500hPa_kmh") or 60.0
        d500 = h_item.get("wind_direction_500hPa_deg")
        if d500 is None:
            d500 = m_ifs.get("wind_direction_500hPa_deg") or m_icon.get("wind_direction_500hPa_deg") or m_gfs.get("wind_direction_500hPa_deg") or 270.0

        shear = calculate_wind_shear_0_6km(w10, d10, w500, d500)

        # Freezing level
        fl = h_item.get("freezing_level_height_m")
        if fl is None:
            fl = m_icon.get("freezing_level_height_m") or m_gfs.get("freezing_level_height_m") or m_ifs.get("freezing_level_height_m")

        # Precipitation, convective showers, WMO codes & WRF
        probs = [float(m["precip_prob_pct"]) for m in physical_models if m.get("precip_prob_pct") is not None]
        p_prob_max = max(probs) if probs else 0.0
        p_prob_mean = (sum(probs) / len(probs)) if probs else 0.0

        mms = [float(m["precip_mm"]) for m in physical_models if m.get("precip_mm") is not None]
        p_mm_max = max(mms) if mms else 0.0
        p_mm_mean = (sum(mms) / len(mms)) if mms else 0.0

        showers_vals = [float(m["showers_mm"]) for m in physical_models if m.get("showers_mm") is not None]
        showers_max = max(showers_vals) if showers_vals else 0.0

        wmo_codes = [m.get("weather_code") for m in physical_models if m.get("weather_code") is not None]

        # CIN, Lifted Index, 700-500 hPa lapse rate
        cin = h_item.get("convective_inhibition_jkg")
        if cin is None:
            cins = [float(m["convective_inhibition_jkg"]) for m in physical_models if m.get("convective_inhibition_jkg") is not None]
            cin = (sum(cins) / len(cins)) if cins else None

        li = h_item.get("lifted_index")
        if li is None:
            lis = [float(m["lifted_index"]) for m in physical_models if m.get("lifted_index") is not None]
            li = min(lis) if lis else None

        t700 = h_item.get("temperature_700hpa_c")
        t500 = h_item.get("temperature_500hpa_c")
        delta_t_700_500 = (float(t700) - float(t500)) if (t700 is not None and t500 is not None) else None

        wrf_step = wrf_map.get(t_utc, {})
        wrf_near = wrf_step.get("precip_nearby_max_mm") or 0.0

        step_prob = compute_stage1_hail_probability(
            cape=step_cape_ens,
            shear_kmh=shear,
            freezing_level_m=fl,
            precip_prob=p_prob_max,
            precip_mm=p_mm_max,
            wrf_nearby_mm=wrf_near,
            precip_prob_mean=p_prob_mean,
            precip_mm_mean=p_mm_mean,
            showers_mm=showers_max,
            cin_jkg=cin,
            lifted_index=li,
            delta_t_700_500_c=delta_t_700_500,
            wmo_codes=wmo_codes,
        )
        if t_utc:
            hourly_probabilities[t_utc] = int(round(step_prob))
        if in_18h:
            max_cape = max(max_cape, step_cape_max)
            max_shear = max(max_shear, shear)
            if fl is not None:
                frz_sum += fl
                frz_counts += 1
            steps_scores.append((t_utc, step_prob, step_cape_ens, shear, fl if fl is not None else 3500.0))
            if t_utc in immediate_timestamps or not t_utc:
                immediate_scores.append(step_prob)

    if frz_counts > 0:
        avg_frz_lvl = round(frz_sum / frz_counts, 0)

    if steps_scores:
        best_step = max(steps_scores, key=lambda x: x[1])
        peak_score = best_step[1]
        best_step_cape_ens = best_step[2]
        best_step_shear = best_step[3]
    else:
        peak_score = 0.0

    peak_score = round(peak_score, 1)
    peak_level = score_to_level(peak_score)
    immediate_score = round(max(immediate_scores), 1) if immediate_scores else peak_score
    immediate_level = score_to_level(immediate_score)

    # Compute peak window formatted in Córdoba local time
    peak_window_local = "Sin ventana de riesgo"
    if peak_score >= 10.0 and steps_scores:
        threshold = max(8.0, peak_score * 0.65)
        elevated_indices = [i for i, s in enumerate(steps_scores) if s[1] >= threshold]
        if elevated_indices:
            best_idx = max(elevated_indices, key=lambda i: steps_scores[i][1])
            min_idx = min(elevated_indices)
            max_idx = max(elevated_indices)
            if (max_idx - min_idx + 1) > 6:
                start_idx = max(min_idx, best_idx - 2)
                end_idx = min(max_idx, start_idx + 5)
                if (end_idx - start_idx + 1) < 6 and start_idx > min_idx:
                    start_idx = max(min_idx, end_idx - 5)
            else:
                start_idx = min_idx
                end_idx = max_idx

            t_first = steps_scores[start_idx][0]
            t_last = steps_scores[end_idx][0]
            try:
                dt_start = datetime.fromisoformat(t_first.replace("Z", "+00:00")).astimezone(CORDOBA_TZ)
                dt_end = datetime.fromisoformat(t_last.replace("Z", "+00:00")).astimezone(CORDOBA_TZ) + timedelta(hours=1)
                if dt_start.date() > now_local.date():
                    peak_window_local = f"Mañana {dt_start.strftime('%H:00')} - {dt_end.strftime('%H:00')}"
                elif dt_end.date() > dt_start.date():
                    peak_window_local = f"{dt_start.strftime('%H:00')} - Mañana {dt_end.strftime('%H:00')}"
                else:
                    peak_window_local = f"{dt_start.strftime('%H:00')} - {dt_end.strftime('%H:00')}"
            except Exception:
                peak_window_local = "Próximas 6 horas"

    # Step 2: Surface Sentinel Stations Hail Check
    target_icaos = ["SAOC", "SAOR"] if city_key == "rio_cuarto" else (["SACO"] if city_key == "cordoba" else ["SAOC", "SACO"])
    sentinel_hail_detected = False
    sentinel_hail_station = None
    sentinel_is_graupel = False
    for icao in target_icaos:
        obs = metar_map.get(icao, {})
        codes = [c.upper() for c in obs.get("wx_codes", [])]
        raw = (obs.get("raw_metar") or "").upper()
        has_gr = "GR" in codes or " GR " in f" {raw} " or "TSGR" in raw
        has_gs = "GS" in codes or " GS " in f" {raw} "
        if has_gr or has_gs:
            sentinel_hail_detected = True
            sentinel_hail_station = icao
            sentinel_is_graupel = has_gs and not has_gr
            break

    # Build sentinel_observations summary for Telegram /granizo compatibility
    sentinel_observations = {}
    for icao in ["SAOC", "SAOR", "SAOL"]:
        obs = metar_map.get(icao, {})
        sentinel_observations[icao] = {
            "weather_phenomena": obs.get("wx_codes", []) or [],
            "raw_metar": obs.get("raw_metar", ""),
        }

    # Step 3: Stage 2 GOES-19 Band 13 Satellite Scanner (dynamic tile for Río Cuarto, Córdoba & GPS)
    scan_lat = lat if lat is not None else (-31.4201 if city_key == "cordoba" else -33.1232)
    scan_lon = lon if lon is not None else (-64.1888 if city_key == "cordoba" else -64.3493)
    if lat is None and lon is None and city_key == "rio_cuarto":
        sat_scan = await scan_goes19_band13(client=client)
    else:
        sat_scan = await scan_goes19_band13(client=client, lat=scan_lat, lon=scan_lon)
    goes_severe_core = sat_scan.get("severe_core_detected", False)
    goes_extreme_core = sat_scan.get("extreme_core_detected", False)
    glm_lightning_nearby = sat_scan.get("glm_lightning_nearby", False)
    thin_cirrus_only = sat_scan.get("thin_cirrus_only", False)

    # Step 4: Mandatory Anti-False-Positive Filter & Real-Time Probability Fusion
    imminent_hail_active = False
    cirrus_rejected = False
    final_prob = peak_score

    if sentinel_hail_detected:
        imminent_hail_active = True
        local_station = "SAOC" if city_key == "rio_cuarto" else "SACO"
        if sentinel_hail_station == local_station:
            final_prob = max(final_prob, 95.0 if sentinel_is_graupel else 99.0)
        else:
            final_prob = max(final_prob, 85.0)
        peak_window_local = "Ahora (Confirmado)"
        explanation = (
            f"Alerta inmediata de granizo: reporte de superficie confirmado en la estación "
            f"{sentinel_hail_station} con precipitación de granizo/graupel (GR/GS)."
        )
    elif goes_severe_core and not thin_cirrus_only:
        if immediate_level in ("moderado", "alto", "extremo") or (
            goes_extreme_core and glm_lightning_nearby and peak_level in ("moderado", "alto", "extremo")
        ):
            imminent_hail_active = True
            if goes_extreme_core:
                final_prob = max(final_prob, 82.0)
            else:
                final_prob = max(final_prob, 65.0)
            peak_window_local = "Próximos 15 - 60 min"
            explanation = (
                f"Alerta satelital inmediata: núcleo convectivo severo con topes ultra-fríos "
                f"({sat_scan.get('min_brightness_temp_c')} °C) detectado en aproximación. "
                f"Probabilidad estimada del {round(final_prob):.0f}% con CAPE de {round(best_step_cape_ens or max_cape, 0)} J/kg "
                f"y cizalladura de {round(best_step_shear or max_shear, 0)} km/h."
            )
        elif glm_lightning_nearby:
            explanation = (
                f"Tormenta eléctrica activa en la región (topes GOES-19 {sat_scan.get('min_brightness_temp_c')} °C y rayos GLM), "
                f"pero sin potencial dinámico inmediato para granizo severo (riesgo actual {round(immediate_score):.0f}%, ventana pico {peak_window_local})."
            )
        else:
            cirrus_rejected = True
            explanation = (
                "Tope frío detectado satelitalmente pero descartado para granizo: atmósfera estable o sin disparo convectivo inmediato "
                f"(potencial inmediato {round(immediate_score):.0f}%, CAPE {round(max_cape, 0)} J/kg). Cirros o yunque residual sin riesgo de granizo."
            )
    else:
        cirrus_rejected = bool(goes_severe_core and thin_cirrus_only)
        if peak_level in ("alto", "extremo"):
            explanation = (
                f"Probabilidad {peak_level} de granizo ({round(final_prob):.0f}%) para la ventana {peak_window_local}. "
                f"CAPE máximo de {round(max_cape, 0)} J/kg y cizalladura 0-6 km de {round(max_shear, 0)} km/h."
            )
        elif peak_level == "moderado":
            explanation = (
                f"Probabilidad moderada de granizo ({round(final_prob):.0f}%) ante tormentas aisladas ({peak_window_local}). "
                f"Cizalladura de {round(max_shear, 0)} km/h e isoterma 0 °C a {round(avg_frz_lvl, 0)} m."
            )
        else:
            explanation = (
                f"Probabilidad muy baja de granizo ({round(final_prob):.0f}%). "
                "Sin disparo convectivo ni condiciones dinámicas suficientes para granizo."
            )

    final_prob = round(min(99.0, max(0.0, final_prob)), 1)
    final_prob_int = int(round(final_prob))
    final_level = score_to_level(final_prob)

    return {
        "level": final_level,
        "probability_pct": final_prob_int,
        "score": float(final_prob_int),
        "peak_window_local": peak_window_local,
        "cape_max": round(max_cape, 0),
        "shear_0_6km_kmh": round(max_shear, 1),
        "freezing_level_m": round(avg_frz_lvl, 0),
        "goes_severe_core_detected": goes_severe_core,
        "sentinel_hail_detected": sentinel_hail_detected,
        "imminent_hail_alert": imminent_hail_active,
        "cirrus_rejected": cirrus_rejected,
        "explanation": explanation,
        "center_brightness_temp_c": sat_scan.get("center_brightness_temp_c"),
        "stage2_details": sat_scan,
        "hourly_probabilities": hourly_probabilities,
        "sentinel_observations": sentinel_observations,
    }
