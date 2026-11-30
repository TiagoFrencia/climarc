from typing import Dict, Any, List, Optional
import httpx
from ..config import settings

OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"
MODELS = ["ecmwf_ifs025", "icon_seamless", "gfs_seamless", "ecmwf_aifs025"]


async def fetch_open_meteo_forecast(
    lat: float,
    lon: float,
    client: Optional[httpx.AsyncClient] = None
) -> Dict[str, Any]:
    """
    Fetches 7-day hourly and daily forecast for ECMWF IFS 0.25, ICON Seamless, GFS Seamless,
    and ECMWF AIFS 0.25 AI model.
    Includes hail, convective shear (500hPa), freezing level height, UV index, and solar times.
    """
    params = {
        "latitude": lat,
        "longitude": lon,
        "hourly": (
            "temperature_2m,apparent_temperature,relative_humidity_2m,dew_point_2m,"
            "precipitation,precipitation_probability,rain,showers,"
            "cloud_cover,cloud_cover_low,cloud_cover_mid,cloud_cover_high,"
            "wind_speed_10m,wind_gusts_10m,wind_direction_10m,surface_pressure,pressure_msl,"
            "weather_code,cape,convective_inhibition,lifted_index,temperature_700hPa,temperature_500hPa,"
            "wind_speed_500hPa,wind_direction_500hPa,freezing_level_height,uv_index"
        ),
        "minutely_15": "precipitation,rain,weather_code",
        "forecast_minutely_15": 96,
        "daily": (
            "weather_code,temperature_2m_max,temperature_2m_min,"
            "precipitation_sum,precipitation_probability_max,wind_speed_10m_max,"
            "sunrise,sunset,uv_index_max"
        ),
        "timezone": "UTC",
        "models": ",".join(MODELS),
    }

    close_client = False
    if client is None:
        client = httpx.AsyncClient(timeout=settings.HTTP_TIMEOUT_SECONDS)
        close_client = True

    try:
        resp = await client.get(OPEN_METEO_URL, params=params)
        if resp.status_code != 200:
            return {
                "available": False,
                "error": f"Open-Meteo returned status {resp.status_code}",
                "hourly": [],
                "minutely_15": [],
                "daily": [],
            }

        data = resp.json()
        raw_hourly = data.get("hourly", {})
        raw_minutely_15 = data.get("minutely_15", {})
        raw_daily = data.get("daily", {})

        times = raw_hourly.get("time", [])

        # Structure hourly series by timestamp
        hourly_records: List[Dict[str, Any]] = []
        for idx, t_raw in enumerate(times):
            t_iso = f"{t_raw}:00Z" if len(t_raw) == 16 else f"{t_raw}Z"

            model_data = {}
            for m in MODELS:
                t2 = _get_series_val(raw_hourly, f"temperature_2m_{m}", idx)
                app_t2 = _get_series_val(raw_hourly, f"apparent_temperature_{m}", idx)
                rh2 = _get_series_val(raw_hourly, f"relative_humidity_2m_{m}", idx)
                td2 = _get_series_val(raw_hourly, f"dew_point_2m_{m}", idx)
                precip = _get_series_val(raw_hourly, f"precipitation_{m}", idx)
                precip_prob = _get_series_val(raw_hourly, f"precipitation_probability_{m}", idx)
                rain = _get_series_val(raw_hourly, f"rain_{m}", idx)
                showers = _get_series_val(raw_hourly, f"showers_{m}", idx)
                cc_total = _get_series_val(raw_hourly, f"cloud_cover_{m}", idx)
                cc_low = _get_series_val(raw_hourly, f"cloud_cover_low_{m}", idx)
                cc_mid = _get_series_val(raw_hourly, f"cloud_cover_mid_{m}", idx)
                cc_high = _get_series_val(raw_hourly, f"cloud_cover_high_{m}", idx)
                wspd = _get_series_val(raw_hourly, f"wind_speed_10m_{m}", idx)
                wgst = _get_series_val(raw_hourly, f"wind_gusts_10m_{m}", idx)
                wdir = _get_series_val(raw_hourly, f"wind_direction_10m_{m}", idx)
                psfc = _get_series_val(raw_hourly, f"surface_pressure_{m}", idx)
                pmsl = _get_series_val(raw_hourly, f"pressure_msl_{m}", idx)
                wcode = _get_series_val(raw_hourly, f"weather_code_{m}", idx)
                cape = _get_series_val(raw_hourly, f"cape_{m}", idx)
                cin = _get_series_val(raw_hourly, f"convective_inhibition_{m}", idx)
                li = _get_series_val(raw_hourly, f"lifted_index_{m}", idx)
                t700 = _get_series_val(raw_hourly, f"temperature_700hPa_{m}", idx)
                t500 = _get_series_val(raw_hourly, f"temperature_500hPa_{m}", idx)
                w_500 = _get_series_val(raw_hourly, f"wind_speed_500hPa_{m}", idx)
                dir_500 = _get_series_val(raw_hourly, f"wind_direction_500hPa_{m}", idx)
                frz_lvl = _get_series_val(raw_hourly, f"freezing_level_height_{m}", idx)
                uv = _get_series_val(raw_hourly, f"uv_index_{m}", idx)

                model_data[m] = {
                    "temperature_c": t2,
                    "apparent_temperature_c": app_t2,
                    "relative_humidity_pct": rh2,
                    "dew_point_c": td2,
                    "precip_mm": precip,
                    "precip_prob_pct": precip_prob,
                    "rain_mm": rain,
                    "showers_mm": showers,
                    "cloud_cover_pct": cc_total,
                    "cloud_cover_low_pct": cc_low,
                    "cloud_cover_mid_pct": cc_mid,
                    "cloud_cover_high_pct": cc_high,
                    "wind_speed_kmh": wspd,
                    "wind_gust_kmh": wgst,
                    "wind_direction_deg": wdir,
                    "surface_pressure_hpa": psfc,
                    "pressure_msl_hpa": pmsl,
                    "weather_code": wcode,
                    "cape_jkg": cape,
                    "convective_inhibition_jkg": cin,
                    "lifted_index": li,
                    "temperature_700hpa_c": t700,
                    "temperature_500hpa_c": t500,
                    "wind_speed_500hPa_kmh": w_500,
                    "wind_direction_500hPa_deg": dir_500,
                    "freezing_level_height_m": frz_lvl,
                    "uv_index": uv,
                }

            # Best available fallback across models for convective / atmospheric parameters
            best_w500 = _first_valid([model_data[m].get("wind_speed_500hPa_kmh") for m in ["ecmwf_ifs025", "icon_seamless", "gfs_seamless"]])
            best_d500 = _first_valid([model_data[m].get("wind_direction_500hPa_deg") for m in ["ecmwf_ifs025", "icon_seamless", "gfs_seamless"]])
            best_frz = _first_valid([model_data[m].get("freezing_level_height_m") for m in ["icon_seamless", "gfs_seamless", "ecmwf_ifs025"]])
            best_uv = _first_valid([model_data[m].get("uv_index") for m in ["gfs_seamless", "icon_seamless", "ecmwf_ifs025"]]) or 0.0
            best_cin = _first_valid([model_data[m].get("convective_inhibition_jkg") for m in ["gfs_seamless", "icon_seamless", "ecmwf_ifs025"]])
            best_li = _first_valid([model_data[m].get("lifted_index") for m in ["gfs_seamless", "icon_seamless", "ecmwf_ifs025"]])
            best_t700 = _first_valid([model_data[m].get("temperature_700hpa_c") for m in ["ecmwf_ifs025", "icon_seamless", "gfs_seamless"]])
            best_t500 = _first_valid([model_data[m].get("temperature_500hpa_c") for m in ["ecmwf_ifs025", "icon_seamless", "gfs_seamless"]])
            best_td = _first_valid([model_data[m].get("dew_point_c") for m in ["ecmwf_ifs025", "icon_seamless", "gfs_seamless"]])
            best_cc = _first_valid([model_data[m].get("cloud_cover_pct") for m in ["ecmwf_ifs025", "icon_seamless", "gfs_seamless"]])
            best_cc_low = _first_valid([model_data[m].get("cloud_cover_low_pct") for m in ["ecmwf_ifs025", "icon_seamless", "gfs_seamless"]])
            best_cc_mid = _first_valid([model_data[m].get("cloud_cover_mid_pct") for m in ["ecmwf_ifs025", "icon_seamless", "gfs_seamless"]])
            best_cc_high = _first_valid([model_data[m].get("cloud_cover_high_pct") for m in ["ecmwf_ifs025", "icon_seamless", "gfs_seamless"]])

            hourly_records.append({
                "timestamp_utc": t_iso,
                "models": model_data,
                "dew_point_c": best_td,
                "cloud_cover_pct": best_cc,
                "cloud_cover_low_pct": best_cc_low,
                "cloud_cover_mid_pct": best_cc_mid,
                "cloud_cover_high_pct": best_cc_high,
                "wind_speed_500hPa_kmh": best_w500,
                "wind_direction_500hPa_deg": best_d500,
                "freezing_level_height_m": best_frz,
                "convective_inhibition_jkg": best_cin,
                "lifted_index": best_li,
                "temperature_700hpa_c": best_t700,
                "temperature_500hpa_c": best_t500,
                "uv_index": round(best_uv, 1) if best_uv is not None else 0.0,
            })

        # Structure 15-minute high-resolution nowcast series (0-24h)
        minutely_times = raw_minutely_15.get("time", []) if isinstance(raw_minutely_15, dict) else []
        minutely_15_records: List[Dict[str, Any]] = []
        m15_weights = {"ecmwf_ifs025": 0.40, "icon_seamless": 0.35, "gfs_seamless": 0.25}
        for idx, t_raw in enumerate(minutely_times):
            t_iso = f"{t_raw}:00Z" if len(t_raw) == 16 else f"{t_raw}Z"
            weighted_p = 0.0
            w_sum = 0.0
            max_p = 0.0
            wcodes_15: List[int] = []
            for m, wt in m15_weights.items():
                p15 = _get_series_val(raw_minutely_15, f"precipitation_{m}", idx)
                if p15 is None:
                    p15 = _get_series_val(raw_minutely_15, f"rain_{m}", idx)
                if p15 is not None:
                    weighted_p += p15 * wt
                    w_sum += wt
                    if p15 > max_p:
                        max_p = p15
                wc15 = _get_series_val(raw_minutely_15, f"weather_code_{m}", idx)
                if wc15 is not None:
                    wcodes_15.append(int(wc15))
            if w_sum > 0:
                ens_p15 = round(weighted_p / w_sum, 2)
                minutely_15_records.append({
                    "timestamp_utc": t_iso,
                    "precip_mm": ens_p15,
                    "max_precip_mm": round(max_p, 2),
                    "weather_code": max(wcodes_15) if wcodes_15 else 0,
                })

        # Structure daily series
        daily_times = raw_daily.get("time", [])
        daily_records: List[Dict[str, Any]] = []
        for idx, date_str in enumerate(daily_times):
            daily_model_data = {}
            for m in MODELS:
                daily_model_data[m] = {
                    "temperature_max_c": _get_series_val(raw_daily, f"temperature_2m_max_{m}", idx),
                    "temperature_min_c": _get_series_val(raw_daily, f"temperature_2m_min_{m}", idx),
                    "precipitation_sum_mm": _get_series_val(raw_daily, f"precipitation_sum_{m}", idx),
                    "precipitation_probability_max_pct": _get_series_val(raw_daily, f"precipitation_probability_max_{m}", idx),
                    "wind_speed_max_kmh": _get_series_val(raw_daily, f"wind_speed_10m_max_{m}", idx),
                    "weather_code": _get_series_val(raw_daily, f"weather_code_{m}", idx),
                    "sunrise": _get_series_str(raw_daily, f"sunrise_{m}", idx),
                    "sunset": _get_series_str(raw_daily, f"sunset_{m}", idx),
                    "uv_index_max": _get_series_val(raw_daily, f"uv_index_max_{m}", idx),
                }

            best_sunrise = _first_valid_str([daily_model_data[m].get("sunrise") for m in ["ecmwf_ifs025", "icon_seamless", "gfs_seamless"]])
            best_sunset = _first_valid_str([daily_model_data[m].get("sunset") for m in ["ecmwf_ifs025", "icon_seamless", "gfs_seamless"]])
            best_uv_max = _first_valid([daily_model_data[m].get("uv_index_max") for m in ["gfs_seamless", "icon_seamless", "ecmwf_ifs025"]])

            daily_records.append({
                "date": date_str,
                "models": daily_model_data,
                "sunrise": best_sunrise,
                "sunset": best_sunset,
                "uv_index_max": best_uv_max,
            })

        return {
            "available": True,
            "latitude": lat,
            "longitude": lon,
            "hourly": hourly_records,
            "minutely_15": minutely_15_records,
            "daily": daily_records,
        }

    except Exception as exc:
        return {
            "available": False,
            "error": str(exc),
            "hourly": [],
            "minutely_15": [],
            "daily": [],
        }
    finally:
        if close_client:
            await client.aclose()


def _get_series_val(data_dict: Dict[str, Any], key: str, index: int) -> Optional[float]:
    series = data_dict.get(key)
    if series and index < len(series):
        val = series[index]
        return float(val) if val is not None else None
    return None


def _get_series_str(data_dict: Dict[str, Any], key: str, index: int) -> Optional[str]:
    series = data_dict.get(key)
    if series and index < len(series):
        val = series[index]
        return str(val) if val is not None else None
    return None


def _first_valid(items: List[Optional[float]]) -> Optional[float]:
    for item in items:
        if item is not None:
            return item
    return None


def _first_valid_str(items: List[Optional[str]]) -> Optional[str]:
    for item in items:
        if item and item.strip():
            return item.strip()
    return None
