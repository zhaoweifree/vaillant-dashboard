"""Zero-dependency local monitor for Vaillant familyCONNECT VC 100p.

Reads cloud telemetry over HTTPS/WebSocket, splits burner status codes into
ignition events, and serves a local dashboard from the Python standard library.
"""
from __future__ import annotations

import base64
import csv
import http.client
import io
import json
import os
import socket
import sqlite3
import ssl
import struct
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

BASE = Path(__file__).resolve().parent
STATIC = BASE / "static"
DATA_DIR = BASE / "data"
DB_PATH = DATA_DIR / "monitor.db"
TOKEN_PATH = DATA_DIR / "token.json"
LOG_PATH = DATA_DIR / "collector.log"
CONFIG_PATH = BASE / "config.json"

# 云端超过该时长没有新推送就主动重连，避免半开连接长时间无数据。
DATA_STALL_SECONDS = 180.0

UTILITY_KEYS = ("electricity", "gas")
UTILITY_DEFAULTS: dict[str, dict[str, Any]] = {
    "electricity": {
        "name": "居民用电（国网安徽）",
        "account": "",
        "enabled": False,
        "mode": "manual",
        "url": "",
        "method": "GET",
        "headers": "{}",
        "body": "",
        "timeout": 10,
        "intervalMin": 720,
        "usagePath": "",
        "costPath": "",
        "datePath": "",
        "unit": "kWh",
    },
    "gas": {
        "name": "燃气（合肥中石油昆仑燃气）",
        "account": "",
        "enabled": False,
        "mode": "manual",
        "url": "",
        "method": "GET",
        "headers": "{}",
        "body": "",
        "timeout": 10,
        "intervalMin": 720,
        "usagePath": "",
        "costPath": "",
        "datePath": "",
        "unit": "m³",
    },
}

API_HOST = "vicapi.vaillant.com.cn"
APP_KEY = "9109fb3ea6c04cf1be34c71ff82a51ec"
APP_AUTH = "YXBwLXc6aW90MlExWDNY"
USER_AGENT = "VaillantPlus/230329005 CFNetwork/1485 Darwin/23.1.0"

BURN_CODES: dict[int, tuple[str, str]] = {
    4: ("heating", "地暖/供暖燃烧"),
    14: ("dhw", "生活热水燃烧"),
    24: ("dhw_tank", "储水罐燃烧"),
}
CODE_LABELS: dict[int, str] = {
    0: "无供暖需求",
    1: "供暖风机预运行",
    2: "供暖水泵预运行",
    3: "供暖点火程序",
    4: "供暖燃烧器工作",
    5: "供暖水泵/风机延时",
    6: "供暖风机延时",
    7: "供暖水泵延时",
    8: "供暖防短时循环",
    10: "生活热水需求",
    11: "热水风机预运行",
    13: "热水点火程序",
    14: "生活热水燃烧器工作",
    15: "热水水泵/风机延时",
    16: "热水风机延时",
    17: "热水水泵延时",
    20: "热水需求/储水罐启动",
    21: "储水罐风机预运行",
    22: "储水罐水泵预运行",
    23: "储水罐点火程序",
    24: "储水罐燃烧器工作",
    25: "储水罐水泵/风机延时",
    26: "储水罐风机延时",
    27: "储水罐水泵延时",
    28: "储水罐防短时循环",
    30: "温控器无供暖需求",
    31: "夏季模式",
    34: "防冻保护",
}
CATEGORY_LABELS: dict[str, str] = {
    "heating": "地暖/供暖",
    "dhw": "生活热水",
    "dhw_tank": "储水罐",
}
DHW_SETPOINT_KEYS = ("DHW_setpoint", "Current_DHW_Setpoint", "DHW_readSetPoint")
CH_WATER_SETPOINT_KEYS = ("CH_readSetPoint", "Flow_Temperature_Setpoint", "CH_Setpoint", "Heating_Water_Setpoint")
DHW_FLOW_KEYS = (
    "water_flow",
    "DHW_Inlet_Flow",
    "DHW_inlet_flow",
    "DHW_Flow",
    "DHW_flow",
    "DHWFlow",
    "DHW_flowRate",
    "dhw_inlet_flow",
    "dhwFlow",
    "Hot_Water_Flow",
    "hot_water_flow",
    "Water_Flow",
    "water_flow",
    "Flow_Rate",
    "flow_rate",
)


class AuthError(Exception):
    pass


def parse_s_code(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    text = str(value).strip().upper()
    for prefix in ("S.", "S"):
        if text.startswith(prefix):
            text = text[len(prefix) :]
            break
    text = text.strip()
    return int(text) if text.isdigit() else None


def as_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value).strip())
    except ValueError:
        return None


def as_int(value: Any) -> int | None:
    number = as_float(value)
    return int(number) if number is not None else None


def first_float(attrs: dict[str, Any], keys: tuple[str, ...]) -> float | None:
    for key in keys:
        number = as_float(attrs.get(key))
        if number is not None:
            return number
    return None


def load_config() -> dict[str, Any]:
    config: dict[str, Any] = {}
    if CONFIG_PATH.exists():
        try:
            config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            print(f"配置文件读取失败: {error}")
    username = os.getenv("VAILLANT_USERNAME") or config.get("username") or ""
    password = os.getenv("VAILLANT_PASSWORD") or config.get("password") or ""
    return {
        "demo": bool(config.get("demo", False)) or os.getenv("VAILLANT_DEMO") == "1",
        "username": str(username).strip(),
        "password": str(password),
        "device_id": str(config.get("device_id") or "").strip(),
        "host": os.getenv("VAILLANT_HOST") or str(config.get("host") or "127.0.0.1"),
        "port": int(os.getenv("VAILLANT_PORT") or config.get("port") or 8765),
        "tailscale_host": str(
            os.getenv("VAILLANT_TAILSCALE_HOST") or config.get("tailscale_host") or ""
        ).strip(),
    }


def tailscale_hosts() -> list[str]:
    """Return IPv4 addresses on Tailscale's 100.64.0.0/10 network."""
    found: list[str] = []
    try:
        infos = socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
    except OSError:
        return found
    for info in infos:
        ip = str(info[4][0])
        parts = ip.split(".")
        if len(parts) == 4 and parts[0] == "100":
            try:
                second = int(parts[1])
            except ValueError:
                continue
            if 64 <= second <= 127 and ip not in found:
                found.append(ip)
    return found


def read_config_file() -> dict[str, Any]:
    if not CONFIG_PATH.exists():
        return {}
    try:
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError) as error:
        print(f"配置文件读取失败: {error}")
        return {}


def normalize_utility(raw: Any) -> dict[str, dict[str, Any]]:
    source = raw if isinstance(raw, dict) else {}
    result: dict[str, dict[str, Any]] = {}
    for key in UTILITY_KEYS:
        item = source.get(key) if isinstance(source.get(key), dict) else {}
        merged = dict(UTILITY_DEFAULTS[key])
        for name, value in item.items():
            if name in merged:
                merged[name] = value
        merged["enabled"] = bool(merged["enabled"])
        merged["timeout"] = max(1, min(int(merged["timeout"] or 10), 60))
        merged["intervalMin"] = max(5, min(int(merged["intervalMin"] or 720), 10080))
        merged["method"] = str(merged["method"] or "GET").upper()
        result[key] = merged
    return result


def read_utility_config() -> dict[str, dict[str, Any]]:
    return normalize_utility(read_config_file().get("utility"))


def read_ui_config() -> dict[str, Any]:
    raw = read_config_file().get("ui")
    source = raw if isinstance(raw, dict) else {}
    return {"showUtility": bool(source.get("showUtility", False))}


def write_utility_config(payload: Any) -> dict[str, Any]:
    current = read_config_file()
    if isinstance(payload, dict) and isinstance(payload.get("utility"), dict):
        utility_payload: Any = payload.get("utility")
        ui_payload = payload.get("ui")
        show_utility = payload.get("showUtility")
    else:
        utility_payload = payload
        ui_payload = None
        show_utility = None
    if isinstance(ui_payload, dict) and "showUtility" in ui_payload:
        show_utility = ui_payload.get("showUtility")
    raw_ui = current.get("ui")
    ui_source = raw_ui if isinstance(raw_ui, dict) else {}
    current_show = bool(ui_source.get("showUtility", False))
    current["utility"] = normalize_utility(utility_payload)
    current["ui"] = {
        "showUtility": current_show if show_utility is None else bool(show_utility)
    }
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    temp = CONFIG_PATH.with_suffix(".json.tmp")
    temp.write_text(json.dumps(current, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temp, CONFIG_PATH)
    try:
        CONFIG_PATH.chmod(0o600)
    except OSError:
        pass
    return {"utility": read_utility_config(), "ui": read_ui_config()}


def config_view() -> dict[str, Any]:
    config = load_config()
    env_overrides = [
        name
        for name in (
            "VAILLANT_USERNAME",
            "VAILLANT_PASSWORD",
            "VAILLANT_DEMO",
            "VAILLANT_HOST",
            "VAILLANT_PORT",
            "VAILLANT_TAILSCALE_HOST",
        )
        if os.getenv(name)
    ]
    return {
        "username": config["username"],
        "hasPassword": bool(config["password"]),
        "deviceId": config["device_id"],
        "demo": config["demo"],
        "host": config["host"],
        "port": config["port"],
        "tailscaleHost": config["tailscale_host"],
        "envOverrides": env_overrides,
        "configPath": str(CONFIG_PATH),
    }


def write_config_file(payload: dict[str, Any]) -> dict[str, Any]:
    current = read_config_file()
    username = str(payload.get("username") or "").strip()
    supplied_password = str(payload.get("password") or "")
    password = supplied_password or str(current.get("password") or "")
    device_id = str(payload.get("deviceId") or payload.get("device_id") or "").strip()
    demo = bool(payload.get("demo", False))
    if not demo and (not username or not password):
        raise ValueError("请填写 Vaillant+ 账号和密码，或勾选演示模式")
    data = {
        "demo": demo,
        "username": username,
        "password": password,
        "device_id": device_id,
        "host": str(current.get("host") or "127.0.0.1"),
        "port": int(current.get("port") or 8765),
        "tailscale_host": str(current.get("tailscale_host") or ""),
        "utility": current.get("utility", {}),
        "ui": current.get("ui", {}),
    }
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    temp = CONFIG_PATH.with_suffix(".json.tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temp, CONFIG_PATH)
    try:
        CONFIG_PATH.chmod(0o600)
    except OSError:
        pass
    return config_view()


def test_account(username: str, password: str) -> list[dict[str, Any]]:
    username = username.strip()
    if not username or not password:
        raise ValueError("请输入账号和密码")
    result = cloud_login(username, password)
    devices = cloud_devices(result["access_token"])
    return [
        {
            "id": device["id"],
            "label": device.get("devAlias")
            or device.get("verboseName")
            or device.get("productName")
            or device["id"],
        }
        for device in devices
    ]


def load_cached_token(username: str) -> dict[str, Any] | None:
    if not TOKEN_PATH.exists():
        return None
    try:
        data = json.loads(TOKEN_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if data.get("username") != username or not data.get("access_token"):
        return None
    return data


def save_cached_token(username: str, payload: dict[str, Any]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    data = {
        "app_id": payload.get("app_id", APP_KEY),
        "username": username,
        "access_token": payload.get("access_token", ""),
        "uid": str(payload.get("user_id") or payload.get("uid") or ""),
    }
    TOKEN_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        TOKEN_PATH.chmod(0o600)
    except OSError:
        pass


def api_request(
    method: str,
    path: str,
    *,
    body: bytes | None = None,
    headers: dict[str, str] | None = None,
    token: str | None = None,
    timeout: int = 20,
) -> dict[str, Any]:
    request_headers = {
        "appkey": APP_KEY,
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
    }
    if token:
        request_headers["Authorization"] = f"Bearer {token}"
    if headers:
        request_headers.update(headers)
    conn = http.client.HTTPSConnection(API_HOST, timeout=timeout, context=ssl.create_default_context())
    try:
        conn.request(method, path, body=body, headers=request_headers)
        response = conn.getresponse()
        raw = response.read().decode("utf-8", errors="replace")
    finally:
        conn.close()
    if 400 <= response.status < 500 and token:
        raise AuthError(f"token rejected: HTTP {response.status}")
    if response.status != 200:
        raise RuntimeError(f"HTTP {response.status}: {raw[:200]}")
    try:
        return json.loads(raw)
    except json.JSONDecodeError as error:
        raise RuntimeError(f"invalid API JSON: {error}") from error


def cloud_login(username: str, password: str) -> dict[str, Any]:
    form = urllib.parse.urlencode(
        {"appkey": APP_KEY, "scope": "server", "username": username, "password": password}
    ).encode("utf-8")
    result = api_request(
        "POST",
        "/auth/oauth/token?grant_type=password",
        body=form,
        headers={
            "Authorization": f"Basic {APP_AUTH}",
            "Content-Type": "application/x-www-form-urlencoded",
        },
    )
    if result.get("code") != 200 or not result.get("access_token"):
        raise RuntimeError(f"login failed: code={result.get('code')} msg={result.get('msg')}")
    return result


def cloud_devices(token: str) -> list[dict[str, Any]]:
    path = "/app/device/getBindList?" + urllib.parse.urlencode(
        {"appKey": APP_KEY, "version": "1.0"}
    )
    result = api_request("GET", path, token=token)
    if result.get("code") != 200:
        raise RuntimeError(f"device list failed: code={result.get('code')} msg={result.get('msg')}")
    devices: list[dict[str, Any]] = []
    seen: set[str] = set()
    for home in result.get("data") or []:
        if not isinstance(home, dict):
            continue
        for key in ("allBindList", "shareBindList"):
            for entry in home.get(key) or []:
                device_id = entry.get("did")
                if not device_id or device_id in seen:
                    continue
                seen.add(device_id)
                devices.append(
                    {
                        "id": device_id,
                        "mac": entry.get("mac"),
                        "productKey": entry.get("productKey"),
                        "platform": entry.get("platform"),
                        "devAlias": entry.get("devAlias") or "",
                        "productName": entry.get("productName") or "",
                        "verboseName": entry.get("verboseName") or "",
                    }
                )
    return devices


def pick_device(devices: list[dict[str, Any]], preferred_id: str) -> dict[str, Any] | None:
    if preferred_id:
        for device in devices:
            if device["id"] == preferred_id:
                return device
    for device in devices:
        name = f"{device['verboseName']} {device['productName']} {device['devAlias']}".lower()
        if device.get("platform") == 1 or "gateway" in name or "familyconnect" in name:
            return device
    return devices[0] if devices else None


class Store:
    def __init__(self, path: Path) -> None:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        self.path = path
        with self.connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS samples (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    source TEXT NOT NULL,
                    s_code INTEGER,
                    raw_status TEXT,
                    category TEXT,
                    burning INTEGER,
                    ch_start_times INTEGER,
                    ch_work_time TEXT,
                    dhw_start_times INTEGER,
                    dhw_work_time TEXT,
                    modulation REAL,
                    flow_temperature REAL,
                    return_temperature REAL,
                    dhw_setpoint REAL,
                    dhw_read_setpoint REAL,
                    ch_water_setpoint REAL,
                    dhw_inlet_flow REAL,
                    room_temperature REAL,
                    outdoor_temperature REAL,
                    tank_temperature REAL,
                    pump_status INTEGER,
                    fan_status INTEGER,
                    triple_valve_status INTEGER,
                    dhw_switch INTEGER,
                    dhw_temperature REAL,
                    heating_enable INTEGER,
                    dhw_enable INTEGER,
                    raw_json TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_samples_ts ON samples(ts DESC);
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    category TEXT NOT NULL,
                    start_ts REAL NOT NULL,
                    end_ts REAL,
                    last_burn_ts REAL NOT NULL,
                    duration_min REAL,
                    confirmed_min REAL,
                    start_code INTEGER,
                    end_code INTEGER,
                    source TEXT NOT NULL,
                    note TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_events_start ON events(start_ts DESC);
                CREATE TABLE IF NOT EXISTS collector_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    level TEXT NOT NULL,
                    event TEXT NOT NULL,
                    message TEXT NOT NULL,
                    detail TEXT,
                    source TEXT NOT NULL DEFAULT 'collector'
                );
                CREATE INDEX IF NOT EXISTS idx_logs_ts ON collector_logs(ts DESC);
                CREATE INDEX IF NOT EXISTS idx_logs_source_ts ON collector_logs(source, ts DESC);
                CREATE TABLE IF NOT EXISTS utility_records (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    key TEXT NOT NULL,
                    date TEXT NOT NULL,
                    ts REAL NOT NULL,
                    usage REAL NOT NULL,
                    cost REAL,
                    unit TEXT,
                    note TEXT NOT NULL DEFAULT '',
                    source TEXT NOT NULL DEFAULT 'manual',
                    raw_json TEXT,
                    created_at REAL NOT NULL,
                    UNIQUE(key, date, source)
                );
                CREATE INDEX IF NOT EXISTS idx_utility_key_date ON utility_records(key, date DESC);
                """
            )
            existing = {row["name"] for row in conn.execute("PRAGMA table_info(samples)")}
            columns = {
                "dhw_setpoint": "REAL",
                "dhw_read_setpoint": "REAL",
                "ch_water_setpoint": "REAL",
                "dhw_inlet_flow": "REAL",
                "pump_status": "INTEGER",
                "fan_status": "INTEGER",
                "triple_valve_status": "INTEGER",
                "dhw_switch": "INTEGER",
                "dhw_temperature": "REAL",
            }
            for name, column_type in columns.items():
                if name not in existing:
                    conn.execute(
                        f"ALTER TABLE samples ADD COLUMN {name} {column_type}"
                    )
            log_columns = {
                row["name"] for row in conn.execute("PRAGMA table_info(collector_logs)")
            }
            if "source" not in log_columns:
                conn.execute(
                    "ALTER TABLE collector_logs ADD COLUMN source TEXT NOT NULL DEFAULT 'collector'"
                )

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    @staticmethod
    def _close_event(
        conn: sqlite3.Connection, row: sqlite3.Row, end_ts: float, end_code: int | None, note: str
    ) -> None:
        duration = max(0.0, end_ts - float(row["start_ts"])) / 60
        confirmed = max(0.0, float(row["last_burn_ts"]) - float(row["start_ts"])) / 60
        conn.execute(
            """
            UPDATE events
            SET end_ts = ?, end_code = ?, duration_min = ?, confirmed_min = ?, note = ?
            WHERE id = ?
            """,
            (end_ts, end_code, duration, confirmed, note, row["id"]),
        )

    def ingest(self, attrs: dict[str, Any], source: str = "cloud") -> dict[str, Any]:
        now = time.time()
        s_code = parse_s_code(attrs.get("burn_status"))
        category = BURN_CODES.get(s_code, (None, None))[0] if s_code is not None else None
        raw_status = None if attrs.get("burn_status") is None else str(attrs.get("burn_status"))
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO samples (
                    ts, source, s_code, raw_status, category, burning,
                    ch_start_times, ch_work_time, dhw_start_times, dhw_work_time,
                    modulation, flow_temperature, return_temperature,
                    dhw_setpoint, dhw_read_setpoint, ch_water_setpoint, dhw_inlet_flow,
                    room_temperature, outdoor_temperature, tank_temperature,
                    pump_status, fan_status, triple_valve_status, dhw_switch,
                    dhw_temperature, heating_enable, dhw_enable, raw_json
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    now,
                    source,
                    s_code,
                    raw_status,
                    category,
                    1 if category else 0,
                    as_int(attrs.get("CH_startTimes")),
                    None if attrs.get("CH_workTime") is None else str(attrs.get("CH_workTime")),
                    as_int(attrs.get("DHW_startTimes")),
                    None if attrs.get("DHW_workTime") is None else str(attrs.get("DHW_workTime")),
                    as_float(attrs.get("valueModulation_currentValue")),
                    as_float(attrs.get("Flow_temperature")),
                    as_float(attrs.get("return_temperature")),
                    first_float(attrs, DHW_SETPOINT_KEYS),
                    as_float(attrs.get("DHW_readSetPoint")),
                    first_float(attrs, CH_WATER_SETPOINT_KEYS),
                    first_float(attrs, DHW_FLOW_KEYS),
                    as_float(attrs.get("Room_Temperature")),
                    as_float(attrs.get("Outdoor_Temperature")),
                    as_float(attrs.get("Tank_temperature")),
                    as_int(attrs.get("pump_status")),
                    as_int(attrs.get("fan_status")),
                    as_int(attrs.get("tripleValve_status")),
                    as_int(attrs.get("DHW_switch")),
                    as_float(attrs.get("DHW_temperature")),
                    as_int(attrs.get("Heating_Enable")),
                    as_int(attrs.get("Enabled_DHW")),
                    json.dumps(attrs, ensure_ascii=False, default=str),
                ),
            )

            if s_code is None:
                return {"ts": now, "s_code": None, "category": None, "event": None}

            open_row = conn.execute(
                "SELECT * FROM events WHERE end_ts IS NULL ORDER BY start_ts DESC LIMIT 1"
            ).fetchone()
            event_action = None
            if category:
                if open_row is not None and open_row["category"] != category:
                    current = CATEGORY_LABELS.get(category, category)
                    self._close_event(conn, open_row, now, s_code, f"切换到{current}")
                    open_row = None
                if open_row is None:
                    cursor = conn.execute(
                        """
                        INSERT INTO events (
                            category, start_ts, last_burn_ts, start_code, source
                        ) VALUES (?,?,?,?,?)
                        """,
                        (category, now, now, s_code, source),
                    )
                    open_row = conn.execute(
                        "SELECT * FROM events WHERE id = ?", (cursor.lastrowid,)
                    ).fetchone()
                    event_action = "opened"
                else:
                    conn.execute(
                        "UPDATE events SET last_burn_ts = ?, end_code = ? WHERE id = ?",
                        (now, s_code, open_row["id"]),
                    )
                    event_action = "continued"
            elif open_row is not None:
                self._close_event(conn, open_row, now, s_code, "熄火")
                event_action = "closed"

            return {"ts": now, "s_code": s_code, "category": category, "event": event_action}

    @staticmethod
    def _row_event(row: sqlite3.Row, now: float) -> dict[str, Any]:
        end_ts = row["end_ts"] if row["end_ts"] is not None else now
        duration = row["duration_min"]
        if duration is None:
            duration = max(0.0, end_ts - float(row["start_ts"])) / 60
        confirmed = row["confirmed_min"]
        if confirmed is None:
            confirmed = max(0.0, float(row["last_burn_ts"]) - float(row["start_ts"])) / 60
        return {
            "id": row["id"],
            "category": row["category"],
            "categoryLabel": CATEGORY_LABELS.get(row["category"], row["category"]),
            "startTs": row["start_ts"],
            "endTs": row["end_ts"],
            "lastBurnTs": row["last_burn_ts"],
            "durationMin": round(float(duration), 1),
            "confirmedMin": round(float(confirmed), 1),
            "startCode": row["start_code"],
            "endCode": row["end_code"],
            "source": row["source"],
            "note": row["note"],
            "open": row["end_ts"] is None,
        }

    def events_since(self, since: float, limit: int) -> list[dict[str, Any]]:
        now = time.time()
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM events WHERE start_ts >= ? OR end_ts IS NULL ORDER BY start_ts DESC LIMIT ?",
                (since, limit),
            ).fetchall()
        return [self._row_event(row, now) for row in rows]

    def add_log(
        self,
        level: str,
        event: str,
        message: str,
        detail: Any = None,
        source: str = "collector",
    ) -> None:
        detail_text = None
        if detail is not None:
            try:
                detail_text = json.dumps(detail, ensure_ascii=False, default=str)
            except (TypeError, ValueError):
                detail_text = str(detail)
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO collector_logs (ts, level, event, message, detail, source)
                VALUES (?,?,?,?,?,?)
                """,
                (
                    time.time(),
                    str(level),
                    str(event),
                    str(message),
                    detail_text,
                    str(source),
                ),
            )

    def upsert_utility(
        self,
        key: str,
        date: str,
        usage: float,
        cost: float | None = None,
        unit: str = "",
        note: str = "",
        source: str = "manual",
        raw: Any = None,
    ) -> None:
        raw_text = None
        if raw is not None:
            try:
                raw_text = json.dumps(raw, ensure_ascii=False, default=str)
            except (TypeError, ValueError):
                raw_text = str(raw)
        now = time.time()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO utility_records
                    (key, date, ts, usage, cost, unit, note, source, raw_json, created_at)
                VALUES (?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(key, date, source) DO UPDATE SET
                    ts=excluded.ts, usage=excluded.usage, cost=excluded.cost,
                    unit=excluded.unit, note=excluded.note,
                    raw_json=excluded.raw_json, created_at=excluded.created_at
                """,
                (
                    str(key), str(date), now, float(usage), cost, unit, note,
                    source, raw_text, now,
                ),
            )

    def utility_records(
        self, key: str | None = None, days: int = 30, limit: int = 400
    ) -> list[dict[str, Any]]:
        since = time.time() - max(1, min(days, 366)) * 86400
        clauses = ["ts >= ?"]
        params: list[Any] = [since]
        if key:
            clauses.append("key = ?")
            params.append(key)
        with self.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT id, key, date, ts, usage, cost, unit, note, source, raw_json
                FROM utility_records
                WHERE {' AND '.join(clauses)}
                ORDER BY date DESC, id DESC
                LIMIT ?
                """,
                (*params, limit),
            ).fetchall()
        return [
            {
                "id": row["id"],
                "key": row["key"],
                "date": row["date"],
                "ts": row["ts"],
                "usage": row["usage"],
                "cost": row["cost"],
                "unit": row["unit"],
                "note": row["note"],
                "source": row["source"],
                "raw": row["raw_json"],
            }
            for row in rows
        ]

    def utility_summary(self, key: str, days: int = 30) -> dict[str, Any]:
        records = self.utility_records(key, days, 1000)
        month_prefix = datetime.now().strftime("%Y-%m")
        month = [r for r in records if str(r["date"]).startswith(month_prefix)]
        return {
            "latest": records[0] if records else None,
            "monthUsage": round(sum(float(r["usage"]) for r in month), 2),
            "monthCost": round(
                sum(float(r["cost"]) for r in month if r["cost"] is not None), 2
            ),
            "days": len(records),
            "records": records,
        }

    def delete_utility_record(self, record_id: int) -> int:
        with self.connect() as conn:
            cursor = conn.execute(
                "DELETE FROM utility_records WHERE id = ?", (int(record_id),)
            )
            return cursor.rowcount

    @staticmethod
    def _log_where(
        start: float,
        end: float,
        level: str | None = None,
        source: str | None = None,
        keyword: str | None = None,
    ) -> tuple[str, list[Any]]:
        clauses = ["ts >= ?", "ts <= ?"]
        params: list[Any] = [start, end]
        if level:
            clauses.append("level = ?")
            params.append(level)
        if source:
            clauses.append("source = ?")
            params.append(source)
        if keyword:
            needle = str(keyword).strip().lower()
            if needle:
                clauses.append(
                    "(instr(lower(message), ?) > 0 OR instr(lower(event), ?) > 0 "
                    "OR instr(lower(COALESCE(detail, '')), ?) > 0)"
                )
                params.extend([needle, needle, needle])
        return " AND ".join(clauses), params

    def query_logs(
        self,
        start: float,
        end: float,
        level: str | None = None,
        source: str | None = None,
        keyword: str | None = None,
        limit: int = 300,
    ) -> dict[str, Any]:
        where, params = self._log_where(start, end, level, source, keyword)
        with self.connect() as conn:
            total = conn.execute(
                f"SELECT COUNT(*) AS n FROM collector_logs WHERE {where}", params
            ).fetchone()["n"]
            bounds = conn.execute(
                f"SELECT MIN(ts) AS lo, MAX(ts) AS hi FROM collector_logs WHERE {where}",
                params,
            ).fetchone()
            rows = conn.execute(
                f"""
                SELECT id, ts, level, event, message, detail, source
                FROM collector_logs
                WHERE {where}
                ORDER BY ts DESC, id DESC
                LIMIT ?
                """,
                (*params, limit),
            ).fetchall()
            facet_levels = conn.execute(
                "SELECT DISTINCT level FROM collector_logs"
            ).fetchall()
            facet_sources = conn.execute(
                "SELECT DISTINCT source FROM collector_logs"
            ).fetchall()
        levels = sorted({r["level"] for r in facet_levels if r["level"]})
        sources = sorted({r["source"] for r in facet_sources if r["source"]})
        return {
            "logs": [
                {
                    "id": row["id"],
                    "ts": row["ts"],
                    "level": row["level"],
                    "event": row["event"],
                    "message": row["message"],
                    "detail": row["detail"],
                    "source": row["source"],
                }
                for row in rows
            ],
            "total": total,
            "oldestTs": bounds["lo"],
            "newestTs": bounds["hi"],
            "levels": levels,
            "sources": sources,
        }

    def cleanup_logs(
        self,
        before_ts: float,
        level: str | None = None,
        source: str | None = None,
    ) -> int:
        clauses = ["ts < ?"]
        params: list[Any] = [before_ts]
        if level:
            clauses.append("level = ?")
            params.append(level)
        if source:
            clauses.append("source = ?")
            params.append(source)
        with self.connect() as conn:
            cursor = conn.execute(
                f"DELETE FROM collector_logs WHERE {' AND '.join(clauses)}", params
            )
            return cursor.rowcount

    POINT_KEYS = (
        "sCode",
        "flowTemp",
        "returnTemp",
        "tankTemp",
        "dhwFlow",
        "pump",
        "fan",
        "valve",
        "dhwSwitch",
        "dhwTemp",
    )

    @classmethod
    def _build_points(cls, rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
        latest: dict[str, Any] = {}
        points: list[dict[str, Any]] = []
        for row in rows:
            try:
                attrs = json.loads(row["raw_json"] or "{}")
            except json.JSONDecodeError:
                attrs = {}
            if not isinstance(attrs, dict):
                attrs = {}
            values: dict[str, Any] = {
                "sCode": row["s_code"]
                if row["s_code"] is not None
                else parse_s_code(attrs.get("burn_status")),
                "flowTemp": row["flow_temperature"]
                if row["flow_temperature"] is not None
                else as_float(attrs.get("Flow_temperature")),
                "returnTemp": row["return_temperature"]
                if row["return_temperature"] is not None
                else as_float(attrs.get("return_temperature")),
                "tankTemp": row["tank_temperature"]
                if row["tank_temperature"] is not None
                else as_float(attrs.get("Tank_temperature")),
                "dhwFlow": row["dhw_inlet_flow"]
                if row["dhw_inlet_flow"] is not None
                else first_float(attrs, DHW_FLOW_KEYS),
                "pump": row["pump_status"]
                if row["pump_status"] is not None
                else as_int(attrs.get("pump_status")),
                "fan": row["fan_status"]
                if row["fan_status"] is not None
                else as_int(attrs.get("fan_status")),
                "valve": row["triple_valve_status"]
                if row["triple_valve_status"] is not None
                else as_int(attrs.get("tripleValve_status")),
                "dhwSwitch": row["dhw_switch"]
                if row["dhw_switch"] is not None
                else as_int(attrs.get("DHW_switch")),
                "dhwTemp": row["dhw_temperature"]
                if row["dhw_temperature"] is not None
                else as_float(attrs.get("DHW_temperature")),
            }
            for key in cls.POINT_KEYS:
                if values[key] is not None:
                    latest[key] = values[key]
            point: dict[str, Any] = {"ts": row["ts"]}
            for key in cls.POINT_KEYS:
                point[key] = latest.get(key)
            s_code = point["sCode"]
            point["burning"] = s_code in BURN_CODES if s_code is not None else None
            point["chBurning"] = s_code == 4 if s_code is not None else None
            point["dhwBurning"] = s_code in (14, 24) if s_code is not None else None
            points.append(point)
        return points

    @staticmethod
    def _range_stats(
        points: list[dict[str, Any]],
        events: list[dict[str, Any]],
        start: float,
        end: float,
    ) -> dict[str, Any]:
        pump_on_sec = 0.0
        flow_liters = 0.0
        pump_flips: list[tuple[float, bool]] = []
        previous_pump: Any = None
        for point in points:
            pump = point["pump"]
            if pump is not None and pump != previous_pump:
                pump_flips.append((point["ts"], bool(pump)))
                previous_pump = pump
        for index, (ts, on) in enumerate(pump_flips):
            next_ts = pump_flips[index + 1][0] if index + 1 < len(pump_flips) else end
            seg_start = max(ts, start)
            seg_end = min(next_ts, end)
            if on and seg_end > seg_start:
                pump_on_sec += seg_end - seg_start

        prev_ts: float | None = None
        prev_flow: float | None = None
        for point in points:
            ts = point["ts"]
            if prev_ts is not None:
                dt = min(ts - prev_ts, 300)
                if dt > 0 and prev_flow is not None and prev_flow > 0:
                    flow_liters += prev_flow * dt / 60.0
            prev_ts, prev_flow = ts, point["dhwFlow"]
        if prev_ts is not None and end > prev_ts:
            dt = min(end - prev_ts, 300)
            if prev_flow is not None and prev_flow > 0:
                flow_liters += prev_flow * dt / 60.0

        ch_count = 0
        ch_min = 0.0
        dhw_count = 0
        dhw_min = 0.0
        for event in events:
            ev_start = max(event["startTs"], start)
            ev_end = min(event["endTs"] if event["endTs"] is not None else end, end)
            overlap = max(0.0, ev_end - ev_start) / 60.0
            duration = min(float(event["durationMin"]), overlap) if overlap else 0.0
            if event["category"] == "heating":
                ch_count += 1
                ch_min += duration
            elif event["category"] in ("dhw", "dhw_tank"):
                dhw_count += 1
                dhw_min += duration
        return {
            "chIgnitions": ch_count,
            "chBurnMin": round(ch_min, 1),
            "pumpOnMin": round(pump_on_sec / 60.0, 1),
            "dhwFlowLiters": round(flow_liters, 2),
            "dhwBurnMin": round(dhw_min, 1),
        }

    def timeseries(
        self, start: float, end: float, limit: int = 10000, max_points: int = 3000
    ) -> dict[str, Any]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT ts, s_code, flow_temperature, return_temperature, tank_temperature,
                       dhw_inlet_flow, pump_status, fan_status, triple_valve_status,
                       dhw_switch, dhw_temperature, raw_json
                FROM samples
                WHERE ts >= ? AND ts <= ?
                ORDER BY ts ASC
                LIMIT ?
                """,
                (start, end, limit),
            ).fetchall()
            event_rows = conn.execute(
                """
                SELECT * FROM events
                WHERE start_ts <= ? AND (end_ts IS NULL OR end_ts >= ?)
                ORDER BY start_ts ASC
                LIMIT 500
                """,
                (end, start),
            ).fetchall()

        points = self._build_points(rows)
        pump_events: list[dict[str, Any]] = []
        previous_pump: Any = None
        for point in points:
            pump = point["pump"]
            if pump is not None and pump != previous_pump:
                pump_events.append({"ts": point["ts"], "on": bool(pump)})
                previous_pump = pump

        events = [self._row_event(row, end) for row in event_rows]
        stats = self._range_stats(points, events, start, end)

        if len(points) > max_points:
            step = (len(points) + max_points - 1) // max_points
            trimmed = points[::step]
            if trimmed and trimmed[-1]["ts"] != points[-1]["ts"]:
                trimmed.append(points[-1])
            points = trimmed

        return {
            "start": start,
            "end": end,
            "points": points,
            "events": events,
            "pumpEvents": pump_events,
            "stats": stats,
            "sampleCount": len(rows),
            "truncated": len(rows) > max_points,
        }

    def summary(self) -> dict[str, Any]:
        now = time.time()
        local = datetime.now()
        today_start = local.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        week_start = now - 7 * 86400
        with self.connect() as conn:
            open_row = conn.execute(
                "SELECT * FROM events WHERE end_ts IS NULL ORDER BY start_ts DESC LIMIT 1"
            ).fetchone()
            last_sample = conn.execute("SELECT * FROM samples ORDER BY id DESC LIMIT 1").fetchone()
            sample_rows = conn.execute(
                "SELECT ts, raw_json FROM samples ORDER BY id DESC LIMIT 300"
            ).fetchall()
            today_rows = conn.execute(
                "SELECT * FROM events WHERE start_ts >= ? ORDER BY start_ts", (today_start,)
            ).fetchall()
            week_rows = conn.execute(
                "SELECT * FROM events WHERE start_ts >= ? ORDER BY start_ts", (week_start,)
            ).fetchall()
            today_samples = conn.execute(
                """
                SELECT ts, s_code, flow_temperature, return_temperature, tank_temperature,
                       dhw_inlet_flow, pump_status, fan_status, triple_valve_status,
                       dhw_switch, dhw_temperature, raw_json
                FROM samples WHERE ts >= ? AND ts <= ?
                ORDER BY ts ASC
                """,
                (today_start, now),
            ).fetchall()
            week_samples = conn.execute(
                """
                SELECT ts, s_code, flow_temperature, return_temperature, tank_temperature,
                       dhw_inlet_flow, pump_status, fan_status, triple_valve_status,
                       dhw_switch, dhw_temperature, raw_json
                FROM samples WHERE ts >= ? AND ts <= ?
                ORDER BY ts ASC
                """,
                (week_start, now),
            ).fetchall()

        stats: dict[str, dict[str, dict[str, float]]] = {}
        today_events = [self._row_event(row, now) for row in today_rows]
        week_events = [self._row_event(row, now) for row in week_rows]
        for key, rows, events in (
            ("today", today_rows, today_events),
            ("week", week_rows, week_events),
        ):
            stats[key] = {
                category: {"count": 0, "totalMin": 0.0, "closedCount": 0}
                for category in CATEGORY_LABELS
            }
            for index, row in enumerate(rows):
                bucket = stats[key].get(row["category"])
                if bucket is None:
                    continue
                event = events[index]
                bucket["count"] += 1
                bucket["totalMin"] += event["durationMin"]
                if not event["open"]:
                    bucket["closedCount"] += 1
            for bucket in stats[key].values():
                bucket["totalMin"] = round(bucket["totalMin"], 1)

        today_points = self._build_points(today_samples)
        stats["today"]["range"] = self._range_stats(today_points, today_events, today_start, now)
        week_points = self._build_points(week_samples)
        stats["week"]["range"] = self._range_stats(week_points, week_events, week_start, now)

        merged_attrs: dict[str, Any] = {}
        merged_ts: dict[str, float] = {}
        for sample in sample_rows:
            try:
                attrs = json.loads(sample["raw_json"] or "{}")
            except json.JSONDecodeError:
                continue
            if not isinstance(attrs, dict):
                continue
            for key, value in attrs.items():
                if value is None or (isinstance(value, str) and not value.strip()):
                    continue
                if key not in merged_attrs:
                    merged_attrs[key] = value
                    merged_ts[key] = float(sample["ts"])

        current = self._row_event(open_row, now) if open_row is not None else None
        last = None
        if last_sample is not None:
            s_code = parse_s_code(merged_attrs.get("burn_status"))
            if s_code is None:
                s_code = last_sample["s_code"]
            last = {
                "ts": last_sample["ts"],
                "source": last_sample["source"],
                "sCode": s_code,
                "sLabel": CODE_LABELS.get(s_code, "未知状态") if s_code is not None else "无数据",
                "category": BURN_CODES.get(s_code, (None, None))[0] if s_code is not None else None,
                "modulation": first_float(merged_attrs, ("valueModulation_currentValue",))
                if "valueModulation_currentValue" in merged_attrs
                else last_sample["modulation"],
                "flowTemperature": first_float(merged_attrs, ("Flow_temperature",)),
                "returnTemperature": first_float(merged_attrs, ("return_temperature",)),
                "chSupplyTemperature": first_float(merged_attrs, ("Flow_temperature",)),
                "chReturnTemperature": first_float(merged_attrs, ("return_temperature",)),
                "dhwSetpoint": first_float(merged_attrs, DHW_SETPOINT_KEYS),
                "dhwReadSetpoint": first_float(merged_attrs, ("DHW_readSetPoint",)),
                "chWaterSetpoint": first_float(merged_attrs, CH_WATER_SETPOINT_KEYS),
                "dhwInletFlow": first_float(merged_attrs, DHW_FLOW_KEYS),
                "roomTemperature": first_float(merged_attrs, ("Room_Temperature", "indoor_temperature")),
                "outdoorTemperature": first_float(merged_attrs, ("Outdoor_Temperature",)),
                "tankTemperature": first_float(merged_attrs, ("Tank_temperature",)),
                "chStartTimes": as_int(merged_attrs.get("CH_startTimes"))
                if "CH_startTimes" in merged_attrs
                else last_sample["ch_start_times"],
                "dhwStartTimes": as_int(merged_attrs.get("DHW_startTimes"))
                if "DHW_startTimes" in merged_attrs
                else last_sample["dhw_start_times"],
                "chWorkTime": merged_attrs.get("CH_workTime", last_sample["ch_work_time"]),
                "dhwWorkTime": merged_attrs.get("DHW_workTime", last_sample["dhw_work_time"]),
                "attributeTimes": {
                    key: merged_ts.get(key)
                    for key in (
                        "burn_status",
                        "DHW_setpoint",
                        "CH_readSetPoint",
                        "Flow_Temperature_Setpoint",
                        "water_flow",
                        "Flow_temperature",
                        "return_temperature",
                    )
                    if key in merged_attrs
                },
            }

        return {
            "stats": stats,
            "current": current,
            "lastSample": last,
            "recentEvents": self.events_since(now - 7 * 86400, 30),
        }


class CollectorLogger:
    """采集日志同时写入 SQLite 和本地文本文件，供页面与人工排查使用。"""

    def __init__(self, store: Store) -> None:
        self.store = store
        self.lock = threading.Lock()

    def log(
        self,
        level: str,
        event: str,
        message: str,
        detail: Any = None,
        quiet: bool = False,
        source: str = "collector",
    ) -> None:
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        line = f"[{stamp}] {level} {event}: {message}"
        if detail is not None:
            try:
                line += " " + json.dumps(detail, ensure_ascii=False, default=str)
            except (TypeError, ValueError):
                line += " " + str(detail)
        with self.lock:
            try:
                self.store.add_log(level, event, message, detail, source=source)
            except Exception as error:
                line += f" [日志入库失败: {error}]"
            try:
                DATA_DIR.mkdir(parents=True, exist_ok=True)
                with LOG_PATH.open("a", encoding="utf-8") as handle:
                    handle.write(line + "\n")
            except OSError:
                pass
            if not quiet:
                print(line, flush=True)


class RuntimeState:
    def __init__(self, demo: bool) -> None:
        self.demo = demo
        self.status = "demo" if demo else "starting"
        self.last_error = ""
        self.last_update = 0.0
        self.device_label = ""
        self.device_id = ""
        self.lock = threading.Lock()


def lookup_path(data: Any, path: str) -> Any:
    if not path:
        return data
    current = data
    for part in str(path).split("."):
        if isinstance(current, dict):
            current = current.get(part)
        elif isinstance(current, list) and part.isdigit():
            index = int(part)
            current = current[index] if index < len(current) else None
        else:
            return None
        if current is None:
            return None
    return current


def normalize_utility_date(value: Any) -> str:
    if value is None or value == "":
        return datetime.now().strftime("%Y-%m-%d")
    if isinstance(value, (int, float)):
        timestamp = float(value)
        if timestamp > 1e11:
            timestamp /= 1000
        return datetime.fromtimestamp(timestamp).strftime("%Y-%m-%d")
    text = str(value).strip()
    digits = "".join(char for char in text if char.isdigit())
    if len(digits) >= 8:
        try:
            return datetime.strptime(digits[:8], "%Y%m%d").strftime("%Y-%m-%d")
        except ValueError:
            pass
    try:
        return datetime.fromisoformat(text[:10]).strftime("%Y-%m-%d")
    except ValueError:
        return datetime.now().strftime("%Y-%m-%d")


def fetch_utility(cfg: dict[str, Any]) -> dict[str, Any]:
    url = str(cfg.get("url") or "").strip()
    if not url:
        raise ValueError("未配置接口地址")
    method = str(cfg.get("method") or "GET").upper()
    try:
        headers = json.loads(str(cfg.get("headers") or "{}"))
        if not isinstance(headers, dict):
            raise ValueError("请求头必须是 JSON 对象")
    except json.JSONDecodeError as error:
        raise ValueError("请求头 JSON 格式错误：" + str(error)) from error
    body_text = str(cfg.get("body") or "")
    body = body_text.encode("utf-8") if method in ("POST", "PUT", "PATCH") else None
    if body is not None and "Content-Type" not in headers:
        headers["Content-Type"] = "application/json; charset=utf-8"
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    with urllib.request.urlopen(request, timeout=int(cfg.get("timeout") or 10)) as response:
        payload = response.read().decode("utf-8", errors="replace")
    try:
        data = json.loads(payload)
    except json.JSONDecodeError as error:
        raise ValueError("接口返回的不是合法 JSON：" + str(error)) from error
    usage = lookup_path(data, str(cfg.get("usagePath") or ""))
    if usage is None:
        raise ValueError("按用量字段路径未取到数值")
    try:
        usage_value = float(usage)
    except (TypeError, ValueError) as error:
        raise ValueError("用量字段不是数值：" + str(usage)) from error
    cost = lookup_path(data, str(cfg.get("costPath") or "")) if cfg.get("costPath") else None
    cost_value = None
    if cost is not None:
        try:
            cost_value = float(cost)
        except (TypeError, ValueError):
            cost_value = None
    date_value = (
        lookup_path(data, str(cfg.get("datePath") or "")) if cfg.get("datePath") else None
    )
    return {
        "date": normalize_utility_date(date_value),
        "usage": usage_value,
        "cost": cost_value,
        "raw": data,
    }


class UtilityPoller(threading.Thread):
    """按页面配置定时拉取电力/燃气用量；配置修改后下一轮自动生效。"""

    def __init__(self, store: Store, logger: CollectorLogger) -> None:
        super().__init__(daemon=True, name="utility-poller")
        self.store = store
        self.logger = logger
        self.stop_event = threading.Event()
        self.last_run: dict[str, float] = {}
        self.last_error: dict[str, str] = {}

    def run(self) -> None:
        while not self.stop_event.wait(30):
            config = read_utility_config()
            now = time.time()
            for key in UTILITY_KEYS:
                item = config[key]
                if not item["enabled"] or item["mode"] != "http" or not item["url"]:
                    self.last_error.pop(key, None)
                    continue
                interval = int(item["intervalMin"]) * 60
                if now - self.last_run.get(key, 0) < interval:
                    continue
                self.last_run[key] = now
                try:
                    record = fetch_utility(item)
                    self.store.upsert_utility(
                        key,
                        record["date"],
                        record["usage"],
                        record["cost"],
                        str(item["unit"]),
                        "自动采集",
                        "http",
                        record["raw"],
                    )
                    if self.last_error.pop(key, None):
                        self.logger.log(
                            "INFO",
                            "utility_recovered",
                            f"{item['name']} 恢复采集",
                            source="utility",
                        )
                except Exception as error:
                    message = str(error)
                    if self.last_error.get(key) != message:
                        self.logger.log(
                            "WARN",
                            "utility_fetch_failed",
                            f"{item['name']} 拉取失败: {message}",
                            source="utility",
                        )
                        self.last_error[key] = message

    def stop(self) -> None:
        self.stop_event.set()


def ingest_attrs(
    store: Store,
    state: RuntimeState,
    attrs: dict[str, Any],
    source: str,
    logger: CollectorLogger | None = None,
) -> None:
    if not isinstance(attrs, dict) or not attrs:
        return
    result = store.ingest(attrs, source)
    with state.lock:
        state.last_update = result["ts"]
    if logger is not None and source == "cloud":
        logger.log(
            "INFO",
            "cloud_push",
            "收到云端推送 S." + str(result["s_code"]),
            {"keys": sorted(attrs.keys()), "event": result["event"]},
            quiet=True,
        )
    if result["event"] in ("opened", "closed"):
        code = result["s_code"]
        action = "点火" if result["event"] == "opened" else "熄火"
        message = f"{action} S.{code} {CODE_LABELS.get(code, '')}"
        if logger is not None:
            logger.log("INFO", "burner_event", message)
        else:
            print(f"[{datetime.now():%H:%M:%S}] {message}")


class WebSocketClient:
    def __init__(
        self,
        token: str,
        device: dict[str, Any],
        on_attrs: Callable[[dict[str, Any]], None],
        stop_event: threading.Event,
        logger: CollectorLogger | None = None,
    ) -> None:
        self.token = token
        self.device = device
        self.on_attrs = on_attrs
        self.stop_event = stop_event
        self.logger = logger
        self.sock: ssl.SSLSocket | None = None
        self.buffer = b""
        self.send_lock = threading.Lock()
        self.conn_stop = threading.Event()
        self.heartbeat: threading.Thread | None = None

    def _log(
        self, level: str, event: str, message: str, detail: Any = None, quiet: bool = False
    ) -> None:
        if self.logger is not None:
            self.logger.log(level, event, message, detail, quiet=quiet)

    def stop(self) -> None:
        self.conn_stop.set()
        sock = self.sock
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    def _read_exact(self, sock: ssl.SSLSocket, size: int) -> bytes:
        while len(self.buffer) < size:
            chunk = sock.recv(65536)
            if not chunk:
                raise ConnectionError("websocket closed")
            self.buffer += chunk
        data, self.buffer = self.buffer[:size], self.buffer[size:]
        return data

    def _send_frame(self, sock: ssl.SSLSocket, payload: bytes, opcode: int = 0x1) -> None:
        mask = os.urandom(4)
        length = len(payload)
        header = bytearray([0x80 | opcode])
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack(">H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack(">Q", length))
        masked = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
        with self.send_lock:
            sock.sendall(bytes(header) + mask + masked)

    def _send_json(self, sock: ssl.SSLSocket, message: dict[str, Any]) -> None:
        self._send_frame(sock, json.dumps(message, ensure_ascii=False).encode("utf-8"))

    def _recv_frame(self, sock: ssl.SSLSocket) -> tuple[int, bytes]:
        first, second = self._read_exact(sock, 2)
        opcode = first & 0x0F
        masked = bool(second & 0x80)
        length = second & 0x7F
        if length == 126:
            length = struct.unpack(">H", self._read_exact(sock, 2))[0]
        elif length == 127:
            length = struct.unpack(">Q", self._read_exact(sock, 8))[0]
        mask = self._read_exact(sock, 4) if masked else b""
        payload = self._read_exact(sock, length) if length else b""
        if mask:
            payload = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
        return opcode, payload

    def _heartbeat(self, sock: ssl.SSLSocket) -> None:
        while not self.conn_stop.wait(20) and not self.stop_event.is_set():
            try:
                self._send_json(sock, {"type": "ping"})
            except OSError as error:
                self._log("WARN", "heartbeat_failed", f"心跳发送失败: {error}")
                break

    def run(self) -> None:
        self._log("INFO", "ws_connecting", f"连接云端 WebSocket {API_HOST}:443")
        raw_socket = socket.create_connection((API_HOST, 443), timeout=20)
        context = ssl.create_default_context()
        sock = context.wrap_socket(raw_socket, server_hostname=API_HOST)
        self.sock = sock
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        handshake = (
            f"GET /monitor/ws/app HTTP/1.1\r\n"
            f"Host: {API_HOST}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            f"Authorization: Bearer {self.token}\r\n"
            f"User-Agent: {USER_AGENT}\r\n\r\n"
        )
        sock.sendall(handshake.encode("ascii"))
        response = b""
        while b"\r\n\r\n" not in response:
            chunk = sock.recv(4096)
            if not chunk:
                raise ConnectionError("websocket handshake closed")
            response += chunk
        head, self.buffer = response.split(b"\r\n\r\n", 1)
        status_line = head.split(b"\r\n", 1)[0].decode("ascii", errors="replace")
        if " 101 " not in status_line:
            self._log("WARN", "ws_handshake_failed", status_line)
            if " 401 " in status_line or " 424 " in status_line:
                raise AuthError("websocket token rejected")
            raise ConnectionError(f"websocket handshake failed: {status_line}")
        self._log("INFO", "ws_connected", f"WebSocket 握手成功: {status_line.strip()}")
        # 云端遥测约每 1-2 分钟才推送一次；20 秒读超时会把正常静默误判成断线。
        # 握手阶段保留超时，长连接改为阻塞读，由 Collector.watchdog 负责静默检测。
        sock.settimeout(None)

        self._send_json(
            sock,
            {
                "type": "msg",
                "productKey": self.device.get("productKey"),
                "mac": self.device.get("mac"),
                "did": self.device.get("id"),
            },
        )
        self._log(
            "INFO",
            "ws_subscribed",
            "已订阅设备遥测",
            {"deviceId": self.device.get("id")},
        )
        self.heartbeat = threading.Thread(target=self._heartbeat, args=(sock,), daemon=True)
        self.heartbeat.start()

        fragments: list[bytes] = []
        while not self.stop_event.is_set() and not self.conn_stop.is_set():
            opcode, payload = self._recv_frame(sock)
            if opcode == 0x8:
                self._log("WARN", "ws_close_frame", "云端发送 WebSocket 关闭帧", {"payload": payload.decode("utf-8", errors="replace")[:200]})
                break
            if opcode == 0x9:
                self._send_frame(sock, payload, opcode=0xA)
                continue
            if opcode == 0xA:
                continue
            if opcode == 0x0:
                fragments.append(payload)
                continue
            if opcode in (0x1, 0x2):
                data = b"".join(fragments) + payload
                fragments.clear()
                try:
                    message = json.loads(data.decode("utf-8", errors="replace"))
                except json.JSONDecodeError:
                    continue
                if message.get("type") == "2" and message.get("did") == self.device.get("id"):
                    self.on_attrs(message.get("data") or {})
        self.stop()


class Collector(threading.Thread):
    def __init__(
        self,
        store: Store,
        state: RuntimeState,
        config: dict[str, Any],
        logger: CollectorLogger | None = None,
    ) -> None:
        super().__init__(daemon=True)
        self.store = store
        self.state = state
        self.config = config
        self.logger = logger or CollectorLogger(store)
        self.stop_event = threading.Event()
        self.ws: WebSocketClient | None = None
        self.last_data_ts = 0.0
        self.connected_at = 0.0
        self.watchdog_reason = ""
        self.watchdog_thread: threading.Thread | None = None

    def watchdog(self) -> None:
        """云端半开连接不会抛错，只会静默；超时后强制重连。"""
        while not self.stop_event.wait(15):
            now = time.time()
            if self.ws is None or self.last_data_ts <= 0:
                continue
            silent = now - self.last_data_ts
            if silent < DATA_STALL_SECONDS:
                continue
            self.watchdog_reason = f"云端 {silent:.0f} 秒无新推送"
            self.logger.log(
                "WARN",
                "data_stall",
                self.watchdog_reason + "，主动重连",
                {"thresholdSec": int(DATA_STALL_SECONDS)},
            )
            with self.state.lock:
                self.state.status = "reconnecting"
                self.state.last_error = self.watchdog_reason
            self.ws.stop()

    def stop(self) -> None:
        self.stop_event.set()
        if self.ws is not None:
            self.ws.stop()

    @staticmethod
    def _wait(stop_event: threading.Event, seconds: float) -> bool:
        return stop_event.wait(seconds)

    def demo(self) -> None:
        common = {
            "Current_DHW_Setpoint": 50.0,
            "DHW_readSetPoint": 50.0,
            "Flow_Temperature_Setpoint": 40.0,
            "DHW_Inlet_Flow": 7.5,
        }
        sequence: list[tuple[float, dict[str, Any]]] = [
            (0.5, {"burn_status": 0, "Flow_temperature": 31.0, "return_temperature": 28.0, "valueModulation_currentValue": 0}),
            (1.5, {"burn_status": 3, "Flow_temperature": 34.0, "return_temperature": 29.0, "valueModulation_currentValue": 10}),
            (2.0, {"burn_status": 4, "Flow_temperature": 42.0, "return_temperature": 34.0, "valueModulation_currentValue": 62}),
            (3.0, {"burn_status": 4, "Flow_temperature": 45.0, "return_temperature": 36.0, "valueModulation_currentValue": 31}),
            (1.5, {"burn_status": 7, "Flow_temperature": 44.0, "return_temperature": 37.0, "valueModulation_currentValue": 1}),
            (2.0, {"burn_status": 14, "Flow_temperature": 52.0, "return_temperature": 38.0, "valueModulation_currentValue": 100}),
            (1.5, {"burn_status": 15, "Flow_temperature": 50.0, "return_temperature": 39.0, "valueModulation_currentValue": 1}),
            (2.0, {"burn_status": 30, "Flow_temperature": 38.0, "return_temperature": 33.0, "valueModulation_currentValue": 0}),
        ]
        sequence = [(delay, {**common, **attrs}) for delay, attrs in sequence]
        with self.state.lock:
            self.state.device_label = "演示设备"
            self.state.status = "demo"
            self.state.last_error = ""
        while not self.stop_event.is_set():
            for delay, attrs in sequence:
                if self._wait(self.stop_event, delay):
                    return
                ingest_attrs(self.store, self.state, attrs, "demo")

    def run(self) -> None:
        if self.config["demo"]:
            self.demo()
            return
        username, password = self.config["username"], self.config["password"]
        if not username or not password:
            with self.state.lock:
                self.state.status = "need_config"
                self.state.last_error = "未配置 Vaillant+ 账号：请点击页面右上角「账号设置」填写"
            self.logger.log("WARN", "need_config", self.state.last_error)
            return

        if self.watchdog_thread is None:
            self.watchdog_thread = threading.Thread(
                target=self.watchdog, name="cloud-watchdog", daemon=True
            )
            self.watchdog_thread.start()

        cached = load_cached_token(username)
        token = cached.get("access_token", "") if cached else ""
        if token:
            self.logger.log("INFO", "token_cache", "使用本地缓存令牌")
        else:
            self.logger.log("INFO", "login", "登录 Vaillant+ 云账号")
            try:
                result = cloud_login(username, password)
                token = result["access_token"]
                save_cached_token(username, result)
                self.logger.log("INFO", "login_ok", "登录成功，已缓存令牌")
            except Exception as error:
                with self.state.lock:
                    self.state.status = "error"
                    self.state.last_error = f"登录失败: {error}"
                self.logger.log("ERROR", "login_failed", self.state.last_error, {"type": type(error).__name__})
                return

        try:
            devices = cloud_devices(token)
            device = pick_device(devices, self.config["device_id"])
            if device is None:
                raise RuntimeError("账号下未找到设备")
            with self.state.lock:
                self.state.device_label = device["devAlias"] or device["verboseName"] or device["id"]
                self.state.device_id = device["id"]
            self.logger.log(
                "INFO",
                "device_selected",
                f"已选择设备: {self.state.device_label} ({device['id']})",
            )
        except AuthError:
            self.logger.log("WARN", "device_auth_retry", "设备列表读取被拒绝，重新登录")
            token = self.relogin(username, password)
            devices = cloud_devices(token)
            device = pick_device(devices, self.config["device_id"])
        except Exception as error:
            with self.state.lock:
                self.state.status = "error"
                self.state.last_error = f"读取设备列表失败: {error}"
            self.logger.log("ERROR", "device_list_failed", self.state.last_error, {"type": type(error).__name__})
            return

        retry = 2.0
        while not self.stop_event.is_set():
            with self.state.lock:
                self.state.status = "reconnecting"
            self.logger.log("INFO", "reconnecting", f"准备连接云端遥测，{retry:.1f} 秒后开始")
            if self._wait(self.stop_event, retry):
                return
            connected_at = time.time()
            first_push = True
            try:
                def on_attrs(attrs: dict[str, Any]) -> None:
                    nonlocal first_push
                    now = time.time()
                    with self.state.lock:
                        was_connected = self.state.status == "connected"
                        self.state.status = "connected"
                        self.state.last_error = ""
                    if not was_connected:
                        silent = now - self.last_data_ts if self.last_data_ts else 0.0
                        self.logger.log(
                            "INFO",
                            "data_resumed",
                            "恢复接收云端数据" if not first_push else "开始接收云端数据",
                            {"silentSec": round(silent, 1)},
                        )
                    self.last_data_ts = now
                    first_push = False
                    ingest_attrs(self.store, self.state, attrs, "cloud", self.logger)

                self.ws = WebSocketClient(
                    token, device, on_attrs, self.stop_event, self.logger
                )
                self.connected_at = connected_at
                self.watchdog_reason = ""
                self.ws.run()
                retry = 2.0
            except AuthError as error:
                self.logger.log("WARN", "ws_auth_failed", f"令牌被拒绝: {error}")
                token = self.relogin(username, password)
                retry = 2.0
            except Exception as error:
                with self.state.lock:
                    self.state.last_error = str(error)
                self.logger.log(
                    "ERROR",
                    "ws_error",
                    f"云端连接中断: {error}",
                    {"type": type(error).__name__},
                )
            finally:
                if self.connected_at:
                    duration = time.time() - self.connected_at
                    if not self.stop_event.is_set():
                        self.logger.log(
                            "WARN",
                            "ws_disconnected",
                            f"云端连接结束，持续 {duration:.0f} 秒",
                            {"reason": self.watchdog_reason or "对端关闭或网络异常"},
                        )
                self.connected_at = 0.0
                self.ws = None

    def relogin(self, username: str, password: str) -> str:
        while not self.stop_event.is_set():
            try:
                result = cloud_login(username, password)
                token = result["access_token"]
                save_cached_token(username, result)
                return token
            except Exception as error:
                with self.state.lock:
                    self.state.status = "reconnecting"
                    self.state.last_error = f"重新登录失败: {error}"
                self.logger.log(
                    "ERROR",
                    "relogin_failed",
                    self.state.last_error,
                    {"type": type(error).__name__},
                )
                if self._wait(self.stop_event, 30):
                    break
        return ""


class MonitorHandler(BaseHTTPRequestHandler):
    server_version = "VaillantFloorMonitor/1.0"

    @property
    def store(self) -> Store:
        return self.server.store  # type: ignore[attr-defined]

    @property
    def state(self) -> RuntimeState:
        return self.server.state  # type: ignore[attr-defined]

    @property
    def collector(self) -> Collector:
        return self.server.collector  # type: ignore[attr-defined]

    @property
    def logger(self) -> CollectorLogger:
        return self.server.logger  # type: ignore[attr-defined]

    def _reload_collector(self) -> dict[str, Any]:
        config = load_config()
        old = self.collector
        old.stop()
        old.join(timeout=2.0)
        state = RuntimeState(config["demo"])
        state.status = "starting"
        collector = Collector(self.store, state, config, self.logger)
        self.server.state = state  # type: ignore[attr-defined]
        self.server.collector = collector  # type: ignore[attr-defined]
        collector.start()
        self.logger.log(
            "INFO",
            "config_reload",
            "配置已保存，采集线程已重启",
            {"demo": config["demo"], "deviceId": config["device_id"] or "auto"},
        )
        return config_view()

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, payload: Any, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8")

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length else b"{}"
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("请求格式错误")
        return data

    def _check_local_json(self) -> None:
        content_type = self.headers.get("Content-Type", "")
        if "application/json" not in content_type:
            raise ValueError("需要 application/json 请求")
        origin = self.headers.get("Origin")
        if origin:
            expected = f"http://{self.headers.get('Host', '')}"
            if origin.rstrip("/") != expected.rstrip("/"):
                raise ValueError("拒绝跨站请求")

    def _log_filters(self) -> dict[str, Any]:
        query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        now = time.time()
        try:
            if "start" in query and "end" in query:
                start = float(query["start"][0])
                end = float(query["end"][0])
                if not start < end:
                    raise ValueError("开始时间必须早于结束时间")
                if end - start > 366 * 86400:
                    raise ValueError("查询范围不能超过 366 天")
            else:
                hours = int(query.get("hours", ["5"])[0])
                hours = max(1, min(hours, 8760))
                end = now
                start = end - hours * 3600
            limit = int(query.get("limit", ["300"])[0])
        except ValueError as error:
            raise ValueError("日志查询参数无效：" + str(error)) from error
        limit = max(1, min(limit, 5000))
        level = (query.get("level", [""])[0] or "").strip().upper() or None
        source = (query.get("source", [""])[0] or "").strip().lower() or None
        keyword = (query.get("keyword", [""])[0] or "").strip() or None
        return {
            "start": start,
            "end": end,
            "level": level,
            "source": source,
            "keyword": keyword,
            "limit": limit,
        }

    def do_GET(self) -> None:  # noqa: N802
        path = urllib.parse.urlparse(self.path).path
        try:
            if path in ("/", "/index.html"):
                body = (STATIC / "index.html").read_bytes()
                self._send(200, body, "text/html; charset=utf-8")
                return
            if path.startswith("/static/"):
                relative = path[len("/static/") :]
                if relative not in ("index.html", "app.js", "styles.css"):
                    self._send(404, b"not found", "text/plain; charset=utf-8")
                    return
                target = STATIC / relative
                if not target.exists():
                    self._send(404, b"not found", "text/plain; charset=utf-8")
                    return
                self._send(200, target.read_bytes(), "text/plain; charset=utf-8")
                return
            if path == "/api/config":
                self._json(config_view())
                return
            if path == "/api/health":
                with self.state.lock:
                    payload = {
                        "ok": True,
                        "status": self.state.status,
                        "demo": self.state.demo,
                        "lastUpdate": self.state.last_update,
                    }
                self._json(payload)
                return
            if path == "/api/summary":
                payload = self.store.summary()
                with self.state.lock:
                    payload["runtime"] = {
                        "demo": self.state.demo,
                        "status": self.state.status,
                        "lastError": self.state.last_error,
                        "lastUpdate": self.state.last_update,
                        "deviceLabel": self.state.device_label,
                        "deviceId": self.state.device_id,
                    }
                self._json(payload)
                return
            if path == "/api/timeseries":
                query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                now = time.time()
                try:
                    if "start" in query and "end" in query:
                        start = float(query["start"][0])
                        end = float(query["end"][0])
                        if not start < end:
                            raise ValueError("start must be before end")
                        if end - start > 31 * 86400:
                            raise ValueError("range too long")
                    elif "minutes" in query:
                        minutes = max(1, min(int(query["minutes"][0]), 1440))
                        end = now
                        start = end - minutes * 60
                    else:
                        hours = max(1, min(int(query.get("hours", ["24"])[0]), 720))
                        end = now
                        start = end - hours * 3600
                except ValueError as error:
                    self._json({"error": str(error)}, 400)
                    return
                self._json(self.store.timeseries(start, end))
                return
            if path == "/api/logs":
                try:
                    filters = self._log_filters()
                except ValueError as error:
                    self._json({"error": str(error)}, 400)
                    return
                result = self.store.query_logs(**filters)
                result["start"] = filters["start"]
                result["end"] = filters["end"]
                result["files"] = {
                    "collector": str(LOG_PATH),
                    "tray": str(DATA_DIR / "tray.log"),
                }
                self._json(result)
                return
            if path == "/api/logs/export":
                try:
                    filters = self._log_filters()
                except ValueError as error:
                    self._json({"error": str(error)}, 400)
                    return
                result = self.store.query_logs(**filters)
                buffer = io.StringIO()
                writer = csv.writer(buffer)
                writer.writerow(["时间", "来源", "级别", "事件", "说明", "详情"])
                for row in result["logs"]:
                    writer.writerow(
                        [
                            datetime.fromtimestamp(row["ts"]).strftime("%Y-%m-%d %H:%M:%S"),
                            row["source"],
                            row["level"],
                            row["event"],
                            row["message"],
                            row["detail"] or "",
                        ]
                    )
                body = ("\ufeff" + buffer.getvalue()).encode("utf-8")
                self._send(200, body, "text/csv; charset=utf-8")
                return
            if path == "/api/utility/config":
                self._json({"utility": read_utility_config(), "ui": read_ui_config()})
                return
            if path == "/api/utility/records":
                query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                try:
                    key = (query.get("key", [""])[0] or "").strip() or None
                    days = int(query.get("days", ["30"])[0])
                    days = max(1, min(days, 366))
                    limit = int(query.get("limit", ["400"])[0])
                    limit = max(1, min(limit, 1000))
                except ValueError:
                    self._json({"error": "invalid query"}, 400)
                    return
                if key and key not in UTILITY_KEYS:
                    self._json({"error": "unknown utility key"}, 400)
                    return
                result: dict[str, Any] = {"records": self.store.utility_records(key, days, limit)}
                if key:
                    result["summary"] = self.store.utility_summary(key, 366)
                self._json(result)
                return
            if path == "/api/events":
                query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                try:
                    days = max(1, min(int(query.get("days", ["7"])[0]), 30))
                    limit = max(1, min(int(query.get("limit", ["50"])[0]), 200))
                except ValueError:
                    self._json({"error": "invalid days or limit"}, 400)
                    return
                self._json({"events": self.store.events_since(time.time() - days * 86400, limit)})
                return
            self._send(404, b"not found", "text/plain; charset=utf-8")
        except Exception as error:
            self._json({"error": str(error)}, 500)

    def do_POST(self) -> None:  # noqa: N802
        path = urllib.parse.urlparse(self.path).path
        try:
            if path == "/api/config":
                self._check_local_json()
                payload = self._read_json()
                view = write_config_file(payload)
                if os.getenv("VAILLANT_DEMO") == "1" and not view["demo"]:
                    view["warning"] = "环境变量 VAILLANT_DEMO=1 仍强制演示模式，移除后重启服务才生效"
                if os.getenv("VAILLANT_USERNAME") and view["username"] != os.getenv("VAILLANT_USERNAME"):
                    view["warning"] = "环境变量 VAILLANT_USERNAME 覆盖了页面配置，移除后重启服务才生效"
                self._reload_collector()
                self._json({"ok": True, "config": view})
                return
            if path == "/api/config/test":
                self._check_local_json()
                payload = self._read_json()
                username = str(payload.get("username") or "").strip()
                password = str(payload.get("password") or "")
                if not password:
                    saved = load_config()
                    if saved["username"] == username:
                        password = saved["password"]
                devices = test_account(username, password)
                self._json({"ok": True, "devices": devices})
                return
            if path == "/api/utility/config":
                self._check_local_json()
                payload = self._read_json()
                if not isinstance(payload, dict):
                    raise ValueError("能耗配置格式错误")
                saved = write_utility_config(payload)
                self.logger.log(
                    "INFO", "utility_config_saved", "能耗数据源配置已保存", source="utility"
                )
                self._json({"ok": True, **saved})
                return
            if path == "/api/utility/test":
                self._check_local_json()
                payload = self._read_json()
                cfg = normalize_utility({payload.get("key", "electricity"): payload.get("config", payload)})
                key = str(payload.get("key") or "electricity")
                if key not in UTILITY_KEYS:
                    raise ValueError("未知能耗数据源")
                record = fetch_utility(cfg[key])
                self._json({"ok": True, "record": record})
                return
            if path == "/api/utility/refresh":
                self._check_local_json()
                config = read_utility_config()
                refreshed: dict[str, Any] = {}
                for key in UTILITY_KEYS:
                    item = config[key]
                    if not item["enabled"] or item["mode"] != "http" or not item["url"]:
                        continue
                    try:
                        record = fetch_utility(item)
                        self.store.upsert_utility(
                            key, record["date"], record["usage"], record["cost"],
                            str(item["unit"]), "手动刷新", "http", record["raw"],
                        )
                        self.server.utility.last_run[key] = time.time()  # type: ignore[attr-defined]
                        refreshed[key] = {"ok": True, "record": record}
                    except Exception as error:
                        refreshed[key] = {"ok": False, "error": str(error)}
                self._json({"ok": True, "refreshed": refreshed})
                return
            if path == "/api/utility/records":
                self._check_local_json()
                payload = self._read_json()
                key = str(payload.get("key") or "").strip()
                if key not in UTILITY_KEYS:
                    raise ValueError("未知能耗数据源")
                try:
                    usage = float(payload.get("usage"))
                except (TypeError, ValueError) as error:
                    raise ValueError("用量必须是数值") from error
                cost = payload.get("cost")
                if cost not in (None, ""):
                    try:
                        cost = float(cost)
                    except (TypeError, ValueError) as error:
                        raise ValueError("费用必须是数值") from error
                else:
                    cost = None
                date = normalize_utility_date(payload.get("date"))
                note = str(payload.get("note") or "").strip()
                self.store.upsert_utility(key, date, usage, cost, "", note, "manual")
                self._json({"ok": True, "date": date, "usage": usage, "cost": cost})
                return
            if path == "/api/utility/records/delete":
                self._check_local_json()
                payload = self._read_json()
                deleted = self.store.delete_utility_record(int(payload.get("id")))
                self._json({"ok": True, "deleted": deleted})
                return
            if path == "/api/logs/cleanup":
                self._check_local_json()
                payload = self._read_json()
                try:
                    if "beforeTs" in payload and payload["beforeTs"] is not None:
                        before_ts = float(payload["beforeTs"])
                    else:
                        keep_days = float(payload.get("keepDays", 7))
                        keep_days = max(1, min(keep_days, 3660))
                        before_ts = time.time() - keep_days * 86400
                    if before_ts > time.time():
                        raise ValueError("清理时间不能晚于当前时间")
                    level = str(payload.get("level") or "").strip().upper() or None
                    source = str(payload.get("source") or "").strip().lower() or None
                except (TypeError, ValueError) as error:
                    raise ValueError("日志清理参数无效：" + str(error)) from error
                deleted = self.store.cleanup_logs(before_ts, level, source)
                self.logger.log(
                    "INFO",
                    "log_cleanup",
                    f"清理日志 {deleted} 条",
                    {"beforeTs": before_ts, "level": level, "source": source},
                )
                self._json({"ok": True, "deleted": deleted, "beforeTs": before_ts})
                return
            if path == "/api/demo/push":
                attrs = self._read_json()
                ingest_attrs(self.store, self.state, attrs, "manual")
                self._json({"ok": True, "sCode": parse_s_code(attrs.get("burn_status"))})
                return
            self._send(404, b"not found", "text/plain; charset=utf-8")
        except Exception as error:
            self._json({"error": str(error)}, 400)


def main() -> None:
    config = load_config()
    store = Store(DB_PATH)
    logger = CollectorLogger(store)
    state = RuntimeState(config["demo"])
    collector = Collector(store, state, config, logger)
    utility = UtilityPoller(store, logger)

    hosts = [config["host"]]
    extra_hosts = [config["tailscale_host"]] if config["tailscale_host"] else tailscale_hosts()
    for host in extra_hosts:
        if host and host not in hosts:
            hosts.append(host)

    servers: list[ThreadingHTTPServer] = []
    for host in hosts:
        instance = ThreadingHTTPServer((host, config["port"]), MonitorHandler)
        instance.store = store  # type: ignore[attr-defined]
        instance.logger = logger  # type: ignore[attr-defined]
        instance.state = state  # type: ignore[attr-defined]
        instance.collector = collector  # type: ignore[attr-defined]
        instance.utility = utility  # type: ignore[attr-defined]
        servers.append(instance)

    collector.start()
    utility.start()
    for instance in servers[1:]:
        threading.Thread(
            target=instance.serve_forever, daemon=True, name=f"http-{instance.server_address[0]}"
        ).start()
    logger.log(
        "INFO",
        "service_start",
        "采集服务启动",
        {"hosts": hosts, "port": config["port"], "demo": config["demo"]},
    )
    for host in hosts:
        print(f"威能地暖点火监控: http://{host}:{config['port']}")
    if config["demo"]:
        print("当前为演示模式，数据为模拟值。")
    try:
        servers[0].serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        collector.stop()
        utility.stop()
        for instance in servers:
            instance.shutdown()
            instance.server_close()


if __name__ == "__main__":
    main()
