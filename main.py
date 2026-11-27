import hashlib
import json
import logging
import math
import ntpath
import os
import queue
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
import webbrowser
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from http.client import IncompleteRead
from io import BytesIO
from logging.handlers import RotatingFileHandler
from pathlib import Path
from tkinter import messagebox
from tkinter import font as tkfont
from typing import Callable, TypeVar
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener

from city_search import CitySearch, fit_text

try:
    import certifi
except ImportError:
    # A source update may precede dependency installation. Keep the UI usable,
    # but never send a weather request with the old system trust store.
    certifi = None

try:
    import pystray
except Exception:  # noqa: BLE001
    pystray = None

try:
    from PIL import Image, ImageDraw, ImageFilter, ImageTk
except Exception:  # noqa: BLE001
    Image = None
    ImageDraw = None
    ImageFilter = None
    ImageTk = None


APP_NAME = "Weather Report"
APP_SLUG = "weather-report"
LOGGER = logging.getLogger(APP_SLUG)
LOGGER.addHandler(logging.NullHandler())
LOGGER.propagate = False
GEOCODING_URL = "https://geocoding-api.open-meteo.com/v1/search"
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
OPEN_METEO_TERMS_URL = "https://open-meteo.com/en/terms"
WINDOWS_TASKBAR_SETTINGS_URI = "ms-settings:taskbar"
REFRESH_INTERVAL_MS = 30 * 60 * 1000
WEATHER_RETRY_DELAYS_MS = (60_000, 120_000, 300_000)
MAX_SERVER_RETRY_DELAY_SECONDS = 24 * 60 * 60
FRESH_WEATHER_MAX_AGE_MINUTES = 15
UPDATE_CHECK_DELAY_MS = 10 * 1000
MAX_JSON_RESPONSE_BYTES = 2 * 1024 * 1024
MIN_CERTIFI_VERSION = (2026, 10, 19)
MAX_SETTINGS_BYTES = 64 * 1024
MAX_CITY_QUERY_LENGTH = 120
TRAY_TOOLTIP_MAX_UTF16_UNITS = 127
DEFAULT_CITY = "Helsinki"
VALID_TEMPERATURE_UNITS = {"celsius", "fahrenheit"}
FORECAST_DAYS = 7
POPUP_FORECAST_DAYS = max(1, FORECAST_DAYS - 1)
RAIN_PROBABILITY_LOOKAHEAD_HOURS = 6
UPDATE_REMOTE = "origin"
UPDATE_BRANCH = "main"
UPDATE_REMOTE_REF = f"refs/remotes/{UPDATE_REMOTE}/{UPDATE_BRANCH}"
GIT_REPOSITORY_ENV_VARS = {
    "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE", "GIT_PREFIX",
    "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_IMPLICIT_WORK_TREE",
    "GIT_GRAFT_FILE", "GIT_SHALLOW_FILE", "GIT_NAMESPACE", "GIT_REPLACE_REF_BASE",
    "GIT_NO_REPLACE_OBJECTS", "GIT_CONFIG", "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT",
}
PROJECT_DIR = Path(__file__).resolve().parent
RUNTIME_DIR = Path(getattr(sys, "_MEIPASS", PROJECT_DIR))
IS_FROZEN = bool(getattr(sys, "frozen", False))
APP_EXECUTABLE_PATH = Path(sys.executable).resolve()
APP_WORKING_DIR = APP_EXECUTABLE_PATH.parent if IS_FROZEN else PROJECT_DIR
APP_VERSION_DATE = json.loads((RUNTIME_DIR / "app_metadata.json").read_text(encoding="utf-8"))["date"]
FOOTER_CREDITS = "Säädata: Open-Meteo (CC BY 4.0) · Käyttöehdot"
FOOTER_TEXT = f"{FOOTER_CREDITS} • Versio: {APP_VERSION_DATE}"


def _runtime_file_signature() -> tuple[tuple[str, str], ...] | None:
    if IS_FROZEN:
        return None

    files = [
        PROJECT_DIR / name for name in (
            "main.py", "city_search.py", "app_metadata.json", "requirements.txt",
            "start_weather_app.bat", "start_weather_app.vbs",
            "assets/app.ico", "assets/logo.png",
        )
    ]
    # Editing sources and documentation do not change the running UI.
    for pattern in ("assets/weather-icons/*.png", "assets/metric-icons/*.png", "assets/fonts/*.ttf"):
        files.extend(PROJECT_DIR.glob(pattern))

    signature: list[tuple[str, str]] = []
    for path in files:
        try:
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            continue
        signature.append(
            (
                str(path.relative_to(PROJECT_DIR)).casefold(),
                digest,
            )
        )
    return tuple(sorted(signature))


RUNTIME_FILE_SIGNATURE_AT_START = _runtime_file_signature()


def _resolve_settings_dir() -> Path:
    settings_root = os.environ.get("APPDATA") or os.environ.get("LOCALAPPDATA")
    if not settings_root:
        return APP_WORKING_DIR

    return Path(settings_root) / APP_SLUG


_settings_dir = _resolve_settings_dir()
try:
    _settings_dir.mkdir(parents=True, exist_ok=True)
except OSError:
    _settings_dir = APP_WORKING_DIR

SETTINGS_PATH = _settings_dir / "weather_settings.json"
ASSETS_DIR = RUNTIME_DIR / "assets"
APP_ICON_PATH = ASSETS_DIR / "app.ico"
APP_LOGO_PATH = ASSETS_DIR / "logo.png"
WEATHER_ICONS_DIR = ASSETS_DIR / "weather-icons"
METRIC_ICONS_DIR = ASSETS_DIR / "metric-icons"
FONTS_DIR = ASSETS_DIR / "fonts"
EXO2_FONT_FILES = (
    FONTS_DIR / "Exo2-Regular.ttf",
    FONTS_DIR / "Exo2-Bold.ttf",
)
APP_FONTS_REGISTERED = False
STARTUP_SHORTCUT_NAME = f"{APP_SLUG}.lnk"
LEGACY_STARTUP_SHORTCUT_NAMES = (f"{APP_NAME}.lnk",)
DESKTOP_SHORTCUT_NAME = f"{APP_NAME}.lnk"
STARTUP_SHORTCUT_LOCK = threading.RLock()


def configure_error_logging() -> bool:
    if any(isinstance(handler, RotatingFileHandler) for handler in LOGGER.handlers):
        return True
    try:
        SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(
            SETTINGS_PATH.with_name("weather-report.log"), maxBytes=512 * 1024,
            backupCount=1, encoding="utf-8", errors="backslashreplace",
        )
    except OSError:
        # Diagnostics must not prevent startup on a read-only or full disk.
        return False
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    LOGGER.setLevel(logging.WARNING)
    LOGGER.addHandler(handler)
    return True


class WeatherServiceError(RuntimeError):
    """The weather service returned a response the app cannot safely use."""


class CityNotFoundError(WeatherServiceError):
    """The requested city was not present in the geocoding response."""


DARK_BG = "#0B0E14"
SURFACE_BG = "#121722"
BORDER_COLOR = "#2A3445"
TEXT_PRIMARY = "#F4F7FB"
TEXT_MUTED = "#7F8A99"
ACCENT_BLUE = "#7FC0FF"
ACCENT_GOLD = "#FFD07A"
ACCENT_LAVENDER = "#B9ACFF"
POPUP_LAYER_BG = "#0A2431"
POPUP_INPUT_BG = "#173B49"
POPUP_CONTENT_PAD = 10
POPUP_CORNER_RADIUS = 44
POPUP_BG_OPACITY = 0.85
POPUP_CONTROL_HEIGHT = 26
HERO_ICON_WIDTH = 87
HERO_ICON_HEIGHT = 84
FORECAST_ICON_WIDTH = 43
FORECAST_ICON_HEIGHT = 39
SUN_EVENT_ICON_SIZE = 15
DEFAULT_POPUP_THEME = "petrol"
POPUP_THEMES = {
    "petrol": {
        "name": "Petroli (oletus)",
        "top": "#09485D",
        "bottom": "#04182C",
        "blob1": "#197089",
        "blob2": "#126079",
        "blob3": "#03121D",
        "blob4": "#010B14",
        "preview": "#2FA8CB",
    },
    "forest": {
        "name": "Forest",
        "top": "#1A5B4B",
        "bottom": "#0C2A22",
        "blob1": "#2E8A72",
        "blob2": "#236E5B",
        "blob3": "#102A22",
        "blob4": "#0A1B16",
        "preview": "#49B693",
    },
    "sunset": {
        "name": "Sunset",
        "top": "#8C4B2B",
        "bottom": "#2E1620",
        "blob1": "#B86A3A",
        "blob2": "#9C4B52",
        "blob3": "#351C24",
        "blob4": "#201018",
        "preview": "#F08A55",
    },
    "sand": {
        "name": "Sand",
        "top": "#6E5B3E",
        "bottom": "#2A2218",
        "blob1": "#9B8257",
        "blob2": "#7A6647",
        "blob3": "#332A1E",
        "blob4": "#201A13",
        "preview": "#D8B37B",
    },
    "graphite": {
        "name": "Graphite",
        "top": "#3C4652",
        "bottom": "#171D24",
        "blob1": "#5D6C7E",
        "blob2": "#495766",
        "blob3": "#202933",
        "blob4": "#151B22",
        "preview": "#98A7BA",
    },
    "lagoon": {
        "name": "Lagoon",
        "top": "#006E78",
        "bottom": "#04272F",
        "blob1": "#00A7B5",
        "blob2": "#0C8895",
        "blob3": "#063741",
        "blob4": "#052129",
        "preview": "#2DE8FF",
    },
    "neon": {
        "name": "Neon Lime",
        "top": "#0D6B38",
        "bottom": "#041E11",
        "blob1": "#24B35F",
        "blob2": "#1A8E4B",
        "blob3": "#0A2B18",
        "blob4": "#061A10",
        "preview": "#52F28C",
    },
    "ultraviolet": {
        "name": "Ultraviolet",
        "top": "#5A2D8A",
        "bottom": "#1E1030",
        "blob1": "#8A4BD0",
        "blob2": "#6F3CB0",
        "blob3": "#281842",
        "blob4": "#180F29",
        "preview": "#C786FF",
    },
    "lava": {
        "name": "Lava",
        "top": "#8C2E16",
        "bottom": "#2B120B",
        "blob1": "#CC4C24",
        "blob2": "#A53A1A",
        "blob3": "#3A1810",
        "blob4": "#22100B",
        "preview": "#FF7A3C",
    },
    "amber": {
        "name": "Amber",
        "top": "#866315",
        "bottom": "#2E2208",
        "blob1": "#C8941C",
        "blob2": "#A37717",
        "blob3": "#3C2C0E",
        "blob4": "#241A08",
        "preview": "#FFD04A",
    },
    "cyberpink": {
        "name": "Cyber Pink",
        "top": "#8B1F66",
        "bottom": "#2A0E24",
        "blob1": "#D63A9A",
        "blob2": "#AE2D7E",
        "blob3": "#39142F",
        "blob4": "#220C1D",
        "preview": "#FF62C0",
    },
    "midnight": {
        "name": "Midnight",
        "top": "#1F2C5E",
        "bottom": "#0A1027",
        "blob1": "#3853A8",
        "blob2": "#2E4488",
        "blob3": "#121A3D",
        "blob4": "#0B1129",
        "preview": "#78A3FF",
    },
}

APP_FONT_FAMILY = "Exo 2"
DISPLAY_FONT = APP_FONT_FAMILY
TEXT_FONT = APP_FONT_FAMILY
SYMBOL_FONT = "Segoe UI Symbol"
EMOJI_FONT = "Segoe UI Emoji"

WEEKDAY_SHORT_FI = {
    0: "Ma",
    1: "Ti",
    2: "Ke",
    3: "To",
    4: "Pe",
    5: "La",
    6: "Su",
}


@dataclass(frozen=True)
class WeatherStyle:
    icon: str
    icon_key: str
    label: str
    accent: str


_WEATHER_STYLES = {
    code: style
    for codes, style in (
        ((0,), WeatherStyle(icon="☀", icon_key="sun", label="Selkeää", accent=ACCENT_GOLD)),
        ((1, 2), WeatherStyle(icon="⛅", icon_key="partly-cloudy", label="Puolipilvistä", accent="#E9C37A")),
        ((3,), WeatherStyle(icon="☁", icon_key="cloudy", label="Pilvistä", accent="#D6DEEA")),
        ((45, 48), WeatherStyle(icon="🌫", icon_key="fog", label="Sumua", accent="#BCC8D7")),
        ((51, 53, 55), WeatherStyle(icon="🌦", icon_key="drizzle", label="Tihkua", accent="#8CC7FF")),
        ((56, 57), WeatherStyle(icon="🌧", icon_key="freezing-rain", label="Jäätävää tihkua", accent="#9EDBFF")),
        ((61, 63, 65), WeatherStyle(icon="🌧", icon_key="rain", label="Sadetta", accent=ACCENT_BLUE)),
        ((66, 67), WeatherStyle(icon="🌧", icon_key="freezing-rain", label="Jäätävää sadetta", accent="#9EDBFF")),
        ((71, 73, 75), WeatherStyle(icon="❄", icon_key="snow", label="Lumisadetta", accent="#BEE9FF")),
        ((77,), WeatherStyle(icon="❄", icon_key="snow-grains", label="Lumijyväsiä", accent="#BEE9FF")),
        ((80, 81, 82), WeatherStyle(icon="🌦", icon_key="showers", label="Sadekuuroja", accent=ACCENT_BLUE)),
        ((85, 86), WeatherStyle(icon="❄", icon_key="snow-showers", label="Lumikuuroja", accent="#BEE9FF")),
        ((95,), WeatherStyle(icon="⛈", icon_key="thunder", label="Ukkosta", accent=ACCENT_LAVENDER)),
        ((96, 99), WeatherStyle(icon="⛈", icon_key="thunder-hail", label="Ukkosta ja rakeita", accent=ACCENT_LAVENDER)),
    )
    for code in codes
}
_NIGHT_WEATHER_STYLES = {
    0: replace(_WEATHER_STYLES[0], icon="🌙", icon_key="moon"),
    **{
        code: replace(_WEATHER_STYLES[code], icon_key=f"{_WEATHER_STYLES[code].icon_key}-night")
        for code in (1, 2, 80, 81, 82, 85, 86, 95)
    },
}
_UNKNOWN_WEATHER_STYLE = WeatherStyle(icon="•", icon_key="unknown", label="Tuntematon", accent="#D5DAE3")


WEATHER_ICON_KEYS = frozenset({
    "sun", "moon", "partly-cloudy", "partly-cloudy-night", "cloud", "cloudy",
    "fog", "drizzle", "showers", "showers-night", "rain", "freezing-rain",
    "snow", "snow-showers", "snow-showers-night", "snow-grains",
    "thunder", "thunder-night", "thunder-hail", "unknown",
})


def register_app_fonts() -> None:
    global APP_FONTS_REGISTERED

    if APP_FONTS_REGISTERED:
        return

    if os.name != "nt":
        APP_FONTS_REGISTERED = True
        return

    try:
        import ctypes
    except Exception:  # noqa: BLE001
        APP_FONTS_REGISTERED = True
        return

    try:
        add_font_resource = ctypes.windll.gdi32.AddFontResourceExW
        add_font_resource.argtypes = [ctypes.c_wchar_p, ctypes.c_uint, ctypes.c_void_p]
        add_font_resource.restype = ctypes.c_int
    except Exception:  # noqa: BLE001
        APP_FONTS_REGISTERED = True
        return
    private_font = 0x10

    for font_path in EXO2_FONT_FILES:
        if not font_path.exists():
            continue
        try:
            add_font_resource(str(font_path), private_font, None)
        except Exception:  # noqa: BLE001
            continue

    APP_FONTS_REGISTERED = True


def _normalize_weather_icon_key(icon_key: object) -> str:
    normalized = icon_key.strip().lower() if isinstance(icon_key, str) else ""
    return normalized if normalized in WEATHER_ICON_KEYS else "unknown"


def _weather_icon_path(icon_key: str) -> Path:
    normalized = _normalize_weather_icon_key(icon_key)
    return WEATHER_ICONS_DIR / f"{normalized}.png"


def _trim_transparent_margins(image, *, alpha_threshold: int = 3):
    if image is None or "A" not in image.getbands():
        return image

    alpha = image.getchannel("A").point(lambda value: 255 if value > alpha_threshold else 0)
    bbox = alpha.getbbox()
    if not bbox:
        return image
    return image.crop(bbox)


def _load_weather_icon_image(icon_key: str):
    if Image is None:
        return None

    candidate_paths = (
        _weather_icon_path(icon_key),
        _weather_icon_path("cloud"),
        _weather_icon_path("unknown"),
    )
    visited: set[Path] = set()
    for path in candidate_paths:
        if path in visited or not path.is_file():
            continue
        visited.add(path)
        try:
            with Image.open(path) as image:
                return image.convert("RGBA")
        except OSError:
            continue
    return None


def _resize_weather_icon_image(image, width: int, height: int):
    if Image is None or image is None:
        return None

    width = max(1, int(width))
    height = max(1, int(height))
    image = _trim_transparent_margins(image)
    scale = min(width / image.width, height / image.height)
    size = (max(1, round(image.width * scale)), max(1, round(image.height * scale)))
    resized = image.resize(size, Image.Resampling.LANCZOS)
    if size == (width, height):
        return resized

    canvas = Image.new("RGBA", (width, height))
    canvas.paste(resized, ((width - resized.width) // 2, (height - resized.height) // 2))
    return canvas


def build_weather_icon_photo(icon_key: str, width: int, height: int):
    if ImageTk is None:
        return None

    image = _resize_weather_icon_image(_load_weather_icon_image(icon_key), width, height)
    if image is None:
        return None
    return ImageTk.PhotoImage(image)


def build_weather_tray_icon(icon_key: str):
    # The faint outer shadow should not determine the size of a tiny tray glyph.
    image = _trim_transparent_margins(_load_weather_icon_image(icon_key), alpha_threshold=24)
    if image is None:
        return None

    tray_size = 64
    long_side = tray_size - 2  # One pixel for the contour at either end.
    short_side = long_side * min(image.size) / max(image.size)
    # Use some of the free space while keeping slim icons and crescents recognizable.
    short_side += min(short_side * 0.18, (long_side - short_side) * 0.4)
    short_side = max(1, round(short_side))
    size = (long_side, short_side) if image.width >= image.height else (short_side, long_side)
    image = image.resize(size, Image.Resampling.LANCZOS)
    origin = ((tray_size - image.width) // 2, (tray_size - image.height) // 2)

    # A half-pixel contour at 16 px keeps pale clouds visible on a light taskbar.
    alpha = Image.new("L", (tray_size, tray_size))
    alpha.paste(image.getchannel("A"), origin)
    tray = Image.new("RGBA", alpha.size, (43, 69, 91))
    tray.putalpha(alpha.filter(ImageFilter.MaxFilter(5)).point(lambda value: value // 2))
    tray.alpha_composite(image, origin)
    return tray


def _metric_icon_path(icon_key: str) -> Path:
    normalized = (icon_key or "").strip().lower().replace("_", "-")
    return METRIC_ICONS_DIR / f"{normalized}.png"


def _load_metric_icon_image(icon_key: str):
    if Image is None:
        return None

    path = _metric_icon_path(icon_key)
    try:
        with Image.open(path) as image:
            return image.convert("RGBA")
    except OSError:
        return None


def build_metric_icon_photo(icon_key: str, width: int, height: int):
    if ImageTk is None:
        return None

    image = _resize_weather_icon_image(_load_metric_icon_image(icon_key), width, height)
    if image is None:
        return None
    return ImageTk.PhotoImage(image)


def _hex_to_rgb(color: str) -> tuple[int, int, int]:
    value = (color or "").strip().lstrip("#")
    if len(value) != 6:
        return (0, 0, 0)
    try:
        return (int(value[0:2], 16), int(value[2:4], 16), int(value[4:6], 16))
    except ValueError:
        return (0, 0, 0)


def build_popup_background_image(width: int, height: int, theme: dict):
    if Image is None or ImageDraw is None or ImageFilter is None or ImageTk is None:
        return None

    width = max(1, width)
    height = max(1, height)
    scale = 4
    small_w = max(1, width // scale)
    small_h = max(1, height // scale)

    top_r, top_g, top_b = _hex_to_rgb(theme.get("top", "#09485D"))
    bottom_r, bottom_g, bottom_b = _hex_to_rgb(theme.get("bottom", "#04182C"))
    blob1 = _hex_to_rgb(theme.get("blob1", "#197089"))
    blob2 = _hex_to_rgb(theme.get("blob2", "#126079"))
    blob3 = _hex_to_rgb(theme.get("blob3", "#03121D"))
    blob4 = _hex_to_rgb(theme.get("blob4", "#010B14"))

    base = Image.new("RGBA", (small_w, small_h), (top_r, top_g, top_b, 255))
    draw = ImageDraw.Draw(base)

    for y in range(small_h):
        t = y / max(1, small_h - 1)
        r = int(top_r + (bottom_r - top_r) * t)
        g = int(top_g + (bottom_g - top_g) * t)
        b = int(top_b + (bottom_b - top_b) * t)
        draw.line((0, y, small_w, y), fill=(r, g, b, 255))

    draw.ellipse((-small_w * 0.20, -small_h * 0.10, small_w * 0.42, small_h * 1.10), fill=(*blob1, 170))
    draw.ellipse((small_w * 0.70, small_h * 0.32, small_w * 1.22, small_h * 1.08), fill=(*blob2, 155))
    draw.ellipse((-small_w * 0.04, small_h * 0.56, small_w * 1.12, small_h * 1.26), fill=(*blob3, 210))
    draw.ellipse((small_w * 0.12, -small_h * 0.14, small_w * 1.04, small_h * 0.72), fill=(*blob4, 175))

    blurred = base.filter(ImageFilter.GaussianBlur(radius=max(4, small_w // 14)))
    full = blurred.resize((width, height), Image.Resampling.LANCZOS)
    if POPUP_BG_OPACITY < 1.0:
        alpha = full.getchannel("A").point(lambda value: int(value * POPUP_BG_OPACITY))
        full.putalpha(alpha)
    return ImageTk.PhotoImage(full)


def format_clock_fi(value: datetime) -> str:
    day_short = WEEKDAY_SHORT_FI.get(value.weekday(), "")
    return f"{day_short} {value:%d.%m.%Y %H:%M:%S}"


def _normalize_city_query(value: object) -> str:
    if not isinstance(value, str):
        return ""
    normalized = " ".join(value.split())
    try:
        normalized.encode("utf-8")
    except UnicodeEncodeError:
        # JSON can decode a lone surrogate that cannot be sent in a URL or
        # written back to the settings file as UTF-8.
        return ""
    return normalized


def _saved_place(value: object) -> dict | None:
    if not isinstance(value, dict):
        return None
    name = _normalize_city_query(value.get("name"))
    if not name or len(name) > MAX_CITY_QUERY_LENGTH:
        return None
    try:
        latitude, longitude = _coordinates_from_place(value)
    except WeatherServiceError:
        return None
    place = {"name": name, "latitude": latitude, "longitude": longitude}
    for key in ("admin1", "admin2", "admin3", "country"):
        text = _normalize_city_query(value.get(key))
        if text and len(text) <= MAX_CITY_QUERY_LENGTH:
            place[key] = text
    return place


def load_settings() -> dict:
    settings = {
        "city": DEFAULT_CITY,
        "temperature_unit": "celsius",
        "popup_theme": DEFAULT_POPUP_THEME,
    }

    try:
        with SETTINGS_PATH.open("rb") as handle:
            payload = handle.read(MAX_SETTINGS_BYTES + 1)
        if len(payload) > MAX_SETTINGS_BYTES:
            return settings
        saved = json.loads(payload.decode("utf-8-sig"))
    except (OSError, ValueError, RecursionError):
        return settings

    if not isinstance(saved, dict):
        return settings

    city = _normalize_city_query(saved.get("city"))
    if city and len(city) <= MAX_CITY_QUERY_LENGTH:
        settings["city"] = city

    temperature_unit = _clean_text(saved.get("temperature_unit")).lower()
    if temperature_unit not in VALID_TEMPERATURE_UNITS:
        temperature_unit = "celsius"
    settings["temperature_unit"] = temperature_unit

    popup_theme = _clean_text(saved.get("popup_theme")).lower()
    if popup_theme not in POPUP_THEMES:
        popup_theme = DEFAULT_POPUP_THEME
    settings["popup_theme"] = popup_theme

    place = _saved_place(saved.get("place"))
    if place is not None and place["name"].casefold() == settings["city"].casefold():
        settings["place"] = place

    return settings


def save_settings(settings: dict) -> bool:
    temporary_path = SETTINGS_PATH.with_name(f".{SETTINGS_PATH.name}.{os.getpid()}.tmp")
    try:
        payload = (json.dumps(settings, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
        if len(payload) > MAX_SETTINGS_BYTES:
            return False
        SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
        with temporary_path.open("wb") as handle:
            handle.write(payload)
        os.replace(temporary_path, SETTINGS_PATH)
        return True
    except (OSError, TypeError, ValueError, RecursionError):
        try:
            temporary_path.unlink(missing_ok=True)
        except OSError:
            pass
        return False


class _HTTPSRedirectHandler(HTTPRedirectHandler):
    def http_error_302(self, request, response, code, message, headers):
        # urllib otherwise drains redirect bodies with an unbounded read().
        # This client never uses error/redirect bodies, so close the socket and
        # let the standard redirect parser and loop guard use an empty stream.
        response.close()
        return super().http_error_302(request, BytesIO(), code, message, headers)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302

    def redirect_request(self, request, response, code, message, headers, new_url):
        if request.type == "https" and urlsplit(new_url).scheme != "https":
            raise HTTPError(
                request.full_url, code,
                "Sääpalvelu ohjasi suojatun yhteyden suojaamattomaan osoitteeseen.",
                headers, response,
            )
        # Python 3.10's handler does not know 308 and loses HEAD on redirects.
        # For our bodyless methods, 307 provides the same redirect semantics.
        parent_code = 307 if code == 308 and request.get_method() in {"GET", "HEAD"} else code
        redirected = super().redirect_request(request, response, parent_code, message, headers, new_url)
        if redirected is not None and request.get_method() == "HEAD":
            redirected.method = "HEAD"
        return redirected


def _open_weather_request(request: Request, *, timeout: float, context: ssl.SSLContext):
    opener = build_opener(HTTPSHandler(context=context), _HTTPSRedirectHandler())
    return opener.open(request, timeout=timeout)


def _create_https_context() -> ssl.SSLContext:
    try:
        version = tuple(int(part) for part in getattr(certifi, "__version__", "").split("."))
    except (AttributeError, ValueError):
        version = ()
    if len(version) != 3 or version < MIN_CERTIFI_VERSION:
        raise WeatherServiceError(
            "HTTPS-varmenteet puuttuvat tai ovat vanhentuneet. Päivitä sovelluksen riippuvuudet."
        )

    try:
        ca_bundle = certifi.where()
        if not ca_bundle:
            raise OSError("CA bundle is missing")
        # Passing cafile directly avoids merging Windows/environment CA stores
        # that can still trust the compromised eMudhra/emSign certificates.
        context = ssl.create_default_context(cafile=ca_bundle)
        context.set_alpn_protocols(["http/1.1"])
        return context
    except (OSError, ValueError) as error:
        raise WeatherServiceError(
            "HTTPS-varmenteita ei voitu ladata. Päivitä sovelluksen riippuvuudet."
        ) from error


def _get_json(url: str, params: dict) -> dict:
    query = urlencode(params)
    request = Request(
        f"{url}?{query}" if query else url,
        headers={
            "Accept": "application/json",
            "User-Agent": f"{APP_SLUG}-desktop",
        },
    )
    try:
        with _open_weather_request(request, timeout=12, context=_create_https_context()) as response:
            # HTTPResponse leaves length unset for chunked responses, where a
            # Content-Length header does not describe the actual framing.
            declared_length = getattr(response, "length", None)
            if isinstance(declared_length, int) and declared_length > MAX_JSON_RESPONSE_BYTES:
                raise WeatherServiceError("Sääpalvelun vastaus oli liian suuri.")
            raw_payload = response.read(MAX_JSON_RESPONSE_BYTES + 1)
            if len(raw_payload) > MAX_JSON_RESPONSE_BYTES:
                raise WeatherServiceError("Sääpalvelun vastaus oli liian suuri.")
            # HTTPResponse.read(amt) can return early EOF without enforcing the
            # declared Content-Length. Preserve this as a retryable transport
            # error, even when the received prefix happens to be valid JSON.
            remaining = getattr(response, "length", None)
            if isinstance(remaining, int) and remaining > 0:
                raise IncompleteRead(raw_payload, remaining)
            charset = response.headers.get_content_charset() or "utf-8"
    except HTTPError as error:
        error.close()
        raise

    try:
        payload = json.loads(raw_payload.decode(charset))
    except (LookupError, ValueError, RecursionError) as error:
        raise WeatherServiceError("Sääpalvelu palautti virheellisen vastauksen.") from error

    if not isinstance(payload, dict):
        raise WeatherServiceError("Sääpalvelun vastaus oli väärässä muodossa.")
    return payload


def search_cities(city_name: str, count: int = CitySearch.LIMIT) -> list[dict]:
    normalized_city = _normalize_city_query(city_name)
    if not normalized_city:
        raise CityNotFoundError("Paikkakunnan nimi puuttuu.")
    if len(normalized_city) > MAX_CITY_QUERY_LENGTH:
        raise WeatherServiceError(
            f"Paikkakunnan nimi saa olla enintään {MAX_CITY_QUERY_LENGTH} merkkiä."
        )

    payload = _get_json(
        GEOCODING_URL,
        {
            "name": normalized_city,
            "count": count,
            "language": "fi",
            "format": "json",
        },
    )
    results = payload.get("results", [])
    if not isinstance(results, list):
        raise WeatherServiceError("Paikkatiedon vastaus oli väärässä muodossa.")
    places = []
    seen = set()
    for result in results:
        place = _saved_place(result)
        if place is None:
            continue
        key = (place["name"].casefold(), place["latitude"], place["longitude"])
        if key not in seen:
            seen.add(key)
            places.append(place)
    if results and not places:
        raise WeatherServiceError("Paikkatiedon vastaus oli väärässä muodossa.")
    # Keep service relevance: a short exact name need not beat a likely prefix.
    return places[:count]


def geocode_city(city_name: str) -> dict:
    places = search_cities(city_name, count=1)
    if not places:
        raise CityNotFoundError("Paikkakuntaa ei löytynyt.")
    return places[0]


def get_weather(latitude: float, longitude: float, temperature_unit: str = "celsius") -> dict:
    normalized_unit = _clean_text(temperature_unit).lower()
    if normalized_unit not in VALID_TEMPERATURE_UNITS:
        normalized_unit = "celsius"

    return _get_json(
        FORECAST_URL,
        {
            "latitude": latitude,
            "longitude": longitude,
            "temperature_unit": normalized_unit,
            "current": ",".join(
                [
                    "temperature_2m",
                    "relative_humidity_2m",
                    "weather_code",
                    "wind_speed_10m",
                    "wind_direction_10m",
                    "is_day",
                ]
            ),
            "daily": ",".join(
                [
                    "weather_code",
                    "temperature_2m_max",
                    "temperature_2m_min",
                    "precipitation_sum",
                    "sunrise",
                    "sunset",
                ]
            ),
            "hourly": "precipitation_probability",
            "wind_speed_unit": "ms",
            "timezone": "auto",
            "forecast_days": FORECAST_DAYS,
            # Include the current hour and the last partially overlapping hour.
            # For fractional UTC offsets, Open-Meteo can start an hour earlier
            # when aligning the hourly range to its whole-hour offset.
            "forecast_hours": RAIN_PROBABILITY_LOOKAHEAD_HOURS + 3,
        },
    )


def _is_certificate_error(error: BaseException) -> bool:
    return isinstance(error, URLError) and isinstance(error.reason, ssl.SSLCertVerificationError)


def _server_retry_delay(error: HTTPError) -> float:
    if error.code not in {429, 503} or error.headers is None:
        return 0.0
    value = error.headers.get("Retry-After", "").strip()
    if value.isascii() and value.isdecimal():
        seconds = float(value)
    else:
        try:
            when = parsedate_to_datetime(value)
        except (OverflowError, ValueError):
            return 0.0
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        seconds = (when - datetime.now(timezone.utc)).total_seconds()
    # Bound the automatic delay and keep it within Tk's millisecond timer range.
    return min(max(0.0, seconds), MAX_SERVER_RETRY_DELAY_SECONDS)


_Response = TypeVar("_Response")


def _request_with_retry(
    operation: Callable[[], _Response],
    attempts: int = 2,
    retry_delay_seconds: float = 1.0,
) -> _Response:
    attempts = max(1, attempts)
    delay = max(0.0, retry_delay_seconds)
    for attempt in range(attempts):
        try:
            return operation()
        except HTTPError as error:
            error.close()
            retryable = error.code in {408, 425, 429} or error.code >= 500
            # Let the refresh timer handle a longer wait instead of occupying
            # the worker and blocking queued manual searches.
            if not retryable or attempt == attempts - 1 or _server_retry_delay(error) > delay:
                raise
        except (URLError, TimeoutError, ConnectionError, IncompleteRead) as error:
            if _is_certificate_error(error) or attempt == attempts - 1:
                raise
        time.sleep(delay)


class ServiceBackoff:
    """Share each service's Retry-After across weather and suggestion workers."""

    def __init__(self) -> None:
        self._deadlines: dict[str, float] = {}
        self._lock = threading.Lock()

    def remaining_ms(self, service: str) -> int:
        with self._lock:
            return max(0, math.ceil((self._deadlines.get(service, 0.0) - time.monotonic()) * 1000))

    def request(self, service: str, operation: Callable[[], _Response], *, attempts: int = 2) -> _Response:
        def attempt() -> _Response:
            if self.remaining_ms(service):
                raise WeatherServiceError("Palvelu pyysi odottamaan ennen seuraavaa hakua.")
            try:
                return operation()
            except HTTPError as error:
                delay = _server_retry_delay(error)
                if delay:
                    with self._lock:
                        self._deadlines[service] = max(self._deadlines.get(service, 0.0), time.monotonic() + delay)
                raise

        return _request_with_retry(attempt, attempts=attempts)


def _as_dict(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _as_list(value: object) -> list:
    return value if isinstance(value, list) else []


def _sequence_item(values: object, index: int = 0) -> object | None:
    sequence = _as_list(values)
    return sequence[index] if 0 <= index < len(sequence) else None


def _clean_text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _coerce_number(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _coordinates_from_place(place: object) -> tuple[float, float]:
    place_data = _as_dict(place)
    latitude = _coerce_number(place_data.get("latitude"))
    longitude = _coerce_number(place_data.get("longitude"))
    if (
        latitude is None
        or longitude is None
        or not -90 <= latitude <= 90
        or not -180 <= longitude <= 180
    ):
        raise WeatherServiceError("Paikkatiedosta puuttuivat kelvolliset koordinaatit.")
    return latitude, longitude


def _is_daytime(value: object) -> bool:
    number = _coerce_number(value)
    return True if number is None else number != 0


def validate_weather_payload(weather: object) -> None:
    weather_data = _as_dict(weather)
    current = _as_dict(weather_data.get("current"))
    daily = _as_dict(weather_data.get("daily"))
    if not current:
        raise WeatherServiceError("Sääpalvelun vastauksesta puuttui nykytila.")
    weather_code = _coerce_number(current.get("weather_code"))
    if weather_code is None or not weather_code.is_integer():
        raise WeatherServiceError("Sääpalvelun vastauksesta puuttui kelvollinen säätilakoodi.")
    if _coerce_number(current.get("temperature_2m")) is None:
        raise WeatherServiceError("Sääpalvelun vastauksesta puuttui lämpötila.")
    dates = _as_list(daily.get("time"))
    if not dates:
        raise WeatherServiceError("Sääpalvelun vastauksesta puuttui päiväennuste.")
    parsed_dates = []
    for value in dates:
        try:
            parsed = date.fromisoformat(value)
        except (TypeError, ValueError):
            raise WeatherServiceError("Päiväennusteen päivämäärä oli virheellinen.") from None
        if value != parsed.isoformat() or (parsed_dates and parsed - parsed_dates[-1] != timedelta(days=1)):
            raise WeatherServiceError("Päiväennusteen päivämäärät eivät olleet peräkkäisiä.")
        parsed_dates.append(parsed)
    if "time" in current:
        current_time = _parse_open_meteo_time(current["time"])
        if current_time is None or current_time.date() not in parsed_dates:
            raise WeatherServiceError("Nykytila ja päiväennuste eivät kohdistuneet samalle päivälle.")


def _today_forecast_index(weather: dict) -> int:
    current_time = _parse_open_meteo_time(_as_dict(weather.get("current")).get("time"))
    if current_time is None:
        return 0
    return weather["daily"]["time"].index(current_time.date().isoformat())


def _weather_date_changed(weather: dict) -> bool:
    current_time = _parse_open_meteo_time(_as_dict(weather.get("current")).get("time"))
    offset = _coerce_number(weather.get("utc_offset_seconds"))
    if current_time is None or offset is None or not -86400 < offset < 86400:
        return False
    # Use the forecast location's clock, not the computer's local date.
    location_now = datetime.now(timezone.utc) + timedelta(seconds=offset)
    return location_now.date() != current_time.date()


def resolve_weather_style(code: int | float | str | None, is_day: bool = True) -> WeatherStyle:
    numeric_code = _coerce_number(code)
    code = int(numeric_code) if numeric_code is not None and numeric_code.is_integer() else None
    if code in _NIGHT_WEATHER_STYLES and not is_day:
        return _NIGHT_WEATHER_STYLES[code]
    return _WEATHER_STYLES.get(code, _UNKNOWN_WEATHER_STYLE)


def format_temperature(value: object, unit_symbol: str) -> str:
    number = _coerce_number(value)
    normalized_unit = _clean_text(unit_symbol)
    if number is None:
        return f"-°{normalized_unit}"
    return f"{round(number)}°{normalized_unit}"


def format_metric(
    value: object, suffix: str = "", decimals: int = 0, *,
    minimum: float | None = None, maximum: float | None = None,
) -> str:
    number = _coerce_number(value)
    if (
        number is None
        or (minimum is not None and number < minimum)
        or (maximum is not None and number > maximum)
    ):
        return "-"
    decimals = max(0, int(decimals))
    if decimals:
        rounded = round(number, decimals)
        return f"{rounded if rounded else 0:.{decimals}f}{suffix}"
    return f"{round(number)}{suffix}"


def format_wind_direction(value: object) -> str:
    number = _coerce_number(value)
    if number is None or not 0 <= number <= 360:
        return "-"

    directions = [
        "pohjoinen",
        "pohjoiskoillinen",
        "koillinen",
        "itäkoillinen",
        "itä",
        "itäkaakko",
        "kaakko",
        "eteläkaakko",
        "etelä",
        "etelälounas",
        "lounas",
        "länsilounas",
        "länsi",
        "länsiluode",
        "luode",
        "pohjoisluode",
    ]
    index = int((number + 11.25) % 360 // 22.5)
    return directions[index]


def format_time_short(value: object) -> str:
    parsed = _parse_open_meteo_time(value)
    return parsed.strftime("%H:%M") if parsed else "-"


def _format_sun_events(daily: dict, index: int) -> tuple[str, str]:
    day = _sequence_item(daily.get("time"), index)
    sunrise = _sequence_item(daily.get("sunrise"), index)
    sunset = _sequence_item(daily.get("sunset"), index)
    # Open-Meteo encodes polar night as two identical local midnights and
    # polar day as the midnights at the start and end of the forecast day.
    if sunrise == f"{day}T00:00" and isinstance(sunset, str) and sunset.endswith("T00:00"):
        rise_time = _parse_open_meteo_time(sunrise)
        set_time = _parse_open_meteo_time(sunset)
        if rise_time is not None and set_time is not None and (set_time.date() - rise_time.date()).days in (0, 1):
            return "-", "-"
    return format_time_short(sunrise), format_time_short(sunset)


def _parse_open_meteo_time(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None

    normalized = value.strip()
    # A date without a clock time must not become a fictitious midnight event.
    if "T" not in normalized and " " not in normalized:
        return None
    if normalized.endswith("Z"):
        normalized = f"{normalized[:-1]}+00:00"
    try:
        return datetime.fromisoformat(normalized)
    except ValueError:
        return None


def max_precipitation_probability_next_hours(
    weather: object,
    hours: int = RAIN_PROBABILITY_LOOKAHEAD_HOURS,
) -> int | None:
    if hours <= 0:
        return None

    weather_data = _as_dict(weather)
    current = _as_dict(weather_data.get("current"))
    hourly = _as_dict(weather_data.get("hourly"))
    current_time = _parse_open_meteo_time(current.get("time"))
    times = _as_list(hourly.get("time"))
    probabilities = _as_list(hourly.get("precipitation_probability"))
    if current_time is None or not times or not probabilities:
        return None

    interval_limit = timedelta(hours=hours + 1)
    values: list[float] = []
    for time_text, probability in zip(times, probabilities):
        hour_time = _parse_open_meteo_time(time_text)
        probability_value = _coerce_number(probability)
        if hour_time is None or probability_value is None or not 0 <= probability_value <= 100:
            continue
        try:
            # Open-Meteo timestamps mark the END of the precipitation hour.
            # Compare offsets to avoid overflowing extreme response dates.
            in_window = timedelta(0) < hour_time - current_time < interval_limit
        except TypeError:
            in_window = False
        if in_window:
            values.append(probability_value)

    if not values:
        return None
    return round(max(values))


def format_city(place: object) -> str:
    place_data = _as_dict(place)
    city = _clean_text(place_data.get("name")) or "-"
    country = _clean_text(place_data.get("country"))
    # Finnish villages can share their name and region but belong to different municipalities.
    keys = ("admin3", "admin1", "country") if country.casefold() in {"suomi", "finland"} else ("admin1", "country")
    for key in keys:
        region = _clean_text(place_data.get(key))
        if region and region.casefold() != city.casefold():
            return f"{city}, {region}"
    return city


def _get_windows_user_shell_folder(value_name: str) -> Path | None:
    if os.name != "nt":
        return None

    try:
        import winreg

        key_path = r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as key:
            folder_value, _value_type = winreg.QueryValueEx(key, value_name)
    except (ImportError, OSError):
        return None

    if not isinstance(folder_value, str) or not folder_value.strip():
        return None
    folder_path = Path(os.path.expandvars(folder_value.strip()))
    return folder_path if folder_path.is_absolute() else None


def get_startup_shortcut_path(name: str = STARTUP_SHORTCUT_NAME) -> Path:
    startup_dir = _get_windows_user_shell_folder("Startup")
    if startup_dir is not None:
        return startup_dir / name

    appdata = os.environ.get("APPDATA")
    if not appdata:
        raise OSError("APPDATA-ympäristömuuttuja puuttuu.")
    startup_dir = Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
    return startup_dir / name


def get_desktop_shortcut_path(name: str = DESKTOP_SHORTCUT_NAME) -> Path:
    desktop_dir = _get_windows_user_shell_folder("Desktop")
    if desktop_dir is not None:
        return desktop_dir / name

    userprofile = os.environ.get("USERPROFILE")
    if not userprofile:
        raise OSError("USERPROFILE-ympäristömuuttuja puuttuu.")
    return Path(userprofile) / "Desktop" / name


def get_startup_shortcut_paths() -> list[Path]:
    primary = get_startup_shortcut_path()
    legacy_paths = [primary.with_name(name) for name in LEGACY_STARTUP_SHORTCUT_NAMES]
    return list(dict.fromkeys([primary, *legacy_paths]))


def is_startup_enabled() -> bool:
    return any(
        _shortcut_belongs_to_current_installation(_read_windows_shortcut(path))
        for path in get_startup_shortcut_paths() if path.is_file()
    )


def _hidden_subprocess_kwargs() -> dict:
    if os.name != "nt":
        return {}

    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startupinfo.wShowWindow = 0
    return {
        "startupinfo": startupinfo,
        "creationflags": subprocess.CREATE_NO_WINDOW,
    }


def _is_supported_pythonw(path: Path) -> bool:
    if not path.is_file():
        return False

    try:
        result = subprocess.run(
            [
                str(path),
                "-c",
                "import sys, tkinter; raise SystemExit(sys.version_info < (3, 10))",
            ],
            check=False,
            timeout=5,
            **_hidden_subprocess_kwargs(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def _resolve_pythonw_executable() -> Path | None:
    current_python = Path(sys.executable).resolve()
    sibling_pythonw = current_python.with_name("pythonw.exe")
    if sibling_pythonw.is_file():
        return sibling_pythonw

    candidate = shutil.which("pythonw")
    if candidate:
        candidate_path = Path(candidate)
        if _is_supported_pythonw(candidate_path):
            return candidate_path

    local_appdata = os.environ.get("LOCALAPPDATA")
    if local_appdata:
        python_root = Path(local_appdata) / "Programs" / "Python"

        def version_key(path: Path) -> tuple[int, int]:
            suffix = path.name.removeprefix("Python")
            if not suffix.isdigit() or len(suffix) < 2:
                return (-1, -1)
            return (int(suffix[0]), int(suffix[1:]))

        for install_dir in sorted(python_root.glob("Python*"), key=version_key, reverse=True):
            if version_key(install_dir) < (3, 10):
                continue
            path = install_dir / "pythonw.exe"
            if _is_supported_pythonw(path):
                return path

    return None


def _resolve_wscript_executable() -> Path | None:
    if os.name != "nt":
        return None

    windows_root = os.environ.get("WINDIR") or os.environ.get("SystemRoot")
    if windows_root:
        system_wscript = Path(windows_root) / "System32" / "wscript.exe"
        if system_wscript.is_file():
            return system_wscript

    candidate = shutil.which("wscript.exe") or shutil.which("wscript")
    if not candidate:
        return None
    candidate_path = Path(candidate)
    return candidate_path if candidate_path.is_file() else None


def _resolve_shortcut_target() -> tuple[str, str, str, str]:
    if IS_FROZEN:
        target_path = str(APP_EXECUTABLE_PATH)
        arguments = ""
        working_dir = str(APP_EXECUTABLE_PATH.parent)
        icon_source = APP_ICON_PATH if APP_ICON_PATH.exists() else APP_EXECUTABLE_PATH
    else:
        launcher_path = (PROJECT_DIR / "start_weather_app.vbs").resolve()
        wscript_path = _resolve_wscript_executable() if launcher_path.is_file() else None
        if wscript_path is not None:
            target_path = str(wscript_path)
            arguments = subprocess.list2cmdline([str(launcher_path)])
            icon_fallback = wscript_path
        else:
            pythonw_path = _resolve_pythonw_executable()
            if pythonw_path is None:
                raise FileNotFoundError(
                    "Sopivaa Windows-käynnistintä ei löytynyt. Asenna Python 3.10 tai uudempi."
                )
            target_path = str(pythonw_path)
            arguments = subprocess.list2cmdline([str((PROJECT_DIR / "main.py").resolve())])
            icon_fallback = pythonw_path
        working_dir = str(PROJECT_DIR)
        icon_source = APP_ICON_PATH if APP_ICON_PATH.exists() else icon_fallback

    return target_path, arguments, working_dir, str(icon_source)


def create_windows_shortcut(shortcut_path: Path) -> None:
    shortcut_path.parent.mkdir(parents=True, exist_ok=True)
    # Keep the working shortcut intact until its replacement has been written.
    with tempfile.TemporaryDirectory(prefix=f".{APP_SLUG}-", dir=shortcut_path.parent) as directory:
        staged_path = Path(directory) / shortcut_path.name
        _write_windows_shortcut(staged_path)
        os.replace(staged_path, shortcut_path)


def _run_shortcut_script(script: str, *, shortcut_data: dict[str, str] | None = None) -> str:
    shell_path = shutil.which("powershell") or shutil.which("pwsh")
    if not shell_path:
        raise OSError("PowerShelliä ei löytynyt pikakuvakkeen käsittelyyn.")

    # Let the chosen PowerShell edition discover its own built-in modules.
    environment = {key: value for key, value in os.environ.items() if key.upper() != "PSMODULEPATH"}
    if shortcut_data is not None:
        # Keep paths and arguments out of PowerShell's command parser.
        environment["WEATHERREPORT_SHORTCUT_DATA"] = json.dumps(shortcut_data)
        script = (
            "$ErrorActionPreference = 'Stop'; "
            "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
            "$data = ConvertFrom-Json -InputObject $env:WEATHERREPORT_SHORTCUT_DATA; "
            "$shell = New-Object -ComObject WScript.Shell; "
            "$link = $shell.CreateShortcut($data.Path); "
            + script
        )
    try:
        result = subprocess.run(
            [shell_path, "-NoProfile", "-NonInteractive", "-Sta", "-Command", script],
            check=True,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            env=environment,
            **_hidden_subprocess_kwargs(),
        )
    except subprocess.CalledProcessError as error:
        details = (error.stderr or error.stdout or "").strip()
        raise OSError(f"Pikakuvakkeen käsittely epäonnistui: {details or error}") from error
    except subprocess.TimeoutExpired as error:
        raise OSError("Pikakuvakkeen käsittely aikakatkaistiin.") from error
    return result.stdout


def _write_windows_shortcut(shortcut_path: Path) -> None:
    if IS_FROZEN and not APP_EXECUTABLE_PATH.exists():
        raise FileNotFoundError(f"Käynnistyskohdetta ei löytynyt: {APP_EXECUTABLE_PATH.name}")

    target_path, arguments, working_dir, icon_path = _resolve_shortcut_target()

    _run_shortcut_script(
        "$link.TargetPath = $data.Target; "
        "$link.Arguments = $data.Arguments; "
        "$link.WorkingDirectory = $data.WorkingDirectory; "
        "$link.IconLocation = $data.IconLocation; "
        "$link.Save()",
        shortcut_data={
            "Path": str(shortcut_path),
            "Target": target_path,
            "Arguments": arguments,
            "WorkingDirectory": working_dir,
            "IconLocation": icon_path,
        },
    )

    if not shortcut_path.is_file():
        raise OSError("Pikakuvaketiedostoa ei syntynyt.")


def _read_windows_shortcut(shortcut_path: Path) -> dict:
    script = (
        "@{Target=$link.TargetPath; Arguments=$link.Arguments; "
        "WorkingDirectory=$link.WorkingDirectory; IconLocation=$link.IconLocation} | ConvertTo-Json -Compress"
    )
    try:
        result = json.loads(_run_shortcut_script(script, shortcut_data={"Path": str(shortcut_path)}))
    except (ValueError, TypeError) as error:
        raise OSError("Pikakuvakkeen kohdetta ei voitu lukea.") from error
    fields = ("Target", "Arguments", "WorkingDirectory", "IconLocation")
    if not isinstance(result, dict) or not all(isinstance(result.get(key), str) for key in fields):
        raise OSError("Pikakuvakkeen kohdetta ei voitu lukea.")
    return result


def _shortcut_belongs_to_current_installation(shortcut: dict) -> bool:
    target = ntpath.normcase(shortcut["Target"])
    arguments = ntpath.normcase(shortcut["Arguments"].strip())
    if IS_FROZEN:
        return target == ntpath.normcase(str(APP_EXECUTABLE_PATH)) and not arguments
    scripts = [PROJECT_DIR / name for name in ("main.py", "start_weather_app.vbs", "start_weather_app.bat")]
    if not arguments and target in {ntpath.normcase(str(path)) for path in scripts}:
        return True
    if ntpath.basename(target) not in {"python.exe", "pythonw.exe", "wscript.exe", "cscript.exe"}:
        return False
    # Only recognize the single-script launch formats created by this app.
    # Unknown formats and other installations must never be rewritten silently.
    return arguments in {
        ntpath.normcase(value)
        for path in scripts
        for value in (str(path), f'"{path}"')
    }


def repair_startup_shortcut() -> bool:
    with STARTUP_SHORTCUT_LOCK:
        paths = [path for path in get_startup_shortcut_paths() if path.is_file()]
        if not paths:
            return False
        shortcuts = [_read_windows_shortcut(path) for path in paths]
        ownership = [_shortcut_belongs_to_current_installation(shortcut) for shortcut in shortcuts]
        if not all(ownership):
            return any(ownership)
        if paths == [get_startup_shortcut_path()]:
            target, arguments, directory, icon = _resolve_shortcut_target()
            shortcut = shortcuts[0]
            expected = {"Target": target, "Arguments": arguments, "WorkingDirectory": directory}
            if (
                all(ntpath.normcase(shortcut[key]) == ntpath.normcase(value) for key, value in expected.items())
                and ntpath.normcase(shortcut["IconLocation"]) in {ntpath.normcase(icon), ntpath.normcase(icon + ",0")}
            ):
                return True
        set_startup_enabled(True)
        return True


def set_startup_enabled(enabled: bool) -> None:
    with STARTUP_SHORTCUT_LOCK:
        shortcut_path, *legacy_paths = get_startup_shortcut_paths()
        owned = []
        for path in (shortcut_path, *legacy_paths):
            if path.is_file():
                if _shortcut_belongs_to_current_installation(_read_windows_shortcut(path)):
                    owned.append(path)
                elif enabled:
                    raise OSError(
                        "Käynnistyslinkki kuuluu toiselle asennukselle tai sitä on mukautettu. "
                        "Poista automaattikäynnistys ensin toisesta asennuksesta "
                        f"tai siirrä mukautettu linkki pois Käynnistys-kansiosta: {path.name}"
                    )
        if enabled:
            create_windows_shortcut(shortcut_path)
        for path in owned:
            if not enabled or path != shortcut_path:
                path.unlink()


def create_desktop_shortcut() -> Path:
    shortcut_path = get_desktop_shortcut_path()
    create_windows_shortcut(shortcut_path)
    return shortcut_path


def _find_git_executable() -> str | None:
    executable = shutil.which("git")
    if executable or os.name != "nt":
        return executable

    # Explorer can still be using its old PATH after Git for Windows is installed.
    for variable, relative_path in (
        ("ProgramW6432", "Git/cmd/git.exe"),
        ("ProgramFiles", "Git/cmd/git.exe"),
        ("LOCALAPPDATA", "Programs/Git/cmd/git.exe"),
    ):
        location = Path(os.environ.get(variable, ""))
        candidate = location / relative_path
        if location.is_absolute() and candidate.is_file():
            return str(candidate)
    return None


def _run_git_command(args: list[str], timeout: int = 30) -> subprocess.CompletedProcess:
    git_path = _find_git_executable()
    if not git_path:
        raise FileNotFoundError("Gitiä ei löytynyt. Asenna Git for Windows tai lisää Git PATHiin.")

    # A launcher or Git hook can carry another repository's local context.
    environment = {
        key: value for key, value in os.environ.items()
        if key not in GIT_REPOSITORY_ENV_VARS and not key.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))
    }
    environment.update(GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="Never")
    return subprocess.run(
        [git_path, "-C", str(PROJECT_DIR), *args],
        check=False,
        capture_output=True,
        env=environment,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        **_hidden_subprocess_kwargs(),
    )


def _git_output(args: list[str], timeout: int = 30) -> str:
    try:
        result = _run_git_command(args, timeout=timeout)
    except subprocess.TimeoutExpired as error:
        raise RuntimeError(f"Git-komento aikakatkaistiin: git {' '.join(args)}") from error
    if result.returncode != 0:
        details = (result.stderr or result.stdout or "").strip()
        raise RuntimeError(details or f"git {' '.join(args)} epäonnistui.")
    return result.stdout.strip()


@dataclass(frozen=True)
class SourceVersion:
    commit: str
    committed_at: datetime

    def __str__(self) -> str:
        return f"{self.committed_at:%d.%m.%Y} · {self.commit[:7]}"


def _read_source_version() -> SourceVersion | None:
    if IS_FROZEN or not (PROJECT_DIR / ".git").exists():
        return None
    try:
        commit, timestamp = _git_output(
            ["show", "-s", "--no-show-signature", "--format=%H%x09%ct", "HEAD"], timeout=2,
        ).split("\t", 1)
        # Git can spell UTC as "Z", which fromisoformat did not accept in 3.10.
        committed_at = datetime.fromtimestamp(int(timestamp), timezone.utc).astimezone()
    except (OSError, RuntimeError, ValueError, OverflowError):
        return None
    return SourceVersion(commit, committed_at)


def _fetch_update_branch(timeout: int = 60) -> None:
    # Limit this fetch to the tracking ref, regardless of a custom refmap.
    refspec = f"+refs/heads/{UPDATE_BRANCH}:{UPDATE_REMOTE_REF}"
    _git_output(["fetch", "--refmap=", "--no-tags", "--no-prune", UPDATE_REMOTE, refspec], timeout=timeout)


def check_github_update_status(running_commit: str | None = None) -> dict:
    if IS_FROZEN:
        return {"state": "unsupported", "message": "Automaattinen Git-päivitys toimii lähdekoodiasennuksessa."}

    if not (PROJECT_DIR / ".git").exists():
        return {"state": "unsupported", "message": "Sovelluskansio ei ole Git-repositorio."}

    try:
        inside_worktree = _run_git_command(["rev-parse", "--is-inside-work-tree"])
    except subprocess.TimeoutExpired as error:
        raise RuntimeError("Git-repositorion tarkistus aikakatkaistiin.") from error
    if inside_worktree.returncode != 0:
        details = (inside_worktree.stderr or inside_worktree.stdout or "").strip()
        raise RuntimeError(details or "Git-repositorion tarkistus epäonnistui.")
    if inside_worktree.stdout.strip().lower() != "true":
        return {"state": "unsupported", "message": "Sovelluskansio ei ole Git-repositorio."}

    current_branch = _git_output(["branch", "--show-current"])
    if current_branch != UPDATE_BRANCH:
        branch_label = current_branch or "detached HEAD"
        return {
            "state": "unsupported",
            "message": (
                "Automaattinen Git-päivitys on sallittu vain "
                f"{UPDATE_BRANCH}-branchissa. Nykyinen branch: {branch_label}."
            ),
        }

    dirty = bool(_git_output(["status", "--porcelain", "--untracked-files=normal"]))

    # A committed update already on disk needs only a restart, even if there
    # are other local edits. Do not offer a restart for uncommitted edits alone.
    if _runtime_file_signature() != RUNTIME_FILE_SIGNATURE_AT_START and (
        not dirty or (running_commit and _git_output(["rev-parse", "HEAD"]) != running_commit)
    ):
        return {
            "state": "restart_available",
            "message": (
                "Paikallinen sovellusversio on jo päivittynyt. "
                "Käynnistä sovellus uudelleen, jotta muutos tulee käyttöön."
            ),
        }

    try:
        _fetch_update_branch()
        local_sha = _git_output(["rev-parse", "HEAD"])
        remote_sha = _git_output(["rev-parse", UPDATE_REMOTE_REF])
    except (OSError, RuntimeError):
        if not dirty:
            raise
        return {
            "state": "dirty",
            "message": "GitHubin versiota ei voitu tarkistaa. Paikalliset muutokset ovat tallessa.",
        }
    if local_sha == remote_sha:
        return {
            "state": "current",
            "message": f"Levylle ladattu lähdekoodi on ajan tasalla. Git-versio: {local_sha[:7]}.",
        }
    if dirty:
        return {
            "state": "dirty",
            "message": "GitHubin versio eroaa paikallisesta. Päivitystä ei asennettu paikallisten muutosten vuoksi.",
        }

    try:
        ancestor = _run_git_command(["merge-base", "--is-ancestor", local_sha, remote_sha])
        if ancestor.returncode == 0:
            return {"state": "available", "local": local_sha, "remote": remote_sha}
        if ancestor.returncode == 1:
            ancestor = _run_git_command(["merge-base", "--is-ancestor", remote_sha, local_sha])
            if ancestor.returncode == 0:
                return {
                    "state": "ahead",
                    "message": f"Paikallinen versio {local_sha[:7]} sisältää GitHubin version ja uudempia committeja.",
                }
    except subprocess.TimeoutExpired as error:
        raise RuntimeError("Git-versioiden vertailu aikakatkaistiin.") from error
    if ancestor.returncode == 1:
        return {
            "state": "diverged",
            "message": "Paikallinen ja GitHubin versio ovat eronneet; automaattinen päivitys ohitetaan.",
        }

    details = (ancestor.stderr or ancestor.stdout or "").strip()
    raise RuntimeError(details or "Git-versioiden vertailu epäonnistui.")


def _require_clean_update_branch() -> None:
    current_branch = _git_output(["branch", "--show-current"])
    if current_branch != UPDATE_BRANCH:
        branch_label = current_branch or "detached HEAD"
        raise RuntimeError(
            "Automaattinen Git-päivitys voidaan tehdä vain "
            f"{UPDATE_BRANCH}-branchissa. Nykyinen branch: {branch_label}."
        )

    if _git_output(["status", "--porcelain", "--untracked-files=normal"]):
        raise RuntimeError("Paikallisia muutoksia on auki, päivitystä ei tehdä automaattisesti.")


def apply_github_update(expected_revisions: tuple[str, str] | None = None) -> None:
    _require_clean_update_branch()
    _fetch_update_branch(timeout=120)
    remote_sha = _git_output(["rev-parse", UPDATE_REMOTE_REF])
    # A user may have switched branches or started editing during the fetch.
    _require_clean_update_branch()
    if expected_revisions is not None:
        local_sha = _git_output(["rev-parse", "HEAD"])
        if (local_sha, remote_sha) != expected_revisions:
            raise RuntimeError("Paikallinen tai GitHubin versio vaihtui tarkistuksen jälkeen. Tarkista päivitys uudelleen.")
    # Git normally overwrites ignored filenames that become tracked upstream.
    _git_output(["merge", "--ff-only", "--no-overwrite-ignore", "--no-autostash", remote_sha], timeout=120)


def restart_application() -> subprocess.Popen:
    if IS_FROZEN:
        args = [str(APP_EXECUTABLE_PATH)]
    else:
        # Reuse the working environment, including virtualenv-installed dependencies.
        executable = Path(sys.executable)
        pythonw = executable.with_name("pythonw.exe")
        if os.name == "nt" and pythonw.is_file():
            executable = pythonw
        args = [str(executable), str(PROJECT_DIR / "main.py")]

    return subprocess.Popen(  # noqa: S603
        args,
        cwd=str(APP_WORKING_DIR),
        close_fds=True,
        **_hidden_subprocess_kwargs(),
    )


class WeatherWidget(tk.Tk):
    _tray_icon_key: str | None = None
    _weather_stale = False

    def __init__(self, *, source_version: SourceVersion | None = None) -> None:
        register_app_fonts()
        super().__init__()
        self._running_commit = source_version.commit if source_version else None
        self._footer_text = FOOTER_TEXT if IS_FROZEN else (
            f"{FOOTER_CREDITS} • Lähde: {source_version or 'versio tuntematon'}"
        )
        # Tk scales point-sized fonts automatically; our canvas and image sizes
        # use logical pixels at 96 DPI and must follow the same display scale.
        self.ui_scale = max(1.0, round(float(self.tk.call("tk", "scaling")) / (96 / 72), 2))

        self.settings = load_settings()
        self.unit_symbol = "C" if self.settings.get("temperature_unit") == "celsius" else "F"
        self.city_var = tk.StringVar(value=self.settings.get("city", DEFAULT_CITY))
        self.detail_city_var = tk.StringVar(value=self.city_var.get())
        self.city_label_text = self.city_var.get()
        self.status_var = tk.StringVar(value="Päivitetään säätä...")
        self.clock_var = tk.StringVar(value="--")
        self.city_label_font = tkfont.Font(self, font=(TEXT_FONT, 18, "bold"))
        self.stats_font = tkfont.Font(self, font=(TEXT_FONT, 11))
        self.startup_change_in_progress = False
        self._startup_enabled = False
        self.desktop_shortcut_in_progress = False
        self._settings_save_pending = False
        self.popup_theme_id = self._resolve_popup_theme_id(self.settings.get("popup_theme"))
        self.fetch_in_progress = False
        self.weather_failure_count = 0
        self.weather_error_notified = False
        self._service_backoff = ServiceBackoff()
        self.pending_city_search: str | None = None
        self.pending_city_place: dict | None = None
        self.update_check_in_progress = False
        self.update_check_manual = False
        self._is_destroying = False
        self._ui_thread_id = threading.get_ident()
        self._ui_callbacks: queue.SimpleQueue[Callable[[], None]] = queue.SimpleQueue()
        self.refresh_job: str | None = None
        self.clock_job: str | None = None
        self.bootstrap_job: str | None = None
        self.update_job: str | None = None
        self.restart_job: str | None = None
        self.ui_poll_job: str | None = None
        self.position_job: str | None = None
        self.startup_job: str | None = None
        self.popup: tk.Toplevel | None = None
        self.forecast_cards: list[dict] = []
        self.latest_place: dict | None = self.settings.get("place")
        self.refresh_target = (self.city_var.get(), self.latest_place)
        self.latest_weather: dict | None = None
        self.last_weather_update: datetime | None = None
        self.tray_icon = None
        self.popup_bg_photo = None
        self.weather_icon_photo_cache: dict[tuple[str, int, int], tk.PhotoImage] = {}
        self.rain_mm_umbrella_icon_photo = build_metric_icon_photo("umbrella", self._px(14), self._px(14))
        self.rain_prob_drop_icon_photo = build_metric_icon_photo("drop", self._px(12), self._px(14))
        self.humidity_fog_icon_photo = build_metric_icon_photo("fog", self._px(16), self._px(14))
        self.wind_swirl_icon_photo = build_metric_icon_photo("wind", self._px(18), self._px(14))
        self.sunrise_sun_icon_photo = self._weather_icon_photo("sun", SUN_EVENT_ICON_SIZE, SUN_EVENT_ICON_SIZE)
        self.sunset_moon_icon_photo = self._weather_icon_photo("moon", SUN_EVENT_ICON_SIZE, SUN_EVENT_ICON_SIZE)
        self.popup_bg_size: tuple[int, int, str] | None = None

        self.title(APP_NAME)
        self.configure(bg=DARK_BG)
        self._icon_image: tk.PhotoImage | None = None
        self._apply_app_icon()
        self.overrideredirect(True)
        self.wm_attributes("-topmost", True)

        self.withdraw()
        self._build_widget_ui()
        self._build_popup()
        self._init_tray_icon()

        self.bind("<Escape>", self._handle_escape)
        self.position_job = self.after(200, self._position_widget)
        self.ui_poll_job = self.after(50, self._drain_ui_callbacks)
        self.bootstrap_job = self.after(700, self.refresh_weather)
        if not IS_FROZEN:
            self.update_job = self.after(UPDATE_CHECK_DELAY_MS, self.check_for_app_update)
        self.startup_job = self.after(1500, self._refresh_startup_shortcut_if_enabled)

    def _px(self, value: float) -> int:
        return round(value * vars(self).get("ui_scale", 1.0))

    def _persist_settings(self) -> None:
        was_pending = self._settings_save_pending
        self._settings_save_pending = not save_settings(self.settings)
        if self._settings_save_pending and not was_pending:
            messagebox.showwarning(
                APP_NAME,
                "Asetusten tallennus epäonnistui. Muutokset ovat käytössä tässä istunnossa, "
                "mutta voivat kadota uudelleenkäynnistyksessä. Tallennusta yritetään uudelleen "
                "seuraavan onnistuneen sääpäivityksen yhteydessä.\n\n"
                f"Asetustiedosto: {SETTINGS_PATH}",
            )

    def report_callback_exception(self, exc, value, traceback) -> None:
        LOGGER.error("Unhandled UI callback", exc_info=(exc, value, traceback))
        if sys.stderr is not None:
            super().report_callback_exception(exc, value, traceback)

    def _apply_app_icon(self) -> None:
        if APP_LOGO_PATH.exists():
            try:
                self._icon_image = tk.PhotoImage(file=str(APP_LOGO_PATH))
                self.iconphoto(True, self._icon_image)
            except tk.TclError:
                self._icon_image = None

        if APP_ICON_PATH.exists():
            try:
                self.iconbitmap(str(APP_ICON_PATH))
            except tk.TclError:
                pass

    def _weather_icon_photo(self, icon_key: str, width: int, height: int):
        normalized = _normalize_weather_icon_key(icon_key)
        width, height = self._px(width), self._px(height)
        cache_key = (normalized, width, height)
        cached = self.weather_icon_photo_cache.get(cache_key)
        if cached is not None:
            return cached

        photo = build_weather_icon_photo(normalized, width, height)
        if photo is not None:
            self.weather_icon_photo_cache[cache_key] = photo
        return photo

    def _configure_weather_label(
        self,
        label: tk.Label,
        icon_key: str,
        width: int,
        height: int,
        fallback_symbol: str,
        accent: str,
    ) -> None:
        photo = self._weather_icon_photo(icon_key, width, height)
        if photo is not None:
            label.config(image=photo, text="", width=self._px(width), height=self._px(height))
            return

        label.config(image="", text=fallback_symbol, width=0, height=0, fg=accent)

    def _configure_canvas_weather_icon(
        self,
        item_id: int,
        icon_key: str,
        width: int,
        height: int,
    ) -> None:
        photo = self._weather_icon_photo(icon_key, width, height)
        if photo is not None:
            self.popup_bg_canvas.itemconfigure(item_id, image=photo, state="normal")
            return
        self.popup_bg_canvas.itemconfigure(item_id, state="hidden")

    def _init_tray_icon(self) -> None:
        if pystray is None or Image is None:
            self.status_var.set("Tray-tuki puuttuu (pystray/pillow).")
            self.deiconify()
            return

        menu_items = [
            pystray.MenuItem(
                "Näytä/piilota viikkonäkymä",
                lambda _icon, _item: self._call_on_ui_thread(self.toggle_popup),
                default=True,
            ),
            pystray.MenuItem(
                "Päivitä sää",
                lambda _icon, _item: self._call_on_ui_thread(self.refresh_weather),
            ),
            pystray.MenuItem(
                "Käynnistä tietokoneen käynnistyessä",
                lambda _icon, _item: self._call_on_ui_thread(self._toggle_startup_from_tray),
                checked=lambda _item: self._startup_enabled,
            ),
            pystray.MenuItem(
                "Luo pikakuvake työpöydälle",
                lambda _icon, _item: self._call_on_ui_thread(self._create_desktop_shortcut_from_tray),
            ),
            pystray.MenuItem(
                "Näytä kuvakerivissä",
                lambda _icon, _item: self._call_on_ui_thread(self._open_taskbar_icon_settings),
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(
                "Lopeta",
                lambda _icon, _item: self._call_on_ui_thread(self.destroy),
            ),
        ]
        if not IS_FROZEN:
            menu_items.insert(
                2,
                pystray.MenuItem(
                    "Tarkista sovelluspäivitys",
                    lambda _icon, _item: self._call_on_ui_thread(
                        lambda: self.check_for_app_update(manual=True)
                    ),
                ),
            )
        menu = pystray.Menu(*menu_items)

        tray_image = build_weather_tray_icon("cloud")
        if tray_image is None:
            self.status_var.set("Tray-kuvaketta ei voitu luoda.")
            self.deiconify()
            return

        try:
            self.tray_icon = pystray.Icon(APP_SLUG, tray_image, APP_NAME, menu)
            self._tray_icon_key = "cloud"
            if os.name == "nt":
                tray = self.tray_icon
                self._start_background_worker(lambda: self._run_windows_tray(tray))
            else:
                self.tray_icon.run_detached()
        except Exception as error:  # noqa: BLE001
            LOGGER.exception("Tray icon startup failed; using fallback window")
            self._show_tray_fallback(str(error))

    def _run_windows_tray(self, tray) -> None:
        # Windows supports Icon.run off the main thread. Running it in our
        # daemon worker also makes its setup thread a daemon if it never wakes.
        def report_failure(error: str) -> None:
            self._call_on_ui_thread(lambda: self._show_tray_fallback(error, tray=tray))

        def setup(icon) -> None:
            try:
                if self._is_destroying or self.tray_icon is not icon:
                    icon.stop()
                else:
                    icon.visible = True
            except Exception as error:  # noqa: BLE001
                LOGGER.exception("Could not display the tray icon")
                report_failure(str(error))

        try:
            tray.run(setup=setup)
        except Exception as error:  # noqa: BLE001
            LOGGER.exception("Windows tray loop failed")
            report_failure(str(error))
        else:
            report_failure("Ilmaisinalueen kuvake sulkeutui.")

    def _show_tray_fallback(self, error: str, *, tray=None) -> None:
        if tray is not None and self.tray_icon is not tray:
            return
        self._stop_tray_icon()
        self.status_var.set(f"Ilmaisinalueen kuvake ei ole käytettävissä: {error}")
        self.deiconify()
        if tray is not None:
            self._position_widget()

    def _stop_tray_icon(self) -> None:
        tray = self.tray_icon
        self.tray_icon = None
        self._tray_icon_key = None
        if tray is not None:
            try:
                tray.stop()
            except Exception:  # noqa: BLE001
                LOGGER.exception("Tray icon shutdown failed")

    def _toggle_startup_from_tray(self) -> None:
        if self.startup_change_in_progress:
            return
        desired_state = not self._startup_enabled
        self.startup_change_in_progress = True
        self.status_var.set("Päivitetään käynnistysasetusta...")

        def worker() -> None:
            with STARTUP_SHORTCUT_LOCK:
                enabled = None
                error_text = None
                try:
                    enabled = is_startup_enabled()
                    if enabled != desired_state:
                        set_startup_enabled(desired_state)
                        enabled = desired_state
                except Exception as error:  # noqa: BLE001
                    error_text = str(error)
                self._call_on_ui_thread(lambda: self._finish_startup_change(error_text, enabled))

        self._start_background_worker(worker, on_error=self._finish_startup_change)

    def _update_startup_menu(self, enabled: bool | None) -> None:
        if enabled is not None:
            self._startup_enabled = enabled
        if self.tray_icon:
            try:
                self.tray_icon.update_menu()
            except Exception:  # noqa: BLE001
                self.report_callback_exception(*sys.exc_info())

    def _finish_startup_change(self, error_text: str | None, enabled: bool | None = None) -> None:
        self.startup_change_in_progress = False
        self._update_startup_menu(enabled)
        if error_text:
            message = f"Käynnistysasetuksen päivitys epäonnistui: {error_text}"
            self.status_var.set(message)
            messagebox.showerror(APP_NAME, message)
        elif enabled:
            self.status_var.set("Automaattinen käynnistys päällä. Toteutus on kevyt Startup-pikakuvake.")
        else:
            self.status_var.set("Automaattinen käynnistys poistettu käytöstä.")

    def _create_desktop_shortcut_from_tray(self) -> None:
        if self.desktop_shortcut_in_progress:
            return
        self.desktop_shortcut_in_progress = True
        self.status_var.set("Luodaan työpöydän pikakuvaketta...")

        def worker() -> None:
            shortcut_path = None
            error_text = None
            try:
                shortcut_path = create_desktop_shortcut()
            except Exception as error:  # noqa: BLE001
                error_text = str(error)
            self._call_on_ui_thread(lambda: self._finish_desktop_shortcut(shortcut_path, error_text))

        self._start_background_worker(worker, on_error=lambda error: self._finish_desktop_shortcut(None, error))

    def _finish_desktop_shortcut(self, shortcut_path: Path | None, error_text: str | None) -> None:
        self.desktop_shortcut_in_progress = False
        if shortcut_path is None:
            message = f"Työpöydän pikakuvakkeen luonti epäonnistui: {error_text or 'Kohdetta ei saatu.'}"
            self.status_var.set(message)
            messagebox.showerror(APP_NAME, message)
            return

        self.status_var.set(f"Pikakuvake luotu: {shortcut_path.name}")
        messagebox.showinfo(APP_NAME, f"Pikakuvake luotiin työpöydälle: {shortcut_path.name}")

    def _open_taskbar_icon_settings(self) -> None:
        if os.name != "nt":
            self.status_var.set("Kuvakerivin näkyvyys säädetään käyttöjärjestelmän asetuksista.")
            return

        try:
            os.startfile(WINDOWS_TASKBAR_SETTINGS_URI)  # type: ignore[attr-defined] # noqa: S606
        except OSError:
            messagebox.showerror(APP_NAME, "Tehtäväpalkin asetusten avaaminen epäonnistui.")
            return

        self.status_var.set("Asetuksissa: Muut ilmaisinalueen kuvakkeet -> Weather Report päälle.")

    def _refresh_startup_shortcut_if_enabled(self) -> None:
        self._cancel_job("startup_job")

        def report_error(error: str) -> None:
            self.status_var.set(f"Startup-pikakuvakkeen korjaus epäonnistui: {error}")

        def worker() -> None:
            try:
                with STARTUP_SHORTCUT_LOCK:
                    enabled = repair_startup_shortcut()
                    self._call_on_ui_thread(lambda: self._update_startup_menu(enabled))
            except Exception as error:  # noqa: BLE001
                LOGGER.exception("Automatic startup shortcut repair failed")
                self._call_on_ui_thread(lambda error=str(error): report_error(error))

        self._start_background_worker(worker, on_error=report_error)

    def check_for_app_update(self, manual: bool = False) -> None:
        self._cancel_job("update_job")

        if self.update_check_in_progress:
            if manual:
                self.update_check_manual = True
                self.status_var.set("Sovelluspäivityksen tarkistus on jo käynnissä.")
            return

        self.update_check_in_progress = True
        self.update_check_manual = manual
        if manual:
            self.status_var.set("Tarkistetaan sovelluspäivitystä GitHubista...")

        def worker() -> None:
            try:
                status = check_github_update_status(self._running_commit)
            except Exception as error:  # noqa: BLE001
                status = {"state": "error", "message": str(error)}
            self._call_on_ui_thread(
                lambda status=status, manual=manual: self._handle_update_check_result(status, manual)
            )

        self._start_background_worker(
            worker,
            on_error=lambda error: self._handle_update_check_result({"state": "error", "message": error}, manual),
        )

    def _handle_update_check_result(self, status: dict, manual: bool) -> None:
        manual = manual or self.update_check_manual
        self.update_check_manual = False
        state = status.get("state")

        if state == "available":
            remote_sha = status["remote"]
            should_update = messagebox.askyesno(
                APP_NAME,
                f"GitHubissa on uudempi versio ({remote_sha[:7]}). "
                "Päivitetäänkö sovellus nyt ja käynnistetäänkö se uudelleen?",
            )
            if self._is_destroying:
                return
            if should_update:
                self._apply_app_update((status["local"], remote_sha))
            else:
                self.status_var.set("Sovelluspäivitys ohitettiin.")
                self.update_check_in_progress = False
            return

        if state == "restart_available":
            should_restart = messagebox.askyesno(
                APP_NAME,
                "Sovelluksen tiedostot ovat jo päivittyneet levylle. "
                "Käynnistetäänkö sovellus uudelleen nyt?",
            )
            if self._is_destroying:
                return
            if should_restart:
                self._finish_app_update(None)
            else:
                self.status_var.set("Sovelluksen uudelleenkäynnistys ohitettiin.")
                self.update_check_in_progress = False
            return

        message = status.get("message", "Sovelluspäivitystä ei voitu tarkistaa.")
        if manual or state not in {"current"}:
            self.status_var.set(message)
        if manual:
            if state == "error":
                messagebox.showerror(APP_NAME, message)
            else:
                messagebox.showinfo(APP_NAME, message)
        self.update_check_in_progress = False

    def _apply_app_update(self, revisions: tuple[str, str]) -> None:
        self.update_check_in_progress = True
        self.status_var.set("Päivitetään sovellusta GitHubista...")

        def worker() -> None:
            error_text = None
            try:
                apply_github_update(revisions)
            except Exception as error:  # noqa: BLE001
                error_text = str(error)
            self._call_on_ui_thread(lambda error_text=error_text: self._finish_app_update(error_text))

        self._start_background_worker(worker, on_error=self._finish_app_update)

    def _finish_app_update(self, error_text: str | None) -> None:
        if error_text:
            self.status_var.set(f"Sovelluspäivitys epäonnistui: {error_text}")
            messagebox.showerror(APP_NAME, f"Sovelluspäivitys epäonnistui: {error_text}")
            self.update_check_in_progress = False
            return

        self.status_var.set("Sovellus päivitetty. Käynnistetään uudelleen...")
        try:
            process = restart_application()
        except Exception as error:  # noqa: BLE001
            messagebox.showerror(APP_NAME, f"Päivitys onnistui, mutta uudelleenkäynnistys epäonnistui: {error}")
            self.update_check_in_progress = False
            return
        self.restart_job = self.after(1500, lambda: self._check_restart_process(process))

    def _check_restart_process(self, process: subprocess.Popen) -> None:
        self.restart_job = None
        if process.poll() is not None:
            message = "Uusi sovellus sulkeutui käynnistyksessä. Nykyinen sovellus jätettiin käyttöön."
            self.status_var.set(message)
            messagebox.showerror(APP_NAME, message)
            self.update_check_in_progress = False
            return
        self.destroy()

    def _update_tray_icon(self, icon_key: str, title_text: str) -> None:
        if not self.tray_icon:
            return

        try:
            # Windows reserves one UTF-16 code unit for the tooltip terminator.
            encoded_title = title_text.encode("utf-16-le")
            if len(encoded_title) > TRAY_TOOLTIP_MAX_UTF16_UNITS * 2:
                title_text = encoded_title[: (TRAY_TOOLTIP_MAX_UTF16_UNITS - 3) * 2].decode(
                    "utf-16-le", errors="ignore"
                ) + "..."
            self.tray_icon.title = title_text
            normalized = _normalize_weather_icon_key(icon_key)
            if normalized != self._tray_icon_key:
                tray_image = build_weather_tray_icon(normalized)
                if tray_image is not None:
                    self.tray_icon.icon = tray_image
                    self._tray_icon_key = normalized
        except Exception:  # noqa: BLE001
            # The tray is secondary to the forecast and must not abort a refresh.
            self.report_callback_exception(*sys.exc_info())

    def _start_background_worker(
        self, target: Callable[[], None], *, on_error: Callable[[str], None] | None = None,
    ) -> None:
        try:
            threading.Thread(target=target, daemon=True).start()
        except RuntimeError as error:
            if on_error is None:
                raise
            on_error(f"Taustatyötä ei voitu käynnistää: {error}")

    def _call_on_ui_thread(self, callback: Callable[[], None]) -> None:
        if self._is_destroying:
            return
        if threading.get_ident() == self._ui_thread_id:
            callback()
            return
        self._ui_callbacks.put(callback)

    def _drain_ui_callbacks(self) -> None:
        self._cancel_job("ui_poll_job")
        if self._is_destroying:
            return

        # Modal dialogs run a nested Tk event loop. Keep dispatch alive while a
        # callback is waiting for one, including tray actions such as Quit.
        self.ui_poll_job = self.after(50, self._drain_ui_callbacks)
        for _ in range(100):
            try:
                callback = self._ui_callbacks.get_nowait()
            except queue.Empty:
                break
            try:
                callback()
            except Exception:  # noqa: BLE001
                self.report_callback_exception(*sys.exc_info())
            if self._is_destroying:
                break

    def _cancel_job(self, job_name: str) -> None:
        job_id = vars(self).get(job_name)
        setattr(self, job_name, None)
        if job_id is not None:
            try:
                self.after_cancel(job_id)
            except tk.TclError:
                pass

    def destroy(self) -> None:
        if self._is_destroying:
            return
        self._is_destroying = True
        if self._settings_save_pending:
            save_settings(self.settings)

        for job_name in (
            "clock_job", "refresh_job", "bootstrap_job", "update_job", "restart_job",
            "ui_poll_job", "position_job", "startup_job",
        ):
            self._cancel_job(job_name)

        self._stop_tray_icon()
        super().destroy()

    def _build_widget_ui(self) -> None:
        self.geometry(f"{self._px(322)}x{self._px(84)}")
        shell = tk.Frame(self, bg=DARK_BG, padx=self._px(8), pady=self._px(8))
        shell.pack(fill="both", expand=True)

        card = tk.Frame(
            shell,
            bg=SURFACE_BG,
            highlightthickness=1,
            highlightbackground=BORDER_COLOR,
            padx=self._px(12),
            pady=self._px(8),
            cursor="hand2",
        )
        card.pack(fill="both", expand=True)
        card.bind("<Button-1>", lambda _event: self.toggle_popup())

        left = tk.Frame(card, bg=SURFACE_BG)
        left.pack(side="left", fill="both", expand=True)
        left.bind("<Button-1>", lambda _event: self.toggle_popup())

        pill_row = tk.Frame(left, bg=SURFACE_BG)
        pill_row.pack(anchor="w")
        pill_row.bind("<Button-1>", lambda _event: self.toggle_popup())

        self.widget_icon_label = tk.Label(
            pill_row,
            text="",
            fg=ACCENT_GOLD,
            bg=SURFACE_BG,
            width=42,
            height=42,
        )
        self.widget_icon_label.pack(side="left")
        self.widget_icon_label.bind("<Button-1>", lambda _event: self.toggle_popup())

        self.widget_temp_label = tk.Label(
            pill_row,
            text="--°C",
            font=(DISPLAY_FONT, 22, "bold"),
            fg=TEXT_PRIMARY,
            bg=SURFACE_BG,
        )
        self.widget_temp_label.pack(side="left", padx=(self._px(10), 0))
        self.widget_temp_label.bind("<Button-1>", lambda _event: self.toggle_popup())

        self.widget_city_label = tk.Label(
            left,
            text=self.city_var.get(),
            font=(TEXT_FONT, 10, "bold"),
            fg=TEXT_PRIMARY,
            bg=SURFACE_BG,
        )
        self.widget_city_label.pack(anchor="w", pady=(self._px(4), 0))
        self.widget_city_label.bind("<Button-1>", lambda _event: self.toggle_popup())

        self.widget_condition_label = tk.Label(
            left,
            text="Napsauta avataksesi ennusteen",
            font=(TEXT_FONT, 9),
            fg=TEXT_MUTED,
            bg=SURFACE_BG,
        )
        self.widget_condition_label.pack(anchor="w", pady=(self._px(2), 0))
        self.widget_condition_label.bind("<Button-1>", lambda _event: self.toggle_popup())

        right = tk.Frame(card, bg=SURFACE_BG)
        right.pack(side="right", anchor="n")

        self._create_icon_button(right, "⟳", self.refresh_weather).pack(side="top")
        self._create_icon_button(right, "✕", self.destroy).pack(side="top", pady=(self._px(8), 0))
        self._configure_weather_label(self.widget_icon_label, "moon", 42, 42, "🌙", ACCENT_GOLD)

    def _build_popup(self) -> None:
        self.popup = tk.Toplevel(self)
        self.popup.withdraw()
        self.popup.overrideredirect(True)
        self.popup.wm_attributes("-topmost", True)
        self.popup.configure(bg=POPUP_LAYER_BG)
        self.popup.bind("<Escape>", self._handle_escape)

        self.popup_bg_canvas = tk.Canvas(
            self.popup,
            bg=POPUP_LAYER_BG,
            highlightthickness=0,
            bd=0,
            relief="flat",
        )
        self.popup_bg_canvas.pack(fill="both", expand=True)

        self.clock_label = self.popup_bg_canvas.create_text(
            0,
            0,
            text="--",
            anchor="nw",
            font=(TEXT_FONT, 13, "bold"),
            fill="#EFF4FF",
        )
        self.hero_updated_label = self.popup_bg_canvas.create_text(
            0,
            0,
            text="Päivitetty --",
            anchor="nw",
            font=(TEXT_FONT, 9),
            fill="#B7C4E8",
        )
        self.location_label = self.popup_bg_canvas.create_text(
            0,
            0,
            text="Kaupunki",
            anchor="ne",
            font=(TEXT_FONT, 8, "bold"),
            fill="#B8D8E4",
        )
        self.theme_dot_item = self.popup_bg_canvas.create_text(
            0,
            0,
            text="●",
            anchor="ne",
            font=(SYMBOL_FONT, 12),
            fill="#2FA8CB",
        )
        self.popup_bg_canvas.tag_bind(self.theme_dot_item, "<Button-1>", self._cycle_popup_theme)
        self.popup_bg_canvas.tag_bind(
            self.theme_dot_item,
            "<Enter>",
            lambda _event: self.popup_bg_canvas.configure(cursor="hand2"),
        )
        self.popup_bg_canvas.tag_bind(
            self.theme_dot_item,
            "<Leave>",
            lambda _event: self.popup_bg_canvas.configure(cursor=""),
        )
        self._update_theme_dot_color()

        self.hero_city_label = self.popup_bg_canvas.create_text(
            0,
            0,
            text=self.city_var.get(),
            anchor="nw",
            font=self.city_label_font,
            fill="#F3F7FF",
        )
        self.hero_icon_label = self.popup_bg_canvas.create_image(
            0,
            0,
            anchor="w",
        )
        self.hero_temp_font = tkfont.Font(self, font=(DISPLAY_FONT, 54, "bold"))
        self.hero_temp_label = self.popup_bg_canvas.create_text(
            0,
            0,
            text="--°C",
            anchor="nw",
            font=self.hero_temp_font,
            fill="#FFFFFF",
        )
        self.today_rain_mm_icon_label = self._create_detail_icon(
            self.rain_mm_umbrella_icon_photo, "☂", SYMBOL_FONT, "#F2F6FF",
        )
        self.today_rain_mm_value_label = self.popup_bg_canvas.create_text(
            0,
            0,
            text="-- mm",
            anchor="ne",
            font=(TEXT_FONT, 11),
            fill="#F2F6FF",
        )
        self.today_rain_prob_icon_label = self._create_detail_icon(
            self.rain_prob_drop_icon_photo, "💧", EMOJI_FONT, "#8CC7FF",
        )
        self.today_rain_prob_value_label = self.popup_bg_canvas.create_text(
            0,
            0,
            text="--%",
            anchor="ne",
            font=(TEXT_FONT, 11),
            fill="#F2F6FF",
        )
        self.today_humidity_icon_label = self._create_detail_icon(
            self.humidity_fog_icon_photo, "🌫", SYMBOL_FONT, "#8CC7FF",
        )
        self.today_humidity_value_label = self.popup_bg_canvas.create_text(
            0,
            0,
            text="--%",
            anchor="ne",
            font=(TEXT_FONT, 11),
            fill="#F2F6FF",
        )
        self.today_wind_icon_label = self._create_detail_icon(
            self.wind_swirl_icon_photo, "🌬", EMOJI_FONT, "#F2F6FF",
        )
        self.today_wind_value_label = self.popup_bg_canvas.create_text(
            0,
            0,
            text="-- m/s (--)",
            anchor="ne",
            font=(TEXT_FONT, 11),
            fill="#F2F6FF",
        )
        self.today_condition_label = self.popup_bg_canvas.create_text(
            0,
            0,
            text="Keli --",
            anchor="ne",
            font=(TEXT_FONT, 20, "bold"),
            fill="#F3F7FF",
        )
        self.today_hilo_label = self.popup_bg_canvas.create_text(
            0,
            0,
            text="ylin --° / alin --°",
            anchor="ne",
            font=(TEXT_FONT, 16, "bold"),
            fill="#E3ECFF",
        )
        self.today_sun_icon_label = self._create_detail_icon(
            self.sunrise_sun_icon_photo, "☀️", EMOJI_FONT, ACCENT_GOLD,
        )
        self.today_sunrise_time_label = self.popup_bg_canvas.create_text(
            0,
            0,
            text="--:--",
            anchor="ne",
            font=(TEXT_FONT, 11),
            fill="#CCD9F7",
        )
        self.today_moon_icon_label = self._create_detail_icon(
            self.sunset_moon_icon_photo, "🌙", EMOJI_FONT, ACCENT_GOLD,
        )
        self.today_sunset_time_label = self.popup_bg_canvas.create_text(
            0,
            0,
            text="--:--",
            anchor="ne",
            font=(TEXT_FONT, 11),
            fill="#CCD9F7",
        )
        self.footer_label = self.popup_bg_canvas.create_text(
            0,
            0,
            text=self._footer_text,
            anchor="se",
            font=(TEXT_FONT, 8),
            fill="#A7B6DB",
            activefill="#D6E3FF",
        )
        self.popup_bg_canvas.tag_bind(self.footer_label, "<Button-1>", lambda _event: self._open_open_meteo_terms())
        self.popup_bg_canvas.tag_bind(
            self.footer_label,
            "<Enter>",
            lambda _event: self.popup_bg_canvas.configure(cursor="hand2"),
        )
        self.popup_bg_canvas.tag_bind(
            self.footer_label,
            "<Leave>",
            lambda _event: self.popup_bg_canvas.configure(cursor=""),
        )

        self.forecast_cards = []
        for _ in range(POPUP_FORECAST_DAYS):
            day_id = self.popup_bg_canvas.create_text(
                0,
                0,
                text="-",
                anchor="n",
                font=(TEXT_FONT, 9, "bold"),
                fill="#DDE7FF",
            )
            icon_id = self.popup_bg_canvas.create_image(
                0,
                0,
                anchor="n",
            )
            temp_id = self.popup_bg_canvas.create_text(
                0,
                0,
                text="--° / --°",
                anchor="n",
                font=(TEXT_FONT, 10),
                fill="#F3F7FF",
            )
            self.forecast_cards.append({"day": day_id, "icon": icon_id, "temp": temp_id})

        self.location_entry_shell = tk.Frame(
            self.popup_bg_canvas,
            bg=POPUP_INPUT_BG,
            bd=0,
            highlightthickness=0,
            padx=self._px(5),
            pady=0,
        )
        self.location_entry = tk.Entry(
            self.location_entry_shell,
            textvariable=self.detail_city_var,
            font=(TEXT_FONT, 10, "bold"),
            relief="flat",
            bd=0,
            highlightthickness=0,
            bg=POPUP_INPUT_BG,
            fg="#EAF0FF",
            insertbackground="#EEF4FF",
            justify="left",
            width=16,
        )
        self.location_entry.pack(side="left", fill="both", expand=True, ipady=self._px(2))

        self.search_button = self._create_icon_button(
            self.popup_bg_canvas, "Hae", None, width=4,
        )
        self.refresh_button = self._create_icon_button(self.popup_bg_canvas, "⟳", self.refresh_weather)
        self.close_button = self._create_icon_button(self.popup_bg_canvas, "✕", self._hide_popup)

        def search_suggestions(query: str) -> list[dict]:
            return self._service_backoff.request(GEOCODING_URL, lambda: search_cities(query), attempts=1)

        self.city_search = CitySearch(
            self.popup_bg_canvas, self.location_entry, self.detail_city_var, self.search_button,
            search=search_suggestions, submit=self.refresh_weather,
            dispatch=self._call_on_ui_thread, start_worker=self._start_background_worker,
            font=(TEXT_FONT, 10), background=POPUP_INPUT_BG,
            max_query_length=MAX_CITY_QUERY_LENGTH, scale=self.ui_scale,
        )
        self.city_search.chosen_place = self.latest_place
        self.search_button.configure(command=self.city_search.confirm)
        self._configure_canvas_weather_icon(
            self.hero_icon_label,
            "cloud",
            HERO_ICON_WIDTH,
            HERO_ICON_HEIGHT,
        )
        for card in self.forecast_cards:
            self._configure_canvas_weather_icon(
                card["icon"],
                "unknown",
                FORECAST_ICON_WIDTH,
                FORECAST_ICON_HEIGHT,
            )

        self.location_entry_window = self.popup_bg_canvas.create_window(
            0,
            0,
            window=self.location_entry_shell,
            anchor="ne",
            height=max(self._px(POPUP_CONTROL_HEIGHT), self.location_entry_shell.winfo_reqheight()),
        )
        self.search_button_window = self.popup_bg_canvas.create_window(
            0,
            0,
            window=self.search_button,
            anchor="ne",
            height=max(self._px(POPUP_CONTROL_HEIGHT), self.search_button.winfo_reqheight()),
        )
        self.refresh_button_window = self.popup_bg_canvas.create_window(
            0,
            0,
            window=self.refresh_button,
            anchor="ne",
            height=max(self._px(POPUP_CONTROL_HEIGHT), self.refresh_button.winfo_reqheight()),
        )
        self.close_button_window = self.popup_bg_canvas.create_window(
            0,
            0,
            window=self.close_button,
            anchor="ne",
            height=max(self._px(POPUP_CONTROL_HEIGHT), self.close_button.winfo_reqheight()),
        )
        self.popup_bg_canvas.bind("<Configure>", self._on_popup_canvas_configure)
        self.popup.update_idletasks()

    def _on_popup_canvas_configure(self, event: tk.Event) -> None:
        width = max(1, event.width)
        height = max(1, event.height)
        self._apply_popup_round_corners(POPUP_CORNER_RADIUS)
        self._draw_popup_gradient(width, height)
        self._layout_popup_content(width, height)

    def _create_detail_icon(self, photo, fallback_symbol: str, font_family: str, color: str) -> int:
        if photo is not None:
            return self.popup_bg_canvas.create_image(0, 0, image=photo, anchor="ne")
        return self.popup_bg_canvas.create_text(
            0, 0, text=fallback_symbol, anchor="ne", font=(font_family, 11), fill=color,
        )

    def _layout_popup_content(self, width: int, height: int) -> None:
        px = self._px
        pad = px(POPUP_CONTENT_PAD + 8)
        left_nudge = px(5)

        self.popup_bg_canvas.coords(self.clock_label, pad + left_nudge, px(12))
        self.popup_bg_canvas.itemconfigure(self.clock_label, text=self.clock_var.get())
        control_y = px(12)
        right = width - pad
        for item, control, gap in (
            (self.close_button_window, self.close_button, 4),
            (self.refresh_button_window, self.refresh_button, 4),
            (self.search_button_window, self.search_button, 6),
            (self.location_entry_window, self.location_entry_shell, 8),
        ):
            self.popup_bg_canvas.itemconfigure(
                item, height=max(px(POPUP_CONTROL_HEIGHT), control.winfo_reqheight()),
            )
            self.popup_bg_canvas.coords(item, right, control_y)
            right -= control.winfo_reqwidth() + px(gap)
        self.popup_bg_canvas.coords(self.location_label, right, control_y + px(4))
        label_bbox = self.popup_bg_canvas.bbox(self.location_label)
        label_width = (label_bbox[2] - label_bbox[0]) if label_bbox else px(56)
        self.popup_bg_canvas.coords(self.theme_dot_item, right - label_width - px(8), control_y + px(2))

        # On narrow screens a dated status line extends under the search controls.
        updated_y = px(32)
        if width < px(584):
            updated_y = control_y + max(px(POPUP_CONTROL_HEIGHT), self.location_entry_shell.winfo_reqheight())
        self.popup_bg_canvas.coords(self.hero_updated_label, pad + left_nudge, updated_y)
        self.popup_bg_canvas.coords(self.hero_city_label, pad + left_nudge, px(57))
        self.popup_bg_canvas.coords(self.hero_icon_label, pad + px(8) + left_nudge, px(157))
        self.popup_bg_canvas.coords(self.hero_temp_label, pad + px(116) + left_nudge, px(95))

        right_text = width - pad - px(14)
        right_stack_top = px(58)
        self._layout_today_weather_stack(right_text, right_stack_top)

        forecast_top = height - px(116)
        forecast_side_inset = px(12)
        forecast_left = pad + forecast_side_inset
        usable_width = max(1, width - (forecast_left * 2))
        col_width = usable_width / max(1, POPUP_FORECAST_DAYS)
        for index, card in enumerate(self.forecast_cards):
            center_x = int(forecast_left + (index + 0.5) * col_width)
            card["center_x"] = center_x
            card["icon_y"] = forecast_top + px(22)
            self.popup_bg_canvas.coords(card["day"], center_x, forecast_top)
            self.popup_bg_canvas.coords(card["icon"], center_x, card["icon_y"])
            self.popup_bg_canvas.coords(card["temp"], center_x, forecast_top + px(68))

        self.popup_bg_canvas.coords(self.footer_label, width - pad, height - px(7))
        self._fit_city_label()
        self.city_search.reposition()

    def _fit_city_label(self) -> None:
        canvas = self.popup_bg_canvas
        condition_bounds = canvas.bbox(self.today_condition_label)
        city_coords = canvas.coords(self.hero_city_label)
        if not condition_bounds or not city_coords:
            return
        available = max(0, condition_bounds[0] - city_coords[0] - self._px(16))
        font = self.city_label_font
        text = self.city_label_text
        if "," in text and font.measure(text) > available:
            text = text.split(",", 1)[0]
        canvas.itemconfigure(self.hero_city_label, text=fit_text(text, available, font.measure))

    def _layout_today_weather_stack(self, right_text: int, right_stack_top: int) -> None:
        px = self._px
        self.popup_bg_canvas.coords(self.today_condition_label, right_text - px(4), right_stack_top + px(2))
        self.popup_bg_canvas.coords(self.today_hilo_label, right_text, right_stack_top + px(38))
        sun_row_y = right_stack_top + px(67)
        icon_time_gap = px(4)
        sun_event_icon_y_offset = px(5)
        sun_event_icon_left_nudge = px(3)
        sunrise_icon_extra_left_nudge = px(1)
        group_gap = px(16)
        self.popup_bg_canvas.coords(self.today_sunset_time_label, right_text, sun_row_y)
        # Canvas bounds update synchronously; do not run nested idle callbacks.
        sunset_bbox = self.popup_bg_canvas.bbox(self.today_sunset_time_label)
        sunset_left = sunset_bbox[0] if sunset_bbox else (right_text - px(36))

        self.popup_bg_canvas.coords(
            self.today_moon_icon_label,
            sunset_left - icon_time_gap - sun_event_icon_left_nudge,
            sun_row_y + sun_event_icon_y_offset,
        )
        moon_bbox = self.popup_bg_canvas.bbox(self.today_moon_icon_label)
        moon_left = moon_bbox[0] if moon_bbox else (sunset_left - px(14))

        self.popup_bg_canvas.coords(self.today_sunrise_time_label, moon_left - group_gap, sun_row_y)
        sunrise_bbox = self.popup_bg_canvas.bbox(self.today_sunrise_time_label)
        sunrise_left = sunrise_bbox[0] if sunrise_bbox else (moon_left - px(42))

        self.popup_bg_canvas.coords(
            self.today_sun_icon_label,
            sunrise_left - icon_time_gap - sun_event_icon_left_nudge - sunrise_icon_extra_left_nudge,
            sun_row_y + sun_event_icon_y_offset,
        )
        self._layout_today_stats(right_text, right_stack_top + px(91))
        self._fit_temperature_label()

    def _fit_temperature_label(self) -> None:
        canvas = self.popup_bg_canvas
        position = canvas.coords(self.hero_temp_label)
        boundaries = [
            canvas.bbox(item) for item in (
                self.today_sun_icon_label,
                self.today_rain_mm_icon_label,
                self.today_wind_icon_label,
            )
        ]
        boundaries = [bounds[0] for bounds in boundaries if bounds]
        if not position or not boundaries:
            return
        available = max(1, min(boundaries) - position[0] - self._px(12))
        font = self.hero_temp_font
        font.configure(size=54)
        text = canvas.itemcget(self.hero_temp_label, "text")
        measured = font.measure(text)
        if measured <= available:
            canvas.itemconfigure(self.hero_temp_label, font=font)
            return
        # Keep the normal temperature size, shrinking only long readings that
        # would otherwise run into the sun, rain, or wind metrics.
        size = max(1, int(54 * available / measured))
        font.configure(size=size)
        while size > 1 and font.measure(text) > available:
            size -= 1
            font.configure(size=size)
        # Refresh canvas geometry synchronously, without processing unrelated
        # idle callbacks while a weather result is being applied.
        canvas.itemconfigure(self.hero_temp_label, font=font)

    def _layout_today_stats(self, right_x: int, top_y: int) -> None:
        px = self._px
        icon_value_gap = px(4)
        item_gap = px(14)
        top_icon_y_offset = px(6)
        wind_icon_y_offset = px(4)
        try:
            line_height = self.stats_font.metrics("linespace")
        except tk.TclError:
            line_height = px(14)

        # Top row: humidity (right), rain probability (middle), rain mm (left).
        self.popup_bg_canvas.coords(self.today_humidity_value_label, right_x, top_y)
        humidity_bbox = self.popup_bg_canvas.bbox(self.today_humidity_value_label)
        humidity_left = humidity_bbox[0] if humidity_bbox else (right_x - px(24))
        self.popup_bg_canvas.coords(
            self.today_humidity_icon_label,
            humidity_left - icon_value_gap,
            top_y + top_icon_y_offset,
        )
        humidity_icon_bbox = self.popup_bg_canvas.bbox(self.today_humidity_icon_label)
        cursor = (humidity_icon_bbox[0] if humidity_icon_bbox else (humidity_left - px(14))) - item_gap

        self.popup_bg_canvas.coords(self.today_rain_prob_value_label, cursor, top_y)
        rain_prob_bbox = self.popup_bg_canvas.bbox(self.today_rain_prob_value_label)
        rain_prob_left = rain_prob_bbox[0] if rain_prob_bbox else (cursor - px(20))
        self.popup_bg_canvas.coords(
            self.today_rain_prob_icon_label,
            rain_prob_left - icon_value_gap,
            top_y + top_icon_y_offset,
        )
        rain_prob_icon_bbox = self.popup_bg_canvas.bbox(self.today_rain_prob_icon_label)
        cursor = (rain_prob_icon_bbox[0] if rain_prob_icon_bbox else (rain_prob_left - px(12))) - item_gap

        self.popup_bg_canvas.coords(self.today_rain_mm_value_label, cursor, top_y)
        rain_mm_bbox = self.popup_bg_canvas.bbox(self.today_rain_mm_value_label)
        rain_mm_left = rain_mm_bbox[0] if rain_mm_bbox else (cursor - px(42))
        self.popup_bg_canvas.coords(self.today_rain_mm_icon_label, rain_mm_left - icon_value_gap, top_y + px(2))

        # Second row: wind.
        wind_y = top_y + line_height + px(2)
        self.popup_bg_canvas.coords(self.today_wind_value_label, right_x, wind_y)
        wind_bbox = self.popup_bg_canvas.bbox(self.today_wind_value_label)
        wind_left = wind_bbox[0] if wind_bbox else (right_x - px(72))
        self.popup_bg_canvas.coords(
            self.today_wind_icon_label,
            wind_left - icon_value_gap,
            wind_y + wind_icon_y_offset,
        )

    def _draw_popup_gradient(self, width: int, height: int) -> None:
        if width <= 0 or height <= 0:
            return

        theme = self._current_popup_theme()
        cache_key = (width, height, self.popup_theme_id)
        if self.popup_bg_size == cache_key:
            return

        self.popup_bg_size = cache_key
        self.popup_bg_canvas.delete("grad")
        self.popup_bg_photo = build_popup_background_image(width, height, theme=theme)
        if self.popup_bg_photo is not None:
            self.popup_bg_canvas.create_image(0, 0, anchor="nw", image=self.popup_bg_photo, tags="grad")
            self.popup_bg_canvas.tag_lower("grad")

    def _apply_popup_round_corners(self, radius: int = POPUP_CORNER_RADIUS) -> None:
        if not self.popup or os.name != "nt":
            return

        try:
            import ctypes
            from ctypes import wintypes

            width = max(1, self.popup.winfo_width())
            height = max(1, self.popup.winfo_height())
            hwnd = self.popup.winfo_id()

            create_region = ctypes.windll.gdi32.CreateRoundRectRgn
            create_region.argtypes = [ctypes.c_int] * 6
            create_region.restype = wintypes.HANDLE
            set_window_region = ctypes.windll.user32.SetWindowRgn
            set_window_region.argtypes = [wintypes.HWND, wintypes.HANDLE, wintypes.BOOL]
            set_window_region.restype = ctypes.c_int
            delete_object = ctypes.windll.gdi32.DeleteObject
            delete_object.argtypes = [wintypes.HGDIOBJ]
            delete_object.restype = wintypes.BOOL

            radius = self._px(radius)
            region = create_region(0, 0, width + 1, height + 1, radius, radius)
            if region and not set_window_region(hwnd, region, True):
                delete_object(region)
        except Exception:
            pass

    def _create_icon_button(self, parent: tk.Widget, text: str, command, width: int = 2) -> tk.Button:
        font_family = TEXT_FONT if len(text) > 1 else SYMBOL_FONT
        parent_bg = parent.cget("bg")
        button_bg = POPUP_INPUT_BG if parent_bg == POPUP_LAYER_BG else "#202837"
        return tk.Button(
            parent,
            text=text,
            command=command,
            font=(font_family, 9),
            bd=0,
            relief="flat",
            cursor="hand2",
            bg=button_bg,
            fg="#EEF4FF",
            activebackground=button_bg,
            activeforeground="#FFFFFF",
            width=width,
            padx=0,
            pady=0,
            highlightthickness=0,
        )

    def _position_widget(self) -> None:
        self._cancel_job("position_job")
        if self._is_destroying:
            return
        self.update_idletasks()
        if self._is_destroying:
            return
        width = max(self._px(322), self.winfo_reqwidth())
        height = max(self._px(84), self.winfo_reqheight())
        x_pos = max(0, self.winfo_screenwidth() - width - self._px(20))
        y_pos = max(0, self.winfo_screenheight() - height - self._px(70))
        self.geometry(f"{width}x{height}+{x_pos}+{y_pos}")
        if self.popup and self.popup.winfo_viewable():
            self._position_popup()

    def _position_popup(self) -> None:
        if self._is_destroying or not self.popup:
            return

        popup_width = self._px(584)
        popup_height = self._px(329)

        screen_w = self.winfo_screenwidth()
        screen_h = self.winfo_screenheight()
        left, top, right, bottom = 0, 0, screen_w, screen_h

        try:
            import ctypes
            from ctypes import wintypes

            rect = wintypes.RECT()
            SPI_GETWORKAREA = 0x0030
            if ctypes.windll.user32.SystemParametersInfoW(SPI_GETWORKAREA, 0, ctypes.byref(rect), 0):
                left, top, right, bottom = rect.left, rect.top, rect.right, rect.bottom
        except Exception:
            pass

        available_width = max(1, right - left - self._px(10))
        popup_width = min(popup_width, available_width)

        available_height = max(1, bottom - top - self._px(10))
        popup_height = min(popup_height, available_height)

        x_pos = max(left + self._px(5), right - popup_width - self._px(5))
        y_pos = max(top + self._px(3), bottom - popup_height - self._px(3))

        self.popup.geometry(f"{popup_width}x{popup_height}+{x_pos}+{y_pos}")
        self.popup.update_idletasks()
        if not self._is_destroying:
            self._apply_popup_round_corners(POPUP_CORNER_RADIUS)

    def _tick_clock(self) -> None:
        self._cancel_job("clock_job")
        if self._is_destroying or not self.popup or self.popup.state() != "normal":
            return
        self.clock_var.set(format_clock_fi(datetime.now()))
        self.popup_bg_canvas.itemconfigure(self.clock_label, text=self.clock_var.get())
        self.clock_job = self.after(1000, self._tick_clock)

    def toggle_popup(self) -> None:
        if self._is_destroying or not self.popup:
            return

        if self.popup.winfo_viewable():
            self._hide_popup()
            return

        self._ensure_fresh_weather()
        if self._is_destroying:
            return
        self.popup.deiconify()
        self._tick_clock()
        self.popup.lift()
        self._position_popup()

    def _hide_popup(self) -> None:
        self._cancel_job("clock_job")
        if self.popup:
            self.city_search.hide()
            self.popup.withdraw()

    def _handle_escape(self, _event=None) -> str:
        if self.city_search.handle_escape() != "break":
            self._hide_popup()
        return "break"

    def _ensure_fresh_weather(self) -> None:
        if self.fetch_in_progress or self._refresh_wait_ms(self.refresh_target[1]):
            return

        if self.latest_weather is None or self.last_weather_update is None or self._weather_stale or self.weather_failure_count:
            self.refresh_weather()
            return

        age = datetime.now() - self.last_weather_update
        if (
            age < timedelta(0)
            or age > timedelta(minutes=FRESH_WEATHER_MAX_AGE_MINUTES)
            or _weather_date_changed(self.latest_weather)
        ):
            self.refresh_weather()

    def _open_open_meteo_terms(self) -> None:
        try:
            opened = webbrowser.open_new_tab(OPEN_METEO_TERMS_URL)
        except Exception:
            self.status_var.set("Open-Meteo-linkin avaaminen epäonnistui.")
            return
        if not opened:
            self.status_var.set("Open-Meteo-linkin avaaminen epäonnistui.")

    def _resolve_popup_theme_id(self, theme_id: str | None) -> str:
        candidate = _clean_text(theme_id).lower()
        return candidate if candidate in POPUP_THEMES else DEFAULT_POPUP_THEME

    def _current_popup_theme(self) -> dict:
        return POPUP_THEMES.get(self.popup_theme_id, POPUP_THEMES[DEFAULT_POPUP_THEME])

    def _next_popup_theme_id(self) -> str:
        theme_keys = list(POPUP_THEMES.keys())
        if not theme_keys:
            return DEFAULT_POPUP_THEME
        try:
            current_index = theme_keys.index(self.popup_theme_id)
        except ValueError:
            return theme_keys[0]
        return theme_keys[(current_index + 1) % len(theme_keys)]

    def _update_theme_dot_color(self) -> None:
        preview_theme_id = self._next_popup_theme_id()
        preview = POPUP_THEMES.get(preview_theme_id, POPUP_THEMES[DEFAULT_POPUP_THEME]).get("preview", "#2FA8CB")
        self.popup_bg_canvas.itemconfigure(self.theme_dot_item, fill=preview)

    def _set_popup_theme(self, theme_id: str) -> None:
        resolved = self._resolve_popup_theme_id(theme_id)
        if resolved == self.popup_theme_id:
            return

        self.popup_theme_id = resolved
        self.settings["popup_theme"] = resolved
        self.popup_bg_size = None
        self._update_theme_dot_color()

        if self.popup:
            width = max(1, self.popup.winfo_width())
            height = max(1, self.popup.winfo_height())
            self._draw_popup_gradient(width, height)

        self.status_var.set(f"Väriteema: {self._current_popup_theme().get('name', resolved)}")
        self._persist_settings()

    def _cycle_popup_theme(self, _event: tk.Event | None = None) -> None:
        self._set_popup_theme(self._next_popup_theme_id())

    def _refresh_wait_ms(self, place: dict | None) -> int:
        forecast_wait = self._service_backoff.remaining_ms(FORECAST_URL)
        if place is not None:
            return forecast_wait
        return max(forecast_wait, self._service_backoff.remaining_ms(GEOCODING_URL))

    def _set_weather_search_status(self, text: str) -> None:
        if not self._weather_stale:
            self.popup_bg_canvas.itemconfigure(self.hero_updated_label, text=text)

    def refresh_weather(self, city_override: str | None = None, selected_place: dict | None = None) -> None:
        if city_override is None:
            city_override, selected_place = self.refresh_target
            explicit_search = False
        else:
            explicit_search = True
        city = _normalize_city_query(city_override)
        if not city:
            messagebox.showinfo(APP_NAME, "Kirjoita paikkakunnan nimi.")
            return
        if len(city) > MAX_CITY_QUERY_LENGTH:
            messagebox.showinfo(
                APP_NAME,
                f"Paikkakunnan nimi saa olla enintään {MAX_CITY_QUERY_LENGTH} merkkiä.",
            )
            return

        self._cancel_job("bootstrap_job")
        self._cancel_job("refresh_job")
        if explicit_search:
            self.refresh_target = (city, selected_place)
            self.weather_failure_count = 0
            self.weather_error_notified = False

        if self.fetch_in_progress:
            if explicit_search:
                self.pending_city_search = city
                self.pending_city_place = selected_place
                self.status_var.set(f"Kaupunkihaku odottaa: {city}")
                self._set_weather_search_status("Kaupunkihaku odottaa...")
            return

        if explicit_search:
            self.pending_city_search = None
            self.pending_city_place = None
        wait_ms = self._refresh_wait_ms(selected_place)
        if wait_ms:
            if explicit_search:
                self._set_weather_search_status(f"Uusi haku {math.ceil(wait_ms / 60_000)} min kuluttua")
            self._schedule_refresh(wait_ms)
            return

        self.fetch_in_progress = True
        self.status_var.set(f"Haetaan säätä: {city}")
        self._set_weather_search_status("Haetaan säätä...")
        temperature_unit = self.settings.get("temperature_unit", "celsius")
        self._start_background_worker(
            lambda: self._fetch_worker(city, temperature_unit, selected_place),
            on_error=self._show_error,
        )

    def _fetch_worker(self, city: str, temperature_unit: str, place_hint: dict | None) -> None:
        place = place_hint
        city_not_found = False
        try:
            place = place_hint or self._service_backoff.request(GEOCODING_URL, lambda: geocode_city(city))
            latitude, longitude = _coordinates_from_place(place)

            weather = self._service_backoff.request(
                FORECAST_URL, lambda: get_weather(latitude, longitude, temperature_unit),
            )
            validate_weather_payload(weather)

            self._call_on_ui_thread(
                lambda place=place, weather=weather, city=city: self._handle_weather_result(
                    place,
                    weather,
                    city,
                )
            )
        except CityNotFoundError as error:
            message = str(error)
            city_not_found = True
        except HTTPError as error:
            message = f"Pyyntö sääpalveluun epäonnistui (HTTP {error.code})."
        except (URLError, TimeoutError, ConnectionError, IncompleteRead) as error:
            if _is_certificate_error(error):
                message = (
                    "Sääpalvelun HTTPS-varmennetta ei voitu vahvistaa. "
                    "Tarkista koneen päivämäärä ja sovelluksen päivitykset."
                )
            else:
                message = "Verkkovirhe. Tarkista internet-yhteys."
        except WeatherServiceError as error:
            message = str(error)
        except Exception as error:  # noqa: BLE001
            LOGGER.exception("Unexpected weather request failure")
            message = f"Säätietojen haku epäonnistui: {error}"
        else:
            return
        self._call_on_ui_thread(
            lambda: self._show_error(
                message, notify_user=city_not_found, retry_previous_location=city_not_found,
                retry_place=place,
            )
        )

    def _handle_weather_result(self, place: dict, weather: dict, requested_city: str) -> None:
        if self.pending_city_search:
            self.fetch_in_progress = False
            self._run_pending_city_search()
            return
        try:
            self._apply_weather(place, weather, requested_city)
        except WeatherServiceError as error:
            self._show_error(str(error))
        except Exception:  # noqa: BLE001
            LOGGER.exception("Unexpected weather response handling failure")
            self._show_error("Säädatan käsittely epäonnistui.")

    def _show_error(
        self, text: str, notify_user: bool = False, retry_previous_location: bool = False,
        retry_place: dict | None = None,
    ) -> None:
        self.fetch_in_progress = False
        if self.pending_city_search:
            self._run_pending_city_search()
            return
        if retry_previous_location:
            self.refresh_target = (self.city_var.get(), self.latest_place)
            if self.latest_weather and self.last_weather_update is not None:
                # Location lookup failed. The displayed forecast still belongs
                # to the previous city and its last update status still applies.
                self._set_weather_search_status(f"Päivitetty {self.last_weather_update:%H:%M}")
                self.status_var.set(text)
                self._schedule_refresh(max(REFRESH_INTERVAL_MS, self._refresh_wait_ms(self.latest_place)))
                if not self.weather_error_notified:
                    self.weather_error_notified = True
                    messagebox.showerror(APP_NAME, text)
                return
        else:
            resolved_place = _saved_place(retry_place)
            if resolved_place is not None:
                self.refresh_target = (self.refresh_target[0], resolved_place)
        self.weather_failure_count += 1
        retry_index = min(self.weather_failure_count, len(WEATHER_RETRY_DELAYS_MS)) - 1
        retry_delay = WEATHER_RETRY_DELAYS_MS[retry_index]
        retry_delay = max(retry_delay, self._refresh_wait_ms(self.refresh_target[1]))
        self.status_var.set(f"Päivitys epäonnistui: {text} Uusi yritys {math.ceil(retry_delay / 60_000)} min kuluttua.")
        if self.latest_weather and self.last_weather_update is not None:
            self._weather_stale = True
            updated_text = f"Päivitysvirhe · sää {self.last_weather_update:%d.%m. %H:%M}"
            current = _as_dict(self.latest_weather.get("current"))
            style = resolve_weather_style(current.get("weather_code"), _is_daytime(current.get("is_day")))
            city_text = format_city(self.latest_place) if isinstance(self.latest_place, dict) else self.city_var.get()
            current_temp = format_temperature(current.get("temperature_2m"), self.unit_symbol)
            self._set_widget_condition(f"{style.label} · {updated_text}")
            # Windows truncates long titles, so keep the timestamp ahead of the place name.
            self._update_tray_icon(style.icon_key, f"{updated_text} · {current_temp} {style.label} · {city_text}")
        else:
            updated_text = "Päivitys epäonnistui"
            self._set_widget_condition(updated_text)
            self._update_tray_icon("unknown", f"{APP_NAME}: päivitys epäonnistui")
        self.popup_bg_canvas.itemconfigure(self.hero_updated_label, text=updated_text)
        # A modal dialog can close the app or complete a newer request. Schedule
        # first so its nested event loop cannot leave us overwriting a newer timer.
        self._schedule_refresh(retry_delay)
        if (notify_user or not self.latest_weather) and not self.weather_error_notified:
            self.weather_error_notified = True
            messagebox.showerror(APP_NAME, text)

    def _run_pending_city_search(self) -> None:
        city = self.pending_city_search
        if not city or self._is_destroying:
            return
        self.pending_city_search = None
        place = self.pending_city_place
        self.pending_city_place = None
        if place is None:
            self.refresh_weather(city)
        else:
            self.refresh_weather(city, place)

    def _schedule_refresh(self, delay_ms: int = REFRESH_INTERVAL_MS) -> None:
        self._cancel_job("refresh_job")
        if not self._is_destroying:
            self.refresh_job = self.after(delay_ms, self._run_scheduled_refresh)

    def _run_scheduled_refresh(self) -> None:
        self.refresh_job = None
        self.refresh_weather()

    def _set_widget_condition(self, text: str) -> None:
        self.widget_condition_label.config(text=text)
        if self.tray_icon is None:
            self._cancel_job("position_job")
            self.position_job = self.after_idle(self._position_widget)

    def _apply_current_weather_summary(
        self,
        style: WeatherStyle,
        current_temp: str,
        city_text: str,
        updated_text: str,
    ) -> None:
        self._configure_weather_label(
            self.widget_icon_label,
            style.icon_key,
            42,
            42,
            style.icon,
            style.accent,
        )
        self.widget_temp_label.config(text=current_temp)
        self.widget_city_label.config(text=city_text)
        self._set_widget_condition(style.label)

        self._configure_canvas_weather_icon(
            self.hero_icon_label,
            style.icon_key,
            HERO_ICON_WIDTH,
            HERO_ICON_HEIGHT,
        )
        self.popup_bg_canvas.itemconfigure(self.hero_temp_label, text=current_temp)
        self.popup_bg_canvas.itemconfigure(self.hero_city_label, text=city_text)
        self.city_label_text = city_text
        self.popup_bg_canvas.itemconfigure(self.hero_updated_label, text=updated_text)

    def _apply_today_detail_metrics(
        self,
        condition_label: str,
        high_low_text: str,
        rain_mm: str,
        rain_probability: str,
        humidity: str,
        wind: str,
        sunrise: str,
        sunset: str,
    ) -> None:
        self.popup_bg_canvas.itemconfigure(self.today_rain_mm_value_label, text=rain_mm)
        self.popup_bg_canvas.itemconfigure(self.today_rain_prob_value_label, text=rain_probability)
        self.popup_bg_canvas.itemconfigure(self.today_humidity_value_label, text=humidity)
        self.popup_bg_canvas.itemconfigure(self.today_wind_value_label, text=wind)
        self.popup_bg_canvas.itemconfigure(self.today_condition_label, text=condition_label)
        self.popup_bg_canvas.itemconfigure(self.today_hilo_label, text=high_low_text)
        self.popup_bg_canvas.itemconfigure(self.today_sunrise_time_label, text=sunrise)
        self.popup_bg_canvas.itemconfigure(self.today_sunset_time_label, text=sunset)

        condition_coords = self.popup_bg_canvas.coords(self.today_condition_label)
        if condition_coords:
            right_text = int(condition_coords[0]) + self._px(4)
            right_stack_top = int(condition_coords[1]) - self._px(2)
            self._layout_today_weather_stack(right_text, right_stack_top)
        self._fit_city_label()

    def _apply_forecast_cards(self, daily: dict, start_index: int = 1) -> None:
        daily_data = _as_dict(daily)
        dates = _as_list(daily_data.get("time"))
        code_list = _as_list(daily_data.get("weather_code"))
        t_min = _as_list(daily_data.get("temperature_2m_min"))
        t_max = _as_list(daily_data.get("temperature_2m_max"))

        for index, card in enumerate(self.forecast_cards):
            data_index = index + start_index
            icon_key = "unknown"
            day_label = "-"
            temperature_text = "--° / --°"
            if data_index < len(dates):
                icon_key = resolve_weather_style(_sequence_item(code_list, data_index)).icon_key
                high = format_temperature(_sequence_item(t_max, data_index), self.unit_symbol)
                low = format_temperature(_sequence_item(t_min, data_index), self.unit_symbol)
                temperature_text = f"{high} / {low}"
                try:
                    day_label = WEEKDAY_SHORT_FI[date.fromisoformat(dates[data_index]).weekday()]
                except (TypeError, ValueError):
                    pass

            self.popup_bg_canvas.itemconfigure(card["day"], text=day_label)
            self.popup_bg_canvas.coords(card["icon"], card.get("center_x", 0), card.get("icon_y", 0))
            self._configure_canvas_weather_icon(
                card["icon"],
                icon_key,
                FORECAST_ICON_WIDTH,
                FORECAST_ICON_HEIGHT,
            )
            self.popup_bg_canvas.itemconfigure(card["temp"], text=temperature_text)

    def _apply_weather(self, place: dict, weather: dict, requested_city: str) -> None:
        validate_weather_payload(weather)
        place_data = _as_dict(place)
        weather_data = _as_dict(weather)
        current = _as_dict(weather_data.get("current"))
        daily = _as_dict(weather_data.get("daily"))
        current_units = _as_dict(weather_data.get("current_units"))
        daily_units = _as_dict(weather_data.get("daily_units"))
        today_index = _today_forecast_index(weather_data)

        unit_text = _clean_text(current_units.get("temperature_2m")) or f"°{self.unit_symbol}"
        unit_symbol = unit_text.replace("°", "")
        self.unit_symbol = unit_symbol or self.unit_symbol

        style = resolve_weather_style(current.get("weather_code"), _is_daytime(current.get("is_day")))
        refreshed_at = datetime.now()
        now_text = refreshed_at.strftime("%H:%M")
        current_temp = format_temperature(current.get("temperature_2m"), self.unit_symbol)
        city_text = format_city(place_data)

        t_min = _as_list(daily.get("temperature_2m_min"))
        t_max = _as_list(daily.get("temperature_2m_max"))
        rain_sum = _as_list(daily.get("precipitation_sum"))

        rain_mm_unit = _clean_text(daily_units.get("precipitation_sum")) or "mm"
        today_high = format_temperature(_sequence_item(t_max, today_index), self.unit_symbol)
        today_low = format_temperature(_sequence_item(t_min, today_index), self.unit_symbol)
        humidity_pct = format_metric(current.get("relative_humidity_2m"), "%", minimum=0, maximum=100)
        today_rain_prob = format_metric(max_precipitation_probability_next_hours(weather_data), "%")
        today_rain_mm = format_metric(_sequence_item(rain_sum, today_index), f" {rain_mm_unit}", decimals=1, minimum=0)
        wind_speed_ms = format_metric(current.get("wind_speed_10m"), " m/s", decimals=1, minimum=0)
        wind_direction = format_wind_direction(current.get("wind_direction_10m"))
        today_sunrise, today_sunset = _format_sun_events(daily, today_index)

        if wind_speed_ms == "-":
            wind_text = "-"
        elif wind_direction == "-":
            wind_text = wind_speed_ms
        else:
            wind_text = f"{wind_speed_ms} ({wind_direction})"

        requested_city_text = _clean_text(requested_city)
        place_name = _clean_text(place_data.get("name"))
        normalized_city = place_name or requested_city_text or DEFAULT_CITY
        self.latest_place = place_data
        self.latest_weather = weather_data
        self.last_weather_update = refreshed_at
        self._weather_stale = False
        self.city_var.set(normalized_city)
        city_changed = self.settings.get("city") != normalized_city
        if city_changed:
            self.settings["city"] = normalized_city
        saved_place = _saved_place(place_data)
        self.refresh_target = (normalized_city, saved_place)
        # Persist the exact location, not only an ambiguous name or prefix.
        place_changed = self.settings.get("place") != saved_place
        if saved_place is not None:
            self.settings["place"] = saved_place
        else:
            self.settings.pop("place", None)

        self._apply_current_weather_summary(style, current_temp, city_text, f"Päivitetty {now_text}")
        self._apply_today_detail_metrics(
            condition_label=style.label,
            high_low_text=f"ylin {today_high} / alin {today_low}",
            rain_mm=today_rain_mm,
            rain_probability=today_rain_prob,
            humidity=humidity_pct,
            wind=wind_text,
            sunrise=today_sunrise,
            sunset=today_sunset,
        )

        self.status_var.set("")
        self._update_tray_icon(style.icon_key, f"{city_text}: {current_temp} {style.label}")
        if (
            not self.city_search.editing
            and _normalize_city_query(self.detail_city_var.get()).casefold() == requested_city_text.casefold()
        ):
            self.city_search.set_text(normalized_city, saved_place)
        self._apply_forecast_cards(daily, start_index=today_index + 1)

        if city_changed or place_changed or self._settings_save_pending:
            self._persist_settings()
        self.fetch_in_progress = False
        self.weather_failure_count = 0
        self.weather_error_notified = False
        self._schedule_refresh()
        self._run_pending_city_search()


if __name__ == "__main__":
    configure_error_logging()
    try:
        app = WeatherWidget(source_version=_read_source_version())
        app.mainloop()
    except Exception:
        LOGGER.exception("Application startup or main loop failed")
        raise
