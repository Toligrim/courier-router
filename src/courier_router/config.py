from __future__ import annotations
import os
from dataclasses import dataclass
from dotenv import load_dotenv

load_dotenv()

@dataclass
class Config:
    dadata_token: str = os.getenv("DADATA_TOKEN", "")
    dadata_secret: str = os.getenv("DADATA_SECRET", "")
    ors_api_key: str = os.getenv("ORS_API_KEY", "")
    osrm_url: str = os.getenv("OSRM_URL", "http://127.0.0.1:5000")
    llm_provider: str = os.getenv("LLM_PROVIDER", "none").lower()
    openai_api_key: str = os.getenv("OPENAI_API_KEY", "")
    openai_model: str = os.getenv("OPENAI_MODEL", "gpt-5.6-luna")
    anthropic_api_key: str = os.getenv("ANTHROPIC_API_KEY", "")
    anthropic_model: str = os.getenv("ANTHROPIC_MODEL", "claude-sonnet-5")
    geocoder: str = os.getenv("GEOCODER", "yandex").lower()
    address_dictionary_dir: str = os.getenv("ADDRESS_DICTIONARY_DIR", "data/cache/address-dictionary")
    dadata_use_clean: bool = os.getenv("DADATA_USE_CLEAN", "0").strip().lower() not in {"0", "false", "no", ""}
    router: str = os.getenv("ROUTER", "ors").lower()
    db_path: str = os.getenv("DB_PATH", "data/cache/courier-router.db")
    depot_address: str = os.getenv("DEPOT_ADDRESS", "ул Костюшко, д 2, Санкт-Петербург")
    depot_lat: str = os.getenv("DEPOT_LAT", "")
    depot_lon: str = os.getenv("DEPOT_LON", "")
    default_service_min: int = int(os.getenv("DEFAULT_SERVICE_MIN", "10"))
    solver_time_limit_sec: int = int(os.getenv("SOLVER_TIME_LIMIT_SEC", "8"))
    # Единая прямоугольная зона допустимых координат (СПб/ЛО).
    region_min_lat: float = float(os.getenv("REGION_MIN_LAT", "58.2"))
    region_max_lat: float = float(os.getenv("REGION_MAX_LAT", "61.7"))
    region_min_lon: float = float(os.getenv("REGION_MIN_LON", "26.5"))
    region_max_lon: float = float(os.getenv("REGION_MAX_LON", "36.5"))
    # Второй источник координат: Яндекс Карты через headless-браузер (нужен playwright + chromium).
    yandex_crosscheck: bool = os.getenv("YANDEX_CROSSCHECK", "0").strip().lower() in {"1", "true", "yes", "on"}
    # Расхождение DaData↔Яндекс больше этого (метры) → берём координаты Яндекса и помечаем на сверку.
    yandex_xcheck_warn_m: float = float(os.getenv("YANDEX_XCHECK_WARN_M", "75"))
    tile_url: str = os.getenv("TILE_URL", "https://tile.openstreetmap.org/{z}/{x}/{y}.png")
    tile_user_agent: str = os.getenv("TILE_USER_AGENT", "courier-router/0.1")
