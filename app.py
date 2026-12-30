"""Zero-dependency local monitor for Vaillant familyCONNECT VC 100p.

Reads cloud telemetry over HTTPS/WebSocket, splits burner status codes into
ignition events, and serves a local dashboard from the Python standard library.
"""
from __future__ import annotations

import base64
import csv
import hashlib
import http.client
import io
import json
import os
import re
import socket
import sqlite3
import ssl
import struct
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

from sgcc.app_client import SgccAppClient, SgccError
from sgcc.collector import (
    read_sgcc_meters,
    sgcc_collect,
    sgcc_discover_meters,
    sgcc_state_path,
    sgcc_web_state_path,
    serialize_meters,
    write_sgcc_meters,
)
from sgcc.web_client import WebChannel
from cdgas.client import CdgasClient, CdgasError

BASE = Path(__file__).resolve().parent
STATIC = BASE / "static"
DATA_DIR = BASE / "data"
DB_PATH = DATA_DIR / "monitor.db"
TOKEN_PATH = DATA_DIR / "token.json"
LOG_PATH = DATA_DIR / "collector.log"
CONFIG_PATH = BASE / "config.json"

# 云端超过该时长没有新推送就主动重连，避免半开连接长时间无数据。
DATA_STALL_SECONDS = 180.0

APP_VERSION = "v0.0.7"
GITHUB_REPO = "zhaoweifree/vaillant-dashboard"
GITHUB_URL = f"https://github.com/{GITHUB_REPO}"
GITHUB_RELEASES_API = f"https://api.github.com/repos/{GITHUB_REPO}/releases?per_page=10"
WANGYUNLIAN_INVITE_CODE = "WYL-2Z2V25EEAE"
WANGYUNLIAN_INVITE_URL = f"https://wangyunlian.com/invite/?ref={WANGYUNLIAN_INVITE_CODE}"
WECHAT_MP_QR_URL = "/static/wechat-mp-qrcode.png"

UTILITY_KEYS = ("electricity", "gas")
UTILITY_DEFAULTS: dict[str, dict[str, Any]] = {
    "electricity": {
        "name": "居民用电（网上国网）",
        "account": "",
        "enabled": False,
        "mode": "http",
        "preset": "sgcc_app",
        "url": "",
        "method": "GET",
        "headers": "{}",
        "body": "",
        "timeout": 10,
        "intervalMin": 720,
        "usagePath": "",
        "costPath": "",
        "datePath": "",
        "valueKind": "usage",
        "batch": False,
        "mdmCode": "",
        "badge": "",
        "cid": "",
        "token": "",
        "sgccUser": "",
        "sgccPassword": "",
        "sgccPasswordMd5": "",
        "sgccSmsKey": "",
        "historyDays": 0,
        "unit": "kWh",
    },
    "gas": {
        "name": "燃气（合肥中石油昆仑燃气）",
        "account": "",
        "enabled": False,
        "mode": "http",
        "preset": "kunlun_volume",
        "url": "",
        "method": "GET",
        "headers": "{}",
        "body": "",
        "timeout": 10,
        "intervalMin": 720,
        "usagePath": "",
        "costPath": "",
        "datePath": "",
        "valueKind": "cumulative",
        "batch": False,
        "mdmCode": "9A83",
        "badge": "",
        "cid": "5000000100",
        "token": "",
        "h5Token": "",
        "cdgasUser": "",
        "cdgasPassword": "",
        "historyDays": 31,
        "unit": "m³",
    },
}

# 能源数据每日固定拉取时间（本地时间）；留空则回退到 intervalMin 周期拉取。
UTILITY_PULL_TIMES: tuple[str, ...] = ("09:00", "12:00", "15:00")
UTILITY_RETRY_DELAY = 900  # 国网登录额度/风控：15 分钟后重试
UTILITY_ERROR_RETRY_DELAY = 300  # 其他瞬时失败：5 分钟后重试


def parse_pull_times(raw: Any) -> list[str]:
    """规范化每日拉取时间列表，返回升序去重的 HH:MM。"""
    if raw is None:
        return list(UTILITY_PULL_TIMES)
    if isinstance(raw, str):
        parts = [
            part.strip()
            for part in raw.replace("，", ",").replace("；", ",").replace(";", ",")
            .replace("、", ",").replace(" ", ",").split(",")
            if part.strip()
        ]
    elif isinstance(raw, (list, tuple)):
        parts = [str(part).strip() for part in raw if str(part).strip()]
    else:
        return list(UTILITY_PULL_TIMES)
    result: set[str] = set()
    for part in parts:
        text = part.replace("：", ":")
        try:
            hour_text, minute_text = text.split(":", 1)
            hour, minute = int(hour_text), int(minute_text)
        except ValueError:
            continue
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            result.add(f"{hour:02d}:{minute:02d}")
    return sorted(result)


def utility_pull_times(config: dict[str, Any]) -> list[str]:
    source = config.get("utility") if isinstance(config.get("utility"), dict) else config
    return parse_pull_times(source.get("pullTimes"))


def latest_pull_slot(times: list[str], now: float) -> float | None:
    """返回今天已到的最后一个定时拉取时刻（本地时间戳）。"""
    if not times:
        return None
    local = time.localtime(now)
    date_parts = (local.tm_year, local.tm_mon, local.tm_mday)
    latest = 0.0
    for text in times:
        hour, minute = (int(part) for part in text.split(":"))
        try:
            slot = time.mktime((*date_parts, hour, minute, 0, 0, 0, -1))
        except (OverflowError, ValueError):
            continue
        if slot <= now and slot > latest:
            latest = slot
    return latest or None

# 昆仑燃气公开地区表：来自公开接口 getGasCompanyList（227 家公司），离线可用。
# 参考 Ancikim/kunlun_gas_lite 的 regions.py，字段：(mdmCode, province, label, ouId)。
KUNLUN_REGIONS: tuple[tuple[str, str, str, int], ...] = (
    ("9AHL", "云南省", "丽江昆仑燃气", 130200),
    ("9AHT", "云南省", "云南中石油昆仑天然气工业开发有限公司", 151900),
    ("9AHN", "云南省", "云南中石油昆仑燃气易门有限公司", 136600),
    ("9AHP", "云南省", "云南昆仑燃气富民分公司", 136700),
    ("9AH1", "云南省", "云南昆仑燃气昆明分公司", 128400),
    ("9AH7", "云南省", "保山昆仑燃气", 129000),
    ("9AH3", "云南省", "大理昆仑燃气", 128600),
    ("9AH5", "云南省", "安宁昆仑燃气", 128800),
    ("9AH6", "云南省", "寻甸昆仑燃气", 128900),
    ("9AH4", "云南省", "嵩明昆仑燃气", 128700),
    ("9AH8", "云南省", "德宏昆仑燃气", 129100),
    ("9AHS", "云南省", "曲靖昆仑燃气", 150900),
    ("9AHM", "云南省", "楚雄昆仑燃气", 130300),
    ("9AH2", "云南省", "玉溪昆仑燃气", 128500),
    ("9AHB", "云南省", "禄丰昆仑燃气", 129400),
    ("9AHA", "云南省", "红河昆仑燃气", 129300),
    ("9AH9", "云南省", "腾冲昆仑燃气", 129200),
    ("9A5D", "内蒙古", "乌兰察布昆仑燃气", 143200),
    ("9A5F", "内蒙古", "昆仑燃气呼和浩特市分公司", 154500),
    ("9A5E", "内蒙古", "昆仑燃气阿拉善分公司", 147000),
    ("9A17", "北京市", "北京华油联合燃气开发有限公司大兴分公司", 158500),
    ("9A15", "北京市", "北京华油联合燃气开发有限公司门头沟分公司", 140300),
    ("9A14", "北京市", "北京华油联合燃气开发有限公司马驹桥分公司", 140200),
    ("9AU3", "吉林省", "吉林元通昆仑燃气", 141300),
    ("9AU2", "吉林省", "吉林吉港清洁能源有限公司松原分公司", 139800),
    ("9AU1", "吉林省", "吉林市城市燃气分公司", 110300),
    ("ZZ11", "四川省", "平安国际燃气", 199999),
    ("9A29", "天津市", "中石油天津天然气管道有限公司", 148800),
    ("9A28", "天津市", "天津宝坻区中油昆仑燃气", 147300),
    ("9A21", "天津市", "天津昆仑燃气", 110800),
    ("9A23", "天津市", "天津昆仑燃气", 136900),
    ("9A2B", "天津市", "天津津静昆仑燃气", 150200),
    ("9A2A", "天津市", "天津滨海高新区昆仑津热燃气有限公司", 150100),
    ("9AD9", "宁夏回族自治区", "宁夏昆仑联合能源有限公司", 153600),
    ("9AD4", "宁夏回族自治区", "昆仑燃气中卫分公司", 125900),
    ("9AD6", "宁夏回族自治区", "银川昆仑燃气", 147500),
    ("9A87", "安徽省", "中石油昆仑淮矿燃气", 138000),
    ("9A83", "安徽省", "合肥昆仑燃气", 118900),
    ("9A89", "安徽省", "滁州昆仑燃气", 148700),
    ("9A84", "安徽省", "舒城中石油昆仑燃气", 119000),
    ("9A88", "安徽省", "马鞍山昆仑燃气", 147800),
    ("9ASE", "山东省", "临朐昆仑燃气", 151400),
    ("9A96", "山东省", "乐陵昆仑燃气", 119800),
    ("9A99", "山东省", "兰陵昆仑燃气", 120100),
    ("9AAM", "山东省", "安丘昆仑燃气", 136800),
    ("9AAW", "山东省", "山东公司机关", 143600),
    ("9AA3", "山东省", "山东昆仑京博能源有限公司", 122800),
    ("9ASP", "山东省", "山东汉岳燃气有限公司", 155600),
    ("9A9R", "山东省", "山东金捷燃气", 121700),
    ("9AAR", "山东省", "山东金捷燃气有限责任公司济阳分公司", 139600),
    ("9AAS", "山东省", "山东金捷燃气有限责任公司玉皇庙分公司", 139700),
    ("9A98", "山东省", "广饶昆仑燃气", 120000),
    ("9ASG", "山东省", "德州昆仑燃气", 152000),
    ("9AAN", "山东省", "新泰昆仑燃气", 138500),
    ("9AAE", "山东省", "枣庄昆仑能源有限公司", 123900),
    ("9A92", "山东省", "桓台昆仑燃气", 119400),
    ("9AAP", "山东省", "泰安中石油昆仑燃气", 138600),
    ("9ASF", "山东省", "济南中油昆仑燃气", 151800),
    ("9AAQ", "山东省", "济南金捷能源有限责任公司", 139500),
    ("9A9U", "山东省", "淄博金捷天然气管道运输服务有限责任公司", 122000),
    ("9ASC", "山东省", "潍坊滨海金捷能源技术开发有限公司", 151200),
    ("9A9T", "山东省", "烟台昆仑燃气", 121900),
    ("9A9K", "山东省", "章丘华气天然气有限公司", 121100),
    ("9AAT", "山东省", "聊城昆仑燃气", 141200),
    ("9AAJ", "山东省", "聊城金捷燃气有限公司", 124300),
    ("9AAL", "山东省", "莘县昆仑燃气", 136500),
    ("9A94", "山东省", "莱芜昆仑燃气", 119600),
    ("9A91", "山东省", "菏泽中石油昆仑燃气", 119300),
    ("9AA4", "山东省", "菏泽昆仑能源有限公司", 122900),
    ("9A93", "山东省", "邹城昆仑燃气公司", 119500),
    ("9A95", "山东省", "阳信中石油昆仑燃气", 119700),
    ("9AS5", "山东省", "青岛昆仑燃气", 149200),
    ("9A97", "山东省", "高唐昆仑燃气", 119900),
    ("9A12", "山东省", "齐河昆仑燃气", 110600),
    ("9A44", "山西省", "临汾昆仑燃气", 136300),
    ("9A43", "山西省", "介休昆仑燃气", 113500),
    ("9A49", "山西省", "吕梁昆仑燃气", 158700),
    ("9A45", "山西省", "山西晋北昆仑燃气", 142700),
    ("9AMB", "广东省", "韶关始兴昆仑燃气", 147900),
    ("9AN2", "广西壮族自治区", "梧州中石油昆仑新奥燃气有限公司", 134900),
    ("9AET", "新疆维吾尔自治区", "乌鲁木齐市米东区中石油昆仑鑫泰燃气有限公司", 148000),
    ("9AE1", "新疆维吾尔自治区", "乌鲁木齐新捷燃气", 126000),
    ("9AEE", "新疆维吾尔自治区", "乌鲁木齐甘泉堡新捷能源有限责任公司", 137800),
    ("9AEV", "新疆维吾尔自治区", "五家渠中石油昆仑鑫泰燃气有限公司", 148200),
    ("9AE3", "新疆维吾尔自治区", "伊犁新捷天然气有限公司", 126200),
    ("9AE6", "新疆维吾尔自治区", "吐鲁番新捷能源有限公司", 126500),
    ("9AE7", "新疆维吾尔自治区", "哈密新捷燃气有限责任公司", 126600),
    ("9AEW", "新疆维吾尔自治区", "喀什昆仑燃气", 153500),
    ("9AE5", "新疆维吾尔自治区", "塔城新捷能源有限公司", 126400),
    ("9AEH", "新疆维吾尔自治区", "塔城新捷能源有限公司和布克赛尔县分公司", 140100),
    ("9AEF", "新疆维吾尔自治区", "塔城新捷能源有限公司塔城市分公司", 139900),
    ("9AEG", "新疆维吾尔自治区", "塔城新捷能源有限公司裕民县分公司", 140000),
    ("9AX4", "新疆维吾尔自治区", "新疆博瑞能源有限公司", 150300),
    ("9AEA", "新疆维吾尔自治区", "新疆和田新捷能源有限公司", 126900),
    ("9AE9", "新疆维吾尔自治区", "新疆喀什新捷能源有限公司", 126800),
    ("9AEB", "新疆维吾尔自治区", "新疆天北能源有限责任公司", 137500),
    ("9AE2", "新疆维吾尔自治区", "新疆新捷燃气有限责任公司克拉玛依分公司", 126100),
    ("9AEL", "新疆维吾尔自治区", "新疆新捷燃气有限责任公司北屯分公司", 140600),
    ("9AED", "新疆维吾尔自治区", "新疆新捷燃气有限责任公司昌吉分公司", 137700),
    ("9AEC", "新疆维吾尔自治区", "新疆新捷燃气有限责任公司石河子分公司", 137600),
    ("9AE4", "新疆维吾尔自治区", "新疆新捷能源有限公司博州城市燃气分公司", 126300),
    ("9AEZ", "新疆维吾尔自治区", "新疆鑫昌盛能源投资有限公司", 158600),
    ("9AEN", "新疆维吾尔自治区", "石河子市天环燃气有限公司", 140800),
    ("9AEU", "新疆维吾尔自治区", "阜康中石油昆仑鑫泰燃气有限公司", 148100),
    ("9AE8", "新疆维吾尔自治区", "阿克苏新捷能源有限公司", 126700),
    ("9A65", "江苏省", "东台昆仑燃气", 115100),
    ("9A66", "江苏省", "东海昆仑燃气", 114800),
    ("9A6E", "江苏省", "仪征中石油昆仑鑫泰燃气有限公司", 115900),
    ("9AXA", "江苏省", "华港燃气集团如东洋口有限公司", 159300),
    ("9AS2", "江苏省", "南京溧水昆仑燃气", 146600),
    ("9A64", "江苏省", "宝应中石油昆仑燃气", 114900),
    ("9A61", "江苏省", "宿迁昆仑燃气", 114600),
    ("9A67", "江苏省", "射阳中石油昆仑燃气", 115200),
    ("9A6K", "江苏省", "常熟昆仑燃气", 116400),
    ("9A62", "江苏省", "建湖昆仑燃气", 115000),
    ("9A63", "江苏省", "徐州中石油昆仑燃气", 114700),
    ("9A6J", "江苏省", "扬州昆仑燃气", 116300),
    ("9A6S", "江苏省", "无锡洛社昆仑燃气", 117100),
    ("9A6C", "江苏省", "昆山中石油昆仑燃气", 115700),
    ("9A6Z", "江苏省", "江苏金捷能源有限责任公司", 117800),
    ("9ASH", "江苏省", "泗阳中石油昆仑荣浩燃气有限公司", 153400),
    ("9A6N", "江苏省", "泰州昆仑燃气", 116700),
    ("9A6G", "江苏省", "海门中石油昆仑燃气", 116100),
    ("9A6L", "江苏省", "淮安昆仑燃气", 116500),
    ("9AS6", "江苏省", "灌云昆仑燃气", 150400),
    ("9A6F", "江苏省", "苏州中石油昆仑苏创燃气有限公司", 116000),
    ("9AS4", "江苏省", "邳州昆仑燃气", 148600),
    ("9AR4", "江西省", "崇仁县国发能源发展有限公司", 153000),
    ("9AR5", "江西省", "广昌国发能源发展有限公司", 153100),
    ("9AR1", "江西省", "横峰昆仑燃气", 135900),
    ("9AR6", "江西省", "金溪国发能源发展有限公司", 153200),
    ("9A3Y", "河北省", "保定中石油昆仑能源有限公司徐水分公司", 152400),
    ("9A39", "河北省", "保定中石油昆仑能源有限公司（高阳县）", 111800),
    ("9A3G", "河北省", "保定市中茂能源有限公司", 112500),
    ("9A35", "河北省", "保定昆仑燃气", 111400),
    ("9A3Z", "河北省", "保定昆仑燃气安国分公司", 152900),
    ("9AXC", "河北省", "华港燃气集团（河北雄安）天然气有限责任公司", 159500),
    ("9AX8", "河北省", "怀来华港燃气有限公司", 159100),
    ("9A37", "河北省", "抚宁昆仑燃气", 111600),
    ("9A3J", "河北省", "晋州市华油天然气有限公司", 112700),
    ("9A33", "河北省", "永清昆仑燃气", 111200),
    ("9A26", "河北省", "沧州中油欣怡燃气有限公司", 137200),
    ("9A27", "河北省", "沧州渤海新区中燃城市燃气发展有限公司", 137300),
    ("9A3S", "河北省", "河北中石油昆仑天然气有限公司定州分公司", 145800),
    ("9A3T", "河北省", "河北中石油昆仑天然气有限公司曲阳分公司", 146100),
    ("9A3R", "河北省", "河北中石油昆仑清洁能源开发有限公司", 142500),
    ("9A3V", "河北省", "河北中石油昆仑清洁能源故城分公司", 146800),
    ("9A3U", "河北省", "河北雄安昆仑燃气", 146700),
    ("9A34", "河北省", "涿州昆仑燃气", 111300),
    ("9AST", "河北省", "石家庄昆仑能源有限公司", 161000),
    ("9A32", "河北省", "秦皇岛昆仑燃气", 111100),
    ("9AXF", "河北省", "肃宁县华港燃气有限公司", 159900),
    ("9A3D", "河北省", "衡水昆仑燃气", 112200),
    ("9A38", "河北省", "迁安昆仑燃气", 111700),
    ("9A36", "河北省", "遵化燃气公司", 111500),
    ("9A3W", "河北省", "邢台昆仑燃气", 147700),
    ("9A31", "河北省", "霸州昆仑燃气", 111000),
    ("9AX7", "河北省", "饶阳华港燃气有限公司", 159000),
    ("9AJ4", "河南省", "伊川昆仑燃气", 130700),
    ("9AJ1", "河南省", "博爱昆仑燃气", 130400),
    ("9AJH", "河南省", "卢氏昆仑燃气", 147400),
    ("9AJ2", "河南省", "巩义昆仑燃气", 130500),
    ("9AJ3", "河南省", "新郑昆仑燃气", 130600),
    ("9AJG", "河南省", "昆仑燃气平舆分公司", 142300),
    ("9AJF", "河南省", "杞县昆仑能源天然气有限公司", 141900),
    ("9AJK", "河南省", "桐柏昆仑燃气", 155300),
    ("9AJD", "河南省", "河南昆仑能源发展有限公司", 131600),
    ("9AJJ", "河南省", "洛宁昆仑燃气", 154700),
    ("9A71", "浙江省", "嵊州昆仑燃气", 118100),
    ("9A72", "浙江省", "新昌昆仑燃气", 118200),
    ("9A76", "浙江省", "绍兴昆仑燃气", 118600),
    ("9APE", "海南省", "三亚福山油田管道燃气有限责任公司", 158200),
    ("9AP4", "海南省", "临高昆仑燃气", 135400),
    ("9AP2", "海南省", "文昌昆仑燃气", 135200),
    ("9APC", "海南省", "海南昆仑港华燃气有限公司万宁分公司", 155700),
    ("9AP3", "海南省", "海南昆仑港华燃气有限公司儋州分公司", 135300),
    ("9APB", "海南省", "海南昆仑港华燃气有限公司琼海分公司", 152800),
    ("9AK7", "湖北省", "仙桃昆仑燃气", 132300),
    ("9AKF", "湖北省", "兴山昆仑燃气", 141100),
    ("9AK8", "湖北省", "十堰昆仑燃气", 132400),
    ("9AK6", "湖北省", "咸宁昆仑燃气", 132200),
    ("9AK4", "湖北省", "恩施昆仑燃气", 132000),
    ("9AK9", "湖北省", "武汉东湖昆仑燃气", 132500),
    ("9AK5", "湖北省", "武汉昆仑燃气", 132100),
    ("9AK3", "湖北省", "武汉昆仑管道燃气", 131900),
    ("9AK2", "湖北省", "荆门昆仑燃气", 131800),
    ("9AKG", "湖北省", "鄂州昆仑燃气", 147200),
    ("9AK1", "湖北省", "黄石中石油昆仑城投燃气有限公司", 131700),
    ("9AKH", "湖北省", "黄石新港中石油昆仑城发燃气发展有限公司", 149000),
    ("9AL3", "湖南省", "岳阳昆仑燃气", 133300),
    ("9ALB", "湖南省", "常宁昆仑燃气", 138800),
    ("9AL1", "湖南省", "常德中石油昆仑燃气", 133100),
    ("9ALH", "湖南省", "湘潭县昆仑燃气", 139400),
    ("9ALK", "湖南省", "益阳昆仑燃气", 147100),
    ("9ALL", "湖南省", "益阳昆仑能源投资有限公司", 148900),
    ("9ALE", "湖南省", "祁东昆仑燃气", 139100),
    ("9ALA", "湖南省", "茶陵中石油昆仑燃气", 138700),
    ("9ALC", "湖南省", "衡东昆仑燃气", 138900),
    ("9ALD", "湖南省", "衡山昆仑燃气", 139000),
    ("9ALG", "湖南省", "衡阳昆仑燃气", 139300),
    ("9AL7", "湖南省", "长沙市望城区昆仑燃气", 133700),
    ("9ALF", "湖南省", "韶山昆仑燃气", 139200),
    ("9AC9", "甘肃省", "嘉峪关昆仑燃气", 125500),
    ("9AC3", "甘肃省", "天水昆仑燃气", 124900),
    ("9AC7", "甘肃省", "张掖昆仑燃气", 125300),
    ("9AC4", "甘肃省", "昆仑燃气临夏分公司", 125000),
    ("9AY4", "甘肃省", "昆仑燃气敦煌分公司", 149500),
    ("9AC2", "甘肃省", "昆仑燃气景泰分公司", 124800),
    ("9ACD", "甘肃省", "昆仑燃气瓜州分公司", 154400),
    ("9AC5", "甘肃省", "武威昆仑燃气", 125100),
    ("9ACC", "甘肃省", "玉门昆仑燃气", 152700),
    ("9AX2", "甘肃省", "甘肃昆仑燃气", 141800),
    ("9AC1", "甘肃省", "白银昆仑燃气", 124700),
    ("9AC8", "甘肃省", "酒泉昆仑燃气", 125400),
    ("9AC6", "甘肃省", "金昌昆仑燃气", 125200),
    ("9AGE", "贵州省", "丹寨昆仑燃气", 155400),
    ("9AG9", "贵州省", "福泉昆仑燃气", 144700),
    ("9AGF", "贵州省", "遵义昆仑燃气", 160100),
    ("9AV3", "辽宁省", "大连燃气分公司营业厅", 136200),
    ("9A13", "辽宁省", "绥中昆仑燃气", 110700),
    ("9AB4", "陕西省", "三原中石油昆仑华通燃气有限公司", 142200),
    ("9AB8", "陕西省", "榆林市榆神工业区恒达燃气有限责任公司", 152300),
    ("9AY3", "青海省", "昆仑能源青海有限公司", 149400),
    ("9AX1", "黑龙江省", "哈尔滨中庆燃气有限责任公司", 141700),
    ("9AT1", "黑龙江省", "大庆燃气公司", 110000),
    ("9AT4", "黑龙江省", "绥化昆仑燃气", 146900),
    ("9AT3", "黑龙江省", "肇东昆仑燃气", 110200),
)
KUNLUN_REGION_BY_CODE: dict[str, dict[str, Any]] = {
    code: {"mdmCode": code, "province": province, "label": label, "ouId": ou_id}
    for code, province, label, ou_id in KUNLUN_REGIONS
}
KUNLUN_PROVINCES: list[str] = sorted({province for _, province, _, _ in KUNLUN_REGIONS})

# 昆仑燃气官网 /api/v1 公开前端签名常量（仅限查询本人户号）
KUNLUN_API_BASE = "https://bol.grs.petrochina.com.cn/api/v1/"
KUNLUN_SIGN_KEY = "d7b85f6e214abcda"


def kunlun_api_post(
    path: str, body: dict[str, Any] | None = None, token: str | None = None, timeout: int = 15
) -> dict[str, Any]:
    """按官网前端签名规则调用 /api/v1 接口，返回解析后的 JSON。"""
    ts = int(time.time() * 1000)
    payload = dict(body or {})
    items = [(key, str(value)) for key, value in payload.items() if value is not None]
    items.append(("timestamp", str(ts)))
    if token:
        items.append(("token", token))
    items.sort(key=lambda pair: pair[0])
    signature = hashlib.md5(
        ("&".join(key + "=" + value for key, value in items) + KUNLUN_SIGN_KEY).encode("utf-8")
    ).hexdigest()
    headers = {
        "Content-Type": "application/json",
        "timestamp": str(ts),
        "signature": signature,
        "User-Agent": "Mozilla/5.0",
        "Referer": "https://bol.grs.petrochina.com.cn/",
    }
    if token:
        headers["token"] = token
    request = urllib.request.Request(
        KUNLUN_API_BASE + path,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8", errors="replace"))


def kunlun_api_ok(result: dict[str, Any], fallback: str = "请求失败") -> dict[str, Any]:
    code = result.get("code")
    if code not in (1, 200):
        raise ValueError(str(result.get("message") or result.get("msg") or fallback))
    return result


def kunlun_extract_rows(data: Any) -> list[dict[str, Any]]:
    """兼容官网 getMonthlyTotalGasVolume 的多种返回结构。"""
    container = data.get("data") if isinstance(data, dict) else data
    if isinstance(container, list):
        return [row for row in container if isinstance(row, dict)]
    if isinstance(container, dict):
        for name in ("recordsInfo", "dsGasVolume", "records", "list", "items"):
            value = container.get(name)
            if isinstance(value, list):
                return [row for row in value if isinstance(row, dict)]
        for name in ("recordsInfo", "dsGasVolume", "records"):
            value = data.get(name) if isinstance(data, dict) else None
            if isinstance(value, list):
                return [row for row in value if isinstance(row, dict)]
    raise ValueError("官网未返回用气明细列表，请确认户号已绑定且近31天有数据")


def kunlun_normalize_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """把官网明细字段统一成 gasYearMonth/gasVolume/gasFee。"""
    normalized: list[dict[str, Any]] = []
    for row in rows:
        date = (
            row.get("gasYearMonth") or row.get("gasYear")
            or row.get("date") or row.get("beginDate")
        )
        usage = (
            row.get("gasVolume") if row.get("gasVolume") is not None
            else row.get("usage") if row.get("usage") is not None
            else row.get("volume")
        )
        cost = (
            row.get("gasFee") if row.get("gasFee") is not None
            else row.get("fee") if row.get("fee") is not None
            else row.get("cost")
        )
        if usage is None:
            continue
        normalized.append({"gasYearMonth": date, "gasVolume": usage, "gasFee": cost})
    return normalized


def kunlun_official_config(gas: dict[str, Any], token: str | None = None) -> dict[str, Any]:
    """按官网绑定模板生成完整配置，避免残留旧模板的 URL/请求体。"""
    preset = dict(UTILITY_PRESETS["gas"]["kunlun_official"]["config"])
    merged = dict(gas)
    merged.update(preset)
    merged.update(
        {
            "token": token if token is not None else str(gas.get("token") or ""),
            "mode": "http",
            "enabled": True,
            "batch": True,
        }
    )
    return merged


def kunlun_save_auth(token: str, apply_preset: bool = False) -> dict[str, Any]:
    """把官网登录 token 写入燃气配置；仅在官网明细取数成功后切换为官网模板。"""
    config = read_utility_config()
    gas = dict(config["gas"])
    gas["token"] = token
    if apply_preset:
        gas = kunlun_official_config(gas, token)
    config["gas"] = gas
    return write_utility_config(config)


# 昆仑慧享家 H5 /retail 接口（与老网厅 /api/v1 鉴权体系不同，需 Bearer access_token）
KUNLUN_H5_BASE = "https://bol.grs.petrochina.com.cn/retail"


def kunlun_h5_request(
    path: str,
    body: dict[str, Any] | None = None,
    token: str = "",
    method: str = "POST",
    timeout: int = 15,
) -> dict[str, Any]:
    """调用昆仑 H5 /retail 接口，失败时抛出可读中文异常。"""
    token = str(token or "").strip()
    if not token:
        raise ValueError("请填写昆仑慧享家 H5 访问令牌")
    headers = {
        "Content-Type": "application/json",
        "Authorization": "Bearer " + token,
        "User-Agent": "Mozilla/5.0",
        "Referer": "https://bol.grs.petrochina.com.cn/retail/h5/",
    }
    request = urllib.request.Request(
        KUNLUN_H5_BASE + path,
        data=json.dumps(body or {}).encode("utf-8") if method == "POST" else None,
        headers=headers,
        method=method,
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            result = json.loads(response.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as error:
        try:
            result = json.loads(error.read().decode("utf-8", errors="replace"))
        except (ValueError, OSError):
            raise ValueError(f"H5 接口 HTTP {error.code}") from error
    if not isinstance(result, dict):
        raise ValueError("H5 接口返回格式异常")
    if result.get("code") not in (200, 1):
        message = str(result.get("msg") or result.get("message") or "H5 接口请求失败")
        if result.get("code") in (401, 403):
            message = "H5 访问令牌无效或已过期，请重新获取"
        raise ValueError(message)
    return result


def kunlun_h5_days(
    gas: dict[str, Any],
    h5_token: str,
    store: Store | None = None,
    days: int = 31,
    customer_name: str = "",
    tel_num: str = "",
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """通过 H5 令牌查/绑户号并回填近 N 天日用气明细。"""
    mdm_code = str(gas.get("mdmCode") or "9A83").strip()
    mdm_ou_id = str(gas.get("mdmOuId") or gas.get("ouId") or "118900").strip()
    customer_code = str(gas.get("account") or "").strip()
    badge = str(gas.get("badge") or "").strip()
    bound: dict[str, Any] = {}
    if not customer_code or not badge:
        try:
            default = kunlun_h5_request(
                f"/hall/close/userCodeBind/getDefaultUserCode?mdmOuId={mdm_ou_id}",
                token=h5_token,
                method="GET",
            )
            bound = default.get("data") or {}
        except ValueError:
            bound = {}
        if not customer_code:
            customer_code = str(bound.get("customerCode") or "").strip()
        if not badge:
            badge = str(
                bound.get("badgeMnb") or bound.get("badgeNumber") or ""
            ).strip()
    if not customer_code:
        if not customer_name or not tel_num:
            raise ValueError("H5 未绑定默认户号，请填写户名与手机号后查询绑定")
        candidates = kunlun_h5_request(
            "/hall/close/userCodeBind/getCustomInfo",
            {"mdmCode": mdm_code, "customName": customer_name, "telNum": tel_num},
            token=h5_token,
        )
        rows = candidates.get("data") or []
        if not isinstance(rows, list) or not rows:
            raise ValueError("H5 未查询到该户名与手机号对应的户号")
        chosen = next((row for row in rows if str(row.get("flag")) == "1"), rows[0])
        customer_code = str(chosen.get("customerCode") or "").strip()
        kunlun_h5_request(
            "/hall/close/userCodeBind/bind",
            {
                "name": chosen.get("name"),
                "meterType": chosen.get("meterType"),
                "customerCode": customer_code,
                "ouId": mdm_ou_id,
                "mdmCode": mdm_code,
                "mdmOuId": mdm_ou_id,
                "accountId": chosen.get("accountId"),
                "role": "1",
            },
            token=h5_token,
        )
    today = datetime.now()
    begin = (today - timedelta(days=days)).strftime("%Y-%m-%d")
    result = kunlun_h5_request(
        "/hall/close/smartMeterGasRecords/smartMeterGasDaysRecords",
        {
            "mdmCode": mdm_code,
            "pageNumber": 1,
            "pageSize": 99999,
            "badgeNumber": badge,
            "customerCode": customer_code,
            "beginDate": begin,
            "endDate": today.strftime("%Y-%m-%d"),
        },
        token=h5_token,
    )
    rows = kunlun_extract_rows(result.get("data"))
    normalized = kunlun_normalize_rows(rows)
    if not normalized:
        raise ValueError("H5 近31天用气明细为空")
    if store is not None:
        saved = []
        for item in normalized:
            date = normalize_utility_date(item.get("gasYearMonth"))
            usage = float(item.get("gasVolume") or 0)
            cost = item.get("gasFee")
            try:
                cost_value = float(cost) if cost is not None else None
            except (TypeError, ValueError):
                cost_value = None
            saved.append((date, usage, cost_value, item))
        saved.sort(key=lambda row: row[0])
        for row_date, row_usage, row_cost, row_raw in saved:
            store.upsert_utility("gas", row_date, row_usage, row_cost, "", "", "http", row_raw)
    return normalized, {"customerCode": customer_code, "badge": badge, "bound": bound}


def kunlun_volume_days(
    cfg: dict[str, Any],
    days: int | None = None,
    max_pages: int | None = None,
    known_dates: set[str] | None = None,
) -> list[dict[str, Any]]:
    """免密拉取昆仑物联网表近 N 天日用气量与金额，自动分页。

    days<=0 表示拉取全部可用历史；known_dates 为库内已有日期，
    遇到整页均为已入库日期时提前停止，实现日常增量刷新。
    """
    account = str(cfg.get("account") or "").strip()
    mdm_code = str(cfg.get("mdmCode") or "9A83").strip()
    if not account:
        raise ValueError("请先填写户号")
    if days is None:
        try:
            days = int(cfg.get("historyDays") if cfg.get("historyDays") not in (None, "") else 31)
        except (TypeError, ValueError):
            days = 31
    cutoff = (
        (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
        if days > 0
        else "0000-00-00"
    )
    if max_pages is None:
        max_pages = 100 if days <= 0 else min(100, max(12, days // 10 + 3))
    collected: list[dict[str, Any]] = []
    consecutive_known = 0
    for page in range(1, max_pages + 1):
        result = kunlun_api_ok(
            kunlun_api_post(
                "close/user/getUserGasVolume",
                {"mdmCode": mdm_code, "userCode": account, "pageNo": page},
                timeout=int(cfg.get("timeout") or 15),
            ),
            "物联网表用气明细查询失败",
        )
        items = ((result.get("data") or {}).get("userCodeList")) or []
        if not isinstance(items, list) or not items:
            break
        reached_old = False
        for item in items:
            date = normalize_utility_date(item.get("blDttm") or item.get("blDt"))
            if date < cutoff:
                reached_old = True
                continue
            if known_dates and date in known_dates:
                consecutive_known += 1
                continue
            consecutive_known = 0
            collected.append(
                {
                    "gasYearMonth": date,
                    "gasVolume": item.get("billingVolume"),
                    "gasFee": item.get("amount"),
                }
            )
        if reached_old or len(items) < 10 or (known_dates and consecutive_known >= 30):
            break
    # 同日多次抄表合并为一条，避免按日期 upsert 时互相覆盖
    merged: dict[str, dict[str, Any]] = {}
    for row in collected:
        date = row["gasYearMonth"]
        if date in merged:
            merged[date]["gasVolume"] = float(merged[date]["gasVolume"] or 0) + float(
                row["gasVolume"] or 0
            )
            merged[date]["gasFee"] = float(merged[date]["gasFee"] or 0) + float(
                row["gasFee"] or 0
            )
        else:
            merged[date] = dict(row)
    return [merged[date] for date in sorted(merged, reverse=True)]


# 居民阶梯价格规则（按年度周期计量，不同时期按生效日期切换）
UTILITY_TIERS: dict[str, dict[str, Any]] = {
    "gas": {
        "name": "合肥居民管道天然气",
        "cycle": "年度周期（不累计、不结转）",
        "unit": "m³",
        "note": "第一档 0–360 m³、第二档 360–1680 m³、第三档 1680 m³ 以上；2026-04-01 起执行 3.02 / 3.32 / 4.53 元/m³，此前为 2.72 / 2.96 / 3.92 元/m³。多人口家庭可申请提高第一档基数。",
        "periods": [
            {
                "from": "2026-04-01",
                "label": "现行价（2026-04-01 起）",
                "tiers": [
                    {"name": "第一档", "upTo": 360, "price": 3.02},
                    {"name": "第二档", "upTo": 1680, "price": 3.32},
                    {"name": "第三档", "upTo": None, "price": 4.53},
                ],
            },
            {
                "from": "2000-01-01",
                "label": "旧价（2026-03-31 及以前）",
                "tiers": [
                    {"name": "第一档", "upTo": 360, "price": 2.72},
                    {"name": "第二档", "upTo": 1680, "price": 2.96},
                    {"name": "第三档", "upTo": None, "price": 3.92},
                ],
            },
        ],
    },
    "electricity": {
        "name": "安徽居民生活用电（一户一表、不满1千伏）",
        "cycle": "年度周期（月度滚动使用）",
        "unit": "kWh",
        "note": "第一档 0–2160 kWh、第二档 2160–4200 kWh、第三档 4200 kWh 以上；非分时电价 0.5653 / 0.6153 / 0.8653 元/kWh。峰谷分时（平段 8:00–22:00、谷段 22:00–次日 8:00）在对应档位基础上平段 +0.03、谷段 −0.25 元/kWh，即 0.5953/0.3153、0.6453/0.3653、0.8953/0.6153 元/kWh；按年选择，一年内不可变更。一户多人口满 5 人可申请每户每月增加 100 kWh 基数。",
        "tou": {
            "label": "居民峰谷分时电价",
            "periods": [
                {"key": "flat", "name": "平段", "hours": "8:00–22:00", "delta": 0.03},
                {"key": "valley", "name": "谷段", "hours": "22:00–次日 8:00", "delta": -0.25},
            ],
            "breakevenValleyRatio": 0.03 / 0.28,
            "note": "平段在分档电价基础上每度 +0.03 元，谷段每度 −0.25 元；谷段用电占比约 10.7% 以上时开通峰谷更划算。",
        },
        "periods": [
            {
                "from": "2000-01-01",
                "label": "现行价（国网安徽非分时）",
                "tiers": [
                    {"name": "第一档", "upTo": 2160, "price": 0.5653},
                    {"name": "第二档", "upTo": 4200, "price": 0.6153},
                    {"name": "第三档", "upTo": None, "price": 0.8653},
                ],
            }
        ],
    },
}


# 安徽居民分时电价相对非分时电价的增减幅（元/kWh）：平段 +0.03、谷段 -0.25
TOU_FLAT_DELTA = 0.03
TOU_VALLEY_DELTA = -0.25


def _extract_bands(raw_text: Any) -> dict[str, float] | None:
    """从日明细 raw_json 提取谷/平/峰/尖分时电量；缺失或不完整返回 None。"""
    if not raw_text:
        return None
    text = raw_text if isinstance(raw_text, str) else str(raw_text)
    if "peak" not in text and "valley" not in text:
        return None
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        return None
    if not isinstance(parsed, dict):
        return None
    values: dict[str, float] = {}
    for name in ("peak", "valley", "flat", "sharp"):
        value = parsed.get(name)
        if isinstance(value, (int, float)):
            values[name] = float(value)
    return values if len(values) == 4 else None


def _electricity_day_estimate(
    usage: float,
    start_cum: float,
    valley: float,
    tiers: list[dict[str, Any]],
    tou_on: bool,
) -> dict[str, Any]:
    """按年度累计阶梯估算单日电费：同时给出非分时（noTou）与峰谷分时（tou）两种口径。"""
    usage = max(0.0, float(usage or 0.0))
    start_cum = max(0.0, float(start_cum or 0.0))
    valley = min(usage, max(0.0, float(valley or 0.0)))
    if usage <= 0 or not tiers:
        return {
            "cost": 0.0, "tou": 0.0, "noTou": 0.0,
            "touEnabled": tou_on, "tier": tiers[0]["name"] if tiers else "",
            "annualUsage": start_cum, "valleyRatio": 0.0,
        }
    valley_ratio = valley / usage
    end_cum = start_cum + usage
    cost_no = 0.0
    cost_tou = 0.0
    tier_name = str(tiers[-1]["name"])
    lower = 0.0
    for tier in tiers:
        upper = float("inf") if tier.get("upTo") is None else float(tier["upTo"])
        seg_low = max(start_cum, lower)
        seg_high = min(end_cum, upper)
        if seg_high > seg_low:
            seg = seg_high - seg_low
            price = float(tier["price"])
            cost_no += seg * price
            seg_valley = seg * valley_ratio
            cost_tou += seg_valley * (price + TOU_VALLEY_DELTA)
            cost_tou += (seg - seg_valley) * (price + TOU_FLAT_DELTA)
            tier_name = str(tier["name"])
        lower = upper
        if end_cum <= upper:
            break
    return {
        "cost": round(cost_tou if tou_on else cost_no, 2),
        "tou": round(cost_tou, 2),
        "noTou": round(cost_no, 2),
        "touEnabled": tou_on,
        "tier": tier_name,
        "annualUsage": end_cum,
        "valleyRatio": round(valley_ratio, 4),
    }


# 接口预设：均为非官方/社区公开接口，仅限查询本人户号，可能随时变更
UTILITY_PRESETS: dict[str, dict[str, dict[str, Any]]] = {
    "electricity": {
        "sgcc_app": {
            "label": "网上国网 · 账号一次认证自动采集（推荐）",
            "hint": "填写网上国网手机号与密码（仅本地保存 MD5 摘要，不存明文），登录一次后自动维持约 15 天会话并静默续期，无需每天登录或抓包。默认走官网纯 HTTP 通道，支持近 1 年逐日明细与近 3 年月度账单，月度电费按日电量比例分摊到每日；验证账号后勾选要接入的户号，按户号隔离入库；未勾选户号不会自动接入。若触发当日登录额度限制，次日自动恢复。仅查询本人已绑定户号，国网接口非公开、可能随版本调整。",
            "config": {
                "preset": "sgcc_app",
                "mode": "http",
                "valueKind": "usage",
                "batch": True,
                "intervalMin": 720,
                "historyDays": 0,
                "unit": "kWh",
            },
        },
        "custom": {
            "label": "自定义 HTTP JSON（网上国网网页 token 等）",
            "hint": "国网安徽/网上国网无面向个人的官方公开 API。可在「网上国网」或国网安徽小程序自行抓包，将接口与 Bearer token 填入下方自定义 HTTP 配置（网页 token 约 25 分钟有效）。",
            "config": {
                "preset": "custom",
                "mode": "http",
                "valueKind": "usage",
                "method": "GET",
                "url": "",
                "headers": "{}",
                "body": "",
                "usagePath": "",
                "costPath": "",
                "datePath": "",
                "intervalMin": 720,
                "timeout": 10,
            },
        }
    },
    "gas": {
        "kunlun_volume": {
            "label": "昆仑燃气 · 物联网表历史用量（免密全自动）",
            "hint": "直接读取昆仑燃气物联网远传表的每日用气量与金额（自动分页，可回填全部历史），免登录、免验证码、无需令牌，刷新即自动更新。只需填写户号与地区码 mdmCode（合肥默认 9A83）；「历史回填天数」选 0 表示拉取全部可用历史，日常刷新只增量补新日期。仅限查询本人户号。",
            "config": {
                "preset": "kunlun_volume",
                "mode": "http",
                "valueKind": "usage",
                "batch": True,
                "method": "POST",
                "url": "https://bol.grs.petrochina.com.cn/api/v1/close/user/getUserGasVolume",
                "headers": '{"User-Agent":"Mozilla/5.0"}',
                "body": '{"mdmCode":"{mdmCode}","userCode":"{account}","pageNo":1}',
                "usagePath": "gasVolume",
                "costPath": "gasFee",
                "datePath": "gasYearMonth",
                "historyDays": 0,
                "intervalMin": 720,
                "timeout": 15,
            },
        },
        "cdgas_iot": {
            "label": "成都燃气 · 物联网表（微网厅登录）",
            "hint": "成都燃气962777微网厅（m.cdgas.com）远传/物联网表：填写微网厅手机号与登录密码（仅本地保存，不写入仓库或日志），户号须为该账号下的默认燃气卡。每次拉取读取远传表累计读数并差分出前一日用量，同时回填月度账单与阶梯单价；仅远传表支持每日用量，首次拉取建立读数基线，历史日用量无法回填。非官方 H5 接口仅限查询本人户号。",
            "config": {
                "preset": "cdgas_iot",
                "mode": "http",
                "valueKind": "cumulative",
                "batch": True,
                "method": "POST",
                "url": "https://m.cdgas.com/api/readMeter/flowData",
                "historyDays": 0,
                "intervalMin": 720,
                "timeout": 25,
                "unit": "m³",
            },
        },
        "kunlun_official": {
            "label": "昆仑燃气 · 官网一键绑定（近31天）",
            "hint": "使用官网账号登录并绑定户号后，自动拉取「日用气量 → 近31天」每日明细并批量回填 SQLite。点击「立即刷新」或「手动配置/绑定」即可完成短信登录；登录 token 约 90 天有效，失效会自动弹出绑定窗口。仅限查询本人户号。",
            "config": {
                "preset": "kunlun_official",
                "mode": "http",
                "valueKind": "usage",
                "batch": True,
                "method": "POST",
                "url": "https://bol.grs.petrochina.com.cn/api/v1/close/recharge/getMonthlyTotalGasVolume",
                "headers": '{"User-Agent":"Mozilla/5.0"}',
                "body": '{"cid":"{cid}","userCode":"{account}","pageNumber":1,"pageSize":99999,"beginDate":"{beginDate}","endDate":"{endDate}"}',
                "usagePath": "gasVolume",
                "costPath": "gasFee",
                "datePath": "gasYearMonth",
                "intervalMin": 720,
                "timeout": 15,
            },
        },
        "kunlun_reading": {
            "label": "昆仑燃气 · 免密表读数（差分得日用量）",
            "hint": "中石油昆仑燃气只读接口：户号 + 地区码 mdmCode 查询表读数（m³）与余额，用「累计读数差分」得到每日用量，首次采集自动建立表读数基线；仅远传表可用，非官方接口仅限本人户号。程序已内置全国 227 家昆仑燃气公司的地区码（按省份选择即可，离线可用），合肥默认 mdmCode=9A83、cid=5000000100；只需填户号（小程序「我的」或缴费记录中查看）。",
            "config": {
                "preset": "kunlun_reading",
                "mode": "http",
                "valueKind": "cumulative",
                "method": "GET",
                "url": "https://bol.grs.petrochina.com.cn/retail/preservice/gasFeePay/getDebt4Wsyyt?userCode={account}&mdmCode={mdmCode}",
                "headers": '{"Cookie":"X-Mdm-Code={mdmCode}","Referer":"https://bol.grs.petrochina.com.cn/retail/h5/","User-Agent":"Mozilla/5.0"}',
                "body": "",
                "usagePath": "data.readingLastTime",
                "costPath": "data.gasFee",
                "datePath": "",
                "intervalMin": 720,
                "timeout": 15,
            },
        },
        "kunlun_daily": {
            "label": "昆仑燃气 · 令牌日用气（需 Authorization）",
            "hint": "需从昆仑慧享+/微信小程序抓包获取 Authorization 令牌（不透明凭证，实测 ≤3 天有效，失效后需重新粘贴）。返回最近一日用气量、日期与表读数；仅限本人户号，非官方接口可能变更。",
            "config": {
                "preset": "kunlun_daily",
                "mode": "http",
                "valueKind": "usage",
                "method": "POST",
                "url": "https://bol.grs.petrochina.com.cn/retail/hall/close/smartMeterGasRecords/smartMeterGasDaysRecords",
                "headers": '{"Authorization":"Bearer {token}","Cookie":"X-Mdm-Code={mdmCode}","Referer":"https://bol.grs.petrochina.com.cn/retail/h5/","User-Agent":"Mozilla/5.0"}',
                "body": '{"mdmCode":"{mdmCode}","pageNumber":1,"pageSize":20,"badgeNumber":"{badge}","customerCode":"{account}","beginDate":"{beginDate}","endDate":"{endDate}"}',
                "usagePath": "0.gasVolume",
                "costPath": "0.gasFee",
                "datePath": "0.gasYearMonth",
                "intervalMin": 720,
                "timeout": 15,
            },
        },
        "kunlun_31days": {
            "label": "昆仑燃气 · 近31天日用气（批量回填）",
            "hint": "官网/昆仑慧享+绑定户号后，「日用气量 → 近31天」可看到每日用气量与表读数。自动拉取需在该页面复制 Authorization 令牌粘贴到下方（≤3 天有效，失效后需重取）；每次刷新会把近 31 天每日明细一次回填到 SQLite，无需先录表读数基线。令牌失效时可切回「免密表读数」模板继续差分。仅限本人户号，非官方接口可能变更。",
            "config": {
                "preset": "kunlun_31days",
                "mode": "http",
                "valueKind": "usage",
                "batch": True,
                "method": "POST",
                "url": "https://bol.grs.petrochina.com.cn/retail/hall/close/smartMeterGasRecords/smartMeterGasDaysRecords",
                "headers": '{"Authorization":"Bearer {token}","Cookie":"X-Mdm-Code={mdmCode}","Referer":"https://bol.grs.petrochina.com.cn/retail/h5/","User-Agent":"Mozilla/5.0"}',
                "body": '{"mdmCode":"{mdmCode}","pageNumber":1,"pageSize":99999,"badgeNumber":"{badge}","customerCode":"{account}","beginDate":"{beginDate}","endDate":"{endDate}"}',
                "usagePath": "gasVolume",
                "costPath": "gasFee",
                "datePath": "gasYearMonth",
                "intervalMin": 720,
                "timeout": 15,
            },
        },
        "custom": {
            "label": "自定义 HTTP JSON",
            "hint": "自行配置接口地址、请求头、请求体与字段路径。支持占位符 {account}、{mdmCode}、{badge}、{cid}、{token}、{today}、{beginDate}、{endDate}。",
            "config": {
                "preset": "custom",
                "mode": "http",
                "valueKind": "usage",
                "method": "GET",
                "url": "",
                "headers": "{}",
                "body": "",
                "usagePath": "",
                "costPath": "",
                "datePath": "",
                "intervalMin": 720,
                "timeout": 10,
            },
        },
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
# 云端约 2 分钟推一帧，S.4 燃烧窗口可能被整段跳过；用预运行/点火 -> 后延时 + 升温补判
DUPLICATE_WINDOW_SEC = 2.0
CH_PRE_CODES = frozenset({2, 3})
CH_POST_CODES = frozenset({5, 6, 7})
CH_POST_MIN_TEMP = 38.0
CH_POST_TEMP_RISE = 5.0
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


def parse_host_list(value: Any) -> list[str]:
    """Normalize a comma-separated or list config value into unique hosts."""
    if isinstance(value, (list, tuple)):
        items = list(value)
    else:
        items = str(value or "").replace("，", ",").split(",")
    result: list[str] = []
    for item in items:
        host = str(item).strip()
        if host and host not in result:
            result.append(host)
    return result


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
        "extra_hosts": parse_host_list(
            os.getenv("VAILLANT_EXTRA_HOSTS")
            if os.getenv("VAILLANT_EXTRA_HOSTS") is not None
            else config.get("extra_hosts", [])
        ),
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
        merged["valueKind"] = (
            "cumulative" if str(merged.get("valueKind") or "") == "cumulative" else "usage"
        )
        merged["preset"] = str(merged.get("preset") or ("sgcc_app" if key == "electricity" else "custom"))
        if key == "electricity":
            # 明文密码只在提交瞬间用于计算 MD5，绝不落盘
            plain_password = merged.pop("sgccPassword", "")
            if plain_password:
                merged["sgccPasswordMd5"] = hashlib.md5(
                    str(plain_password).encode("utf-8")
                ).hexdigest()
            merged["sgccPasswordMd5"] = str(merged.get("sgccPasswordMd5") or "").strip().lower()
            merged["sgccUser"] = str(merged.get("sgccUser") or "").strip()
            merged["sgccSmsKey"] = str(merged.get("sgccSmsKey") or "").strip()
            if not str(merged.get("account") or "").strip():
                cached = read_sgcc_meters(str(DATA_DIR))
                if cached:
                    default = next((m for m in cached if m.get("isDefault")), cached[0])
                    merged["account"] = str(default.get("account") or "").strip()
        # 已移除手动录入模式，旧配置自动迁移到 HTTP 自动采集模板
        if str(merged.get("mode") or "") == "manual":
            merged["mode"] = "http"
        if merged["preset"] == "manual":
            default_preset = "kunlun_volume" if key == "gas" else "custom"
            merged["preset"] = default_preset
            template = UTILITY_PRESETS.get(key, {}).get(default_preset, {}).get("config", {})
            for field, value in template.items():
                if field not in ("preset", "mode"):
                    merged[field] = value
        merged["batch"] = bool(merged["batch"])
        raw_days = merged.get("historyDays")
        try:
            merged["historyDays"] = (
                max(0, min(int(raw_days), 1000)) if raw_days not in (None, "") else 31
            )
        except (TypeError, ValueError):
            merged["historyDays"] = 31
        result[key] = merged
    return result


def read_utility_config() -> dict[str, dict[str, Any]]:
    return normalize_utility(read_config_file().get("utility"))


def _sgcc_meter_info(account: str) -> dict[str, str]:
    """从国网登录缓存补全户名与地址（仅用于展示）。"""
    for meter in read_sgcc_meters(str(DATA_DIR)):
        if str(meter.get("account") or "").strip() == account:
            return {
                "name": str(meter.get("name") or "").strip(),
                "address": str(meter.get("address") or "").strip(),
            }
    return {"name": "", "address": ""}


def normalize_utility_accounts(
    raw: Any, utility: dict[str, dict[str, Any]] | None = None
) -> list[dict[str, Any]]:
    """维护多个户号档案；每个档案独立采集与存储，按 (key, account) 隔离。"""
    utility = utility if utility is not None else read_utility_config()
    source = raw if isinstance(raw, list) else []
    seen: set[tuple[str, str]] = set()
    result: list[dict[str, Any]] = []
    for item in source:
        if not isinstance(item, dict):
            continue
        key = str(item.get("key") or "gas").strip()
        if key not in UTILITY_KEYS:
            continue
        account = str(item.get("account") or "").strip()
        if not account or (key, account) in seen:
            continue
        seen.add((key, account))
        base = utility[key]
        try:
            history_days = max(0, min(int(item.get("historyDays", base.get("historyDays", 0)) or 0), 1000))
        except (TypeError, ValueError):
            history_days = 0
        try:
            interval = max(5, min(int(item.get("intervalMin") or base.get("intervalMin") or 720), 10080))
        except (TypeError, ValueError):
            interval = 720
        is_base_account = account == str(base.get("account") or "").strip()
        preset = str(item.get("preset") or (base.get("preset") if is_base_account else "") or "custom")
        if key == "electricity" and base.get("preset") == "sgcc_app" and preset == "custom":
            preset = "sgcc_app"
        info = _sgcc_meter_info(account) if key == "electricity" else {"name": "", "address": ""}
        display_name = str(item.get("name") or "").strip()
        if info["name"] and (not display_name or display_name == str(base.get("name") or "")):
            display_name = info["name"]
        mdm_code = str(item.get("mdmCode") or "").strip()
        if not mdm_code and is_base_account:
            mdm_code = str(base.get("mdmCode") or "").strip()
        result.append(
            {
                "id": str(item.get("id") or f"{key}-{account}"),
                "key": key,
                "account": account,
                "name": display_name,
                "address": str(item.get("address") or "").strip() or info["address"],
                "mdmCode": mdm_code,
                "preset": preset,
                "enabled": bool(item.get("enabled", True)),
                "tou": bool(item.get("tou", False)) if key == "electricity" else False,
                "historyDays": history_days,
                "intervalMin": interval,
            }
        )
    if not result:
        for key in UTILITY_KEYS:
            account = str(utility[key].get("account") or "").strip()
            if account and (key, account) not in seen:
                seen.add((key, account))
                base = utility[key]
                info = _sgcc_meter_info(account) if key == "electricity" else {"name": "", "address": ""}
                result.append(
                    {
                        "id": f"{key}-{account}",
                        "key": key,
                        "account": account,
                        "name": info["name"] or str(base.get("name") or ""),
                        "address": info["address"],
                        "mdmCode": str(base.get("mdmCode") or ""),
                        "preset": str(base.get("preset") or "custom"),
                        "enabled": bool(base.get("enabled")),
                        "tou": False,
                        "historyDays": int(base.get("historyDays") or 0),
                        "intervalMin": int(base.get("intervalMin") or 720),
                    }
                )
    return result


def sync_utility_accounts(
    utility: dict[str, dict[str, Any]], accounts: Any
) -> list[dict[str, Any]]:
    """主配置里保存的户号自动纳入档案，避免改户号时丢失旧户号。"""
    result = normalize_utility_accounts(accounts, utility)
    for key in UTILITY_KEYS:
        account = str(utility[key].get("account") or "").strip()
        if not account:
            continue
        existing = next((a for a in result if a["key"] == key and a["account"] == account), None)
        base = utility[key]
        if existing is not None:
            # 只同步主配置当前指向的户号，避免切换模板后把其他渠道的户号一并改掉
            existing["mdmCode"] = str(base.get("mdmCode") or existing["mdmCode"])
            existing["preset"] = str(base.get("preset") or existing["preset"])
            existing["historyDays"] = int(base.get("historyDays") or 0)
            existing["enabled"] = bool(base.get("enabled"))
            existing["intervalMin"] = int(base.get("intervalMin") or existing["intervalMin"])
        else:
            info = _sgcc_meter_info(account) if key == "electricity" else {"name": "", "address": ""}
            result.append(
                {
                    "id": f"{key}-{account}",
                    "key": key,
                    "account": account,
                    "name": info["name"] or str(base.get("name") or ""),
                    "address": info["address"],
                    "mdmCode": str(base.get("mdmCode") or ""),
                    "preset": str(base.get("preset") or "custom"),
                    "enabled": bool(base.get("enabled")),
                    "tou": False,
                    "historyDays": int(base.get("historyDays") or 0),
                    "intervalMin": int(base.get("intervalMin") or 720),
                }
            )
    return result


def read_utility_accounts(config: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    config = config if config is not None else read_config_file()
    raw_utility = config.get("utility") if isinstance(config.get("utility"), dict) else {}
    utility = normalize_utility(raw_utility)
    return sync_utility_accounts(utility, raw_utility.get("accounts"))


def write_config_file_raw(config: dict[str, Any]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    temp = CONFIG_PATH.with_suffix(".json.tmp")
    temp.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.replace(temp, CONFIG_PATH)
    except OSError:
        # Docker 单文件 bind mount 不允许跨 inode 替换，直接覆写原 inode
        CONFIG_PATH.write_text(temp.read_text(encoding="utf-8"), encoding="utf-8")
        temp.unlink(missing_ok=True)
    try:
        CONFIG_PATH.chmod(0o600)
    except OSError:
        pass


def write_utility_accounts(accounts: Any) -> list[dict[str, Any]]:
    current = read_config_file()
    raw_utility = current.get("utility") if isinstance(current.get("utility"), dict) else {}
    utility = normalize_utility(raw_utility)
    # 户号管理表格不提供渠道选择；未显式提交 preset 时保留档案原有渠道，避免被主配置模板覆盖
    existing = {
        (a["key"], a["account"]): a
        for a in normalize_utility_accounts(raw_utility.get("accounts"), utility)
    }
    if isinstance(accounts, list):
        for item in accounts:
            if not isinstance(item, dict):
                continue
            prev = existing.get(
                (str(item.get("key") or "gas").strip(), str(item.get("account") or "").strip())
            )
            if prev and not str(item.get("preset") or "").strip():
                item["preset"] = prev["preset"]
    normalized = sync_utility_accounts(utility, accounts)
    raw_utility["accounts"] = normalized
    current["utility"] = raw_utility
    write_config_file_raw(current)
    return normalized


def sync_sgcc_meter_accounts(
    meters: list[dict[str, Any]],
    selected: list[str] | None = None,
    tou_flags: dict[str, bool] | None = None,
) -> list[dict[str, Any]]:
    """仅把用户勾选的国网户号纳入档案并启用采集；未勾选户号不自动接入。

    tou_flags 按户号保存该户是否开通居民峰谷分时电价（独立配置）。
    """
    if not meters:
        return read_utility_accounts()
    valid = {str(m.get("account") or "").strip() for m in meters}
    chosen_set = {str(a).strip() for a in (selected or [])} & valid
    if not chosen_set:
        return read_utility_accounts()
    current = read_config_file()
    raw_utility = current.get("utility") if isinstance(current.get("utility"), dict) else {}
    utility = normalize_utility(raw_utility)
    accounts = normalize_utility_accounts(raw_utility.get("accounts"), utility)
    for meter in meters:
        account = str(meter.get("account") or "").strip()
        if not account:
            continue
        enabled = account in chosen_set
        existing = next(
            (a for a in accounts if a["key"] == "electricity" and a["account"] == account), None
        )
        name = str(meter.get("name") or "").strip()
        address = str(meter.get("address") or "").strip()
        if existing is not None:
            existing["preset"] = "sgcc_app"
            default_label = str(utility["electricity"].get("name") or "")
            if name and (not existing["name"] or existing["name"] == default_label):
                existing["name"] = name
            if address:
                existing["address"] = address
            existing["enabled"] = enabled
            if tou_flags is not None and account in tou_flags:
                existing["tou"] = bool(tou_flags[account])
        elif enabled:
            accounts.append({
                "id": f"electricity-{account}",
                "key": "electricity",
                "account": account,
                "name": name,
                "address": address,
                "mdmCode": "",
                "preset": "sgcc_app",
                "enabled": True,
                "tou": bool((tou_flags or {}).get(account, False)),
                "historyDays": int(utility["electricity"].get("historyDays") or 0),
                "intervalMin": int(utility["electricity"].get("intervalMin") or 720),
            })
    elec = raw_utility.get("electricity") if isinstance(raw_utility.get("electricity"), dict) else {}
    chosen = next(
        (m for m in meters if str(m.get("account") or "").strip() in chosen_set and m.get("isDefault")),
        None,
    ) or next((m for m in meters if str(m.get("account") or "").strip() in chosen_set), meters[0])
    elec["account"] = str(chosen.get("account") or "").strip()
    if not elec.get("preset"):
        elec["preset"] = "sgcc_app"
    raw_utility["electricity"] = elec
    raw_ui = current.get("ui") if isinstance(current.get("ui"), dict) else {}
    view_accounts = raw_ui.get("utilityAccounts")
    view_accounts = view_accounts if isinstance(view_accounts, dict) else {}
    if str(view_accounts.get("electricity") or "").strip() not in chosen_set:
        view_accounts["electricity"] = elec["account"]
        raw_ui["utilityAccounts"] = view_accounts
        current["ui"] = raw_ui
    raw_utility["accounts"] = accounts
    current["utility"] = raw_utility
    write_config_file_raw(current)
    return accounts


def sync_cdgas_accounts(
    meters: list[dict[str, Any]], selected: list[str] | None = None
) -> list[dict[str, Any]]:
    """把登录后勾选的成都燃气卡纳入多户号档案；未勾选的成都燃气户号停止采集。"""
    if not meters:
        return read_utility_accounts()
    by_account = {
        str(m.get("account") or "").strip(): m for m in meters if str(m.get("account") or "").strip()
    }
    chosen_set = {str(a).strip() for a in (selected or [])} & set(by_account)
    if not chosen_set:
        return read_utility_accounts()
    current = read_config_file()
    raw_utility = current.get("utility") if isinstance(current.get("utility"), dict) else {}
    utility = normalize_utility(raw_utility)
    accounts = normalize_utility_accounts(raw_utility.get("accounts"), utility)
    for item in accounts:
        if item["key"] == "gas" and item["preset"] == "cdgas_iot":
            item["enabled"] = item["account"] in chosen_set
    for account in sorted(chosen_set):
        meter = by_account.get(account, {})
        existing = next(
            (a for a in accounts if a["key"] == "gas" and a["account"] == account), None
        )
        if existing is not None:
            existing["preset"] = "cdgas_iot"
            existing["enabled"] = True
            if meter.get("name") and not existing["name"]:
                existing["name"] = str(meter["name"]).strip()
            if meter.get("address") and not existing["address"]:
                existing["address"] = str(meter["address"]).strip()
        else:
            accounts.append({
                "id": f"gas-{account}",
                "key": "gas",
                "account": account,
                "name": str(meter.get("name") or "").strip(),
                "address": str(meter.get("address") or "").strip(),
                "mdmCode": "",
                "preset": "cdgas_iot",
                "enabled": True,
                "tou": False,
                "historyDays": int(utility["gas"].get("historyDays") or 0),
                "intervalMin": int(utility["gas"].get("intervalMin") or 720),
            })
    gas = dict(raw_utility.get("gas") or {})
    chosen = next(
        (a for a in sorted(chosen_set) if by_account.get(a, {}).get("isDefault")),
        None,
    ) or sorted(chosen_set)[0]
    gas["account"] = chosen
    gas["preset"] = "cdgas_iot"
    raw_utility["gas"] = gas
    raw_utility["accounts"] = accounts
    current["utility"] = raw_utility
    raw_ui = current.get("ui") if isinstance(current.get("ui"), dict) else {}
    view = raw_ui.get("utilityAccounts") if isinstance(raw_ui.get("utilityAccounts"), dict) else {}
    if str(view.get("gas") or "").strip() not in chosen_set:
        view["gas"] = chosen
        raw_ui["utilityAccounts"] = view
        current["ui"] = raw_ui
    write_config_file_raw(current)
    return accounts


UTILITY_CHANNEL_LABELS: dict[str, dict[str, str]] = {
    "electricity": {
        "sgcc_app": "居民用电（网上国网）",
        "custom": "居民用电（自定义接口）",
    },
    "gas": {
        "cdgas_iot": "燃气（成都燃气）",
        "kunlun_official": "燃气（中石油昆仑燃气）",
        "kunlun_volume": "燃气（中石油昆仑燃气）",
        "kunlun_reading": "燃气（中石油昆仑燃气）",
        "kunlun_daily": "燃气（中石油昆仑燃气）",
        "custom": "燃气（自定义接口）",
    },
}


def utility_channel_label(key: str, preset: str, mdm_code: str = "") -> str:
    """按实际接入渠道生成展示名称，避免与当前展示户号不符。"""
    label = UTILITY_CHANNEL_LABELS.get(key, {}).get(str(preset or ""))
    if key == "gas" and label and str(preset or "").startswith("kunlun"):
        region = KUNLUN_REGION_BY_CODE.get(str(mdm_code or "").strip())
        if region:
            label = f"燃气（{region['label']}）"
    return label or ("居民用电" if key == "electricity" else "燃气")


def utility_targets(
    config: dict[str, Any] | None = None,
) -> list[tuple[str, dict[str, Any], str]]:
    """生成 (key, cfg, account) 采集目标列表，多户号各自独立采集。"""
    config = config if config is not None else read_config_file()
    utility = normalize_utility(config.get("utility"))
    accounts = normalize_utility_accounts(
        (config.get("utility") or {}).get("accounts"), utility
    )
    targets: list[tuple[str, dict[str, Any], str]] = []
    covered: set[tuple[str, str]] = set()
    for profile in accounts:
        if not profile["enabled"]:
            continue
        key = profile["key"]
        account = profile["account"]
        cfg = dict(utility[key])
        for name in (
            "account", "mdmCode", "preset", "historyDays", "intervalMin", "name", "enabled"
        ):
            cfg[name] = profile[name]
        targets.append((key, cfg, account))
        covered.add((key, account))
    for key in UTILITY_KEYS:
        base = utility[key]
        account = str(base.get("account") or "").strip()
        if (key, account) in covered:
            continue
        targets.append((key, base, account))
    return targets


def read_ui_config() -> dict[str, Any]:
    raw = read_config_file().get("ui")
    source = raw if isinstance(raw, dict) else {}
    view = source.get("utilityAccounts")
    view = view if isinstance(view, dict) else {}
    return {
        "showUtility": bool(source.get("showUtility", False)),
        "electricityTou": bool(source.get("electricityTou", False)),
        "utilityAccounts": {
            key: str(view.get(key) or "").strip() for key in UTILITY_KEYS
        },
    }


def write_utility_config(payload: Any) -> dict[str, Any]:
    current = read_config_file()
    if isinstance(payload, dict) and isinstance(payload.get("utility"), dict):
        utility_payload: Any = payload.get("utility")
        ui_payload = payload.get("ui")
        show_utility = payload.get("showUtility")
    else:
        utility_payload = payload
        ui_payload = None
        show_utility = payload.get("showUtility") if isinstance(payload, dict) else None
    if isinstance(ui_payload, dict) and "showUtility" in ui_payload:
        show_utility = ui_payload.get("showUtility")
    raw_ui = current.get("ui")
    ui_source = raw_ui if isinstance(raw_ui, dict) else {}
    # 按分区保存时只提交部分 utility 数据，与已有配置逐项合并，避免未提交分区被默认值覆盖
    incoming_accounts = (
        utility_payload.get("accounts") if isinstance(utility_payload, dict) else None
    )
    incoming_pull_times = (
        utility_payload.get("pullTimes") if isinstance(utility_payload, dict) else None
    )
    incoming_pull_times = (
        payload.get("pullTimes") if incoming_pull_times is None and isinstance(payload, dict)
        else incoming_pull_times
    )
    existing_utility = (
        current.get("utility") if isinstance(current.get("utility"), dict) else {}
    )
    merged_utility: dict[str, Any] = {}
    for key in UTILITY_KEYS:
        base_item = existing_utility.get(key)
        combined = dict(base_item) if isinstance(base_item, dict) else {}
        incoming_item = utility_payload.get(key) if isinstance(utility_payload, dict) else None
        if isinstance(incoming_item, dict):
            combined.update(incoming_item)
        merged_utility[key] = combined
    utility_payload = merged_utility
    current_show = bool(ui_source.get("showUtility", False))
    current_tou = bool(ui_source.get("electricityTou", False))
    incoming_tou = None
    if isinstance(ui_payload, dict) and "electricityTou" in ui_payload:
        incoming_tou = ui_payload.get("electricityTou")
    if incoming_tou is None and isinstance(payload, dict) and "electricityTou" in payload:
        incoming_tou = payload.get("electricityTou")
    saved_view = ui_source.get("utilityAccounts")
    saved_view = saved_view if isinstance(saved_view, dict) else {}
    incoming_view = None
    if isinstance(ui_payload, dict):
        incoming_view = ui_payload.get("utilityAccounts", ui_payload.get("viewAccounts"))
    if incoming_view is None and isinstance(payload, dict):
        incoming_view = payload.get("viewAccounts", payload.get("utilityAccounts"))
    view_accounts = {key: str(saved_view.get(key) or "").strip() for key in UTILITY_KEYS}
    if isinstance(incoming_view, dict):
        for key in UTILITY_KEYS:
            if key in incoming_view:
                view_accounts[key] = str(incoming_view.get(key) or "").strip()
    normalized_utility = normalize_utility(utility_payload)
    old_gas = ((current.get("utility") or {}).get("gas") or {})
    if not normalized_utility["gas"].get("cdgasPassword"):
        normalized_utility["gas"]["cdgasPassword"] = str(old_gas.get("cdgasPassword") or "")
    old_electricity = ((current.get("utility") or {}).get("electricity") or {})
    if not normalized_utility["electricity"].get("sgccPasswordMd5"):
        normalized_utility["electricity"]["sgccPasswordMd5"] = str(
            old_electricity.get("sgccPasswordMd5") or ""
        ).strip().lower()
    previous_accounts = (
        (current.get("utility") or {}).get("accounts")
        if isinstance(current.get("utility"), dict)
        else None
    )
    accounts = sync_utility_accounts(
        normalized_utility, incoming_accounts if incoming_accounts is not None else previous_accounts
    )
    current["utility"] = dict(normalized_utility)
    current["utility"]["accounts"] = accounts
    current["utility"]["pullTimes"] = parse_pull_times(
        existing_utility.get("pullTimes") if incoming_pull_times is None else incoming_pull_times
    )
    current["ui"] = {
        "showUtility": current_show if show_utility is None else bool(show_utility),
        "electricityTou": current_tou if incoming_tou is None else bool(incoming_tou),
        "utilityAccounts": view_accounts,
    }
    write_config_file_raw(current)
    return {
        "utility": public_utility_config(),
        "accounts": read_utility_accounts(),
        "ui": read_ui_config(),
        "pullTimes": current["utility"]["pullTimes"],
    }


def public_utility_config(raw: dict[str, dict[str, Any]] | None = None) -> dict[str, dict[str, Any]]:
    """对前端隐藏国密码摘要与新设备短信 key，只回报是否已配置。"""
    source = raw if raw is not None else read_utility_config()
    result: dict[str, dict[str, Any]] = {}
    for key, item in source.items():
        clean = dict(item)
        if key == "electricity":
            clean["sgccHasPassword"] = bool(clean.pop("sgccPasswordMd5", ""))
            clean.pop("sgccPassword", None)
            clean.pop("sgccSmsKey", None)
        elif key == "gas":
            clean["cdgasHasPassword"] = bool(clean.pop("cdgasPassword", ""))
        result[key] = clean
    return result


RELEASE_CACHE_TTL = 1800  # 版本检查每半小时一次
RELEASE_ERROR_TTL = 60
_RELEASE_CACHE: dict[str, Any] = {"ts": 0.0, "data": None, "error": ""}


def parse_version_tag(tag: str) -> tuple[int, ...]:
    match = re.search(r"(\d+)\.(\d+)\.(\d+)", str(tag or ""))
    return tuple(int(part) for part in match.groups()) if match else (0, 0, 0)


def fetch_github_releases() -> tuple[list[dict[str, Any]], str]:
    """读取 GitHub Releases；优先系统 curl 以复用容器网络与 TLS 环境。"""
    now = time.time()
    if _RELEASE_CACHE["data"] is not None and now - _RELEASE_CACHE["ts"] < RELEASE_CACHE_TTL:
        return list(_RELEASE_CACHE["data"]), str(_RELEASE_CACHE["error"] or "")
    raw = ""
    error = ""
    headers = [
        "-H", "Accept: application/vnd.github+json",
        "-H", "User-Agent: vaillant-dashboard",
    ]
    try:
        proc = subprocess.run(
            ["curl", "-fsSL", "--max-time", "12", *headers, GITHUB_RELEASES_API],
            capture_output=True, text=True, timeout=15,
        )
        if proc.returncode == 0:
            raw = proc.stdout
        else:
            error = (proc.stderr or "").strip()[-200:] or f"curl exit {proc.returncode}"
    except Exception as exc:  # noqa: BLE001
        error = str(exc)
    if not raw:
        try:
            request = urllib.request.Request(
                GITHUB_RELEASES_API,
                headers={"Accept": "application/vnd.github+json", "User-Agent": "vaillant-dashboard"},
            )
            with urllib.request.urlopen(request, timeout=12) as response:
                raw = response.read().decode("utf-8")
            error = ""
        except Exception as exc:  # noqa: BLE001
            error = str(exc)
    releases: list[dict[str, Any]] = []
    try:
        payload = json.loads(raw)
        if isinstance(payload, list):
            for item in payload:
                if not isinstance(item, dict):
                    continue
                assets = []
                for asset in item.get("assets") or []:
                    if not isinstance(asset, dict):
                        continue
                    name = str(asset.get("name") or "")
                    url = str(asset.get("browser_download_url") or "")
                    if url:
                        assets.append({
                            "name": name,
                            "size": int(asset.get("size") or 0),
                            "downloadUrl": url,
                        })
                releases.append({
                    "tag": str(item.get("tag_name") or ""),
                    "name": str(item.get("name") or item.get("tag_name") or ""),
                    "body": str(item.get("body") or ""),
                    "htmlUrl": str(item.get("html_url") or ""),
                    "publishedAt": str(item.get("published_at") or ""),
                    "prerelease": bool(item.get("prerelease")),
                    "assets": assets,
                })
    except (ValueError, TypeError) as exc:
        error = error or f"解析 Releases 失败：{exc}"
    if releases:
        error = ""
    # 失败时只缓存 1 分钟，避免限流恢复后长时间拿不到新版本
    ts = now if releases else now - (RELEASE_CACHE_TTL - RELEASE_ERROR_TTL)
    cached = _RELEASE_CACHE["data"] or []
    _RELEASE_CACHE.update({"ts": ts, "data": releases or cached, "error": error})
    return releases or list(cached), error


def app_release_info(refresh: bool = False) -> dict[str, Any]:
    """返回当前版本、项目信息及是否存在可更新的 GitHub Release。"""
    if refresh:
        _RELEASE_CACHE["ts"] = 0.0
    releases, error = fetch_github_releases()
    current = APP_VERSION
    current_ver = parse_version_tag(current)
    newer = [
        item for item in releases
        if not item["prerelease"] and item["tag"] and parse_version_tag(item["tag"]) > current_ver
    ]
    newer.sort(key=lambda item: parse_version_tag(item["tag"]), reverse=True)
    return {
        "version": current,
        "gitUrl": GITHUB_URL,
        "inviteCode": WANGYUNLIAN_INVITE_CODE,
        "inviteUrl": WANGYUNLIAN_INVITE_URL,
        "qrUrl": WECHAT_MP_QR_URL,
        "updateAvailable": bool(newer),
        "latest": newer[0] if newer else None,
        "newReleases": newer,
        "checkedAt": time.time(),
        "checkIntervalSec": RELEASE_CACHE_TTL,
        "error": error,
    }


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
            "VAILLANT_EXTRA_HOSTS",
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
        "extraHosts": config["extra_hosts"],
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
    if "extraHosts" in payload or "extra_hosts" in payload:
        extra_raw = payload.get("extraHosts", payload.get("extra_hosts"))
    else:
        extra_raw = current.get("extra_hosts", [])
    extra_hosts = parse_host_list(extra_raw)
    data = {
        "demo": demo,
        "username": username,
        "password": password,
        "device_id": device_id,
        "host": str(current.get("host") or "127.0.0.1"),
        "port": int(current.get("port") or 8765),
        "tailscale_host": str(current.get("tailscale_host") or ""),
        "extra_hosts": extra_hosts,
        "utility": current.get("utility", {}),
        "ui": current.get("ui", {}),
    }
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    temp = CONFIG_PATH.with_suffix(".json.tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.replace(temp, CONFIG_PATH)
    except OSError:
        # Docker 单文件 bind mount 不允许跨 inode 替换，直接覆写原 inode
        CONFIG_PATH.write_text(temp.read_text(encoding="utf-8"), encoding="utf-8")
        temp.unlink(missing_ok=True)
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
                CREATE TABLE IF NOT EXISTS utility_fetch_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    key TEXT NOT NULL,
                    account TEXT NOT NULL DEFAULT '',
                    channel TEXT NOT NULL DEFAULT '',
                    trigger TEXT NOT NULL DEFAULT 'auto',
                    status TEXT NOT NULL DEFAULT 'ok',
                    duration_ms INTEGER NOT NULL DEFAULT 0,
                    added INTEGER NOT NULL DEFAULT 0,
                    updated INTEGER NOT NULL DEFAULT 0,
                    first_date TEXT NOT NULL DEFAULT '',
                    last_date TEXT NOT NULL DEFAULT '',
                    message TEXT NOT NULL DEFAULT '',
                    detail TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_utility_fetch_ts ON utility_fetch_logs(ts DESC);
                CREATE INDEX IF NOT EXISTS idx_utility_fetch_key ON utility_fetch_logs(key, account, ts DESC);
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
            self._migrate_utility_accounts(conn)
        self.backfill_inferred_events()

    @staticmethod
    def _migrate_utility_accounts(conn: sqlite3.Connection) -> None:
        """能耗记录按户号隔离：重建表，去掉不含户号的旧唯一约束。"""
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(utility_records)")}
        if "account" in columns:
            return
        legacy_account = ""
        try:
            legacy_account = str(read_utility_config().get("gas", {}).get("account") or "").strip()
        except Exception:
            pass
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("BEGIN")
        conn.execute(
            """
            CREATE TABLE utility_records_new (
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
                account TEXT NOT NULL DEFAULT '',
                UNIQUE(key, date, source, account)
            )
            """
        )
        conn.execute(
            """
            INSERT INTO utility_records_new
                (id, key, date, ts, usage, cost, unit, note, source, raw_json, created_at, account)
            SELECT id, key, date, ts, usage, cost, unit, note, source, raw_json, created_at,
                   CASE WHEN key = 'gas' AND source = 'http' THEN ? ELSE '' END
            FROM utility_records
            """,
            (legacy_account,),
        )
        conn.execute("DROP TABLE utility_records")
        conn.execute("ALTER TABLE utility_records_new RENAME TO utility_records")
        conn.execute("CREATE INDEX idx_utility_key_date ON utility_records(key, date DESC)")
        conn.execute("CREATE INDEX idx_utility_account ON utility_records(key, account, date DESC)")
        conn.execute("COMMIT")
        conn.execute("PRAGMA foreign_keys=ON")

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

    @staticmethod
    def _is_duplicate(
        prev: sqlite3.Row | None,
        ts: float,
        s_code: int | None,
        flow: float | None,
        ret: float | None,
        pump: int | None,
    ) -> bool:
        if prev is None or ts - float(prev["ts"]) >= DUPLICATE_WINDOW_SEC:
            return False
        return (
            prev["s_code"] == s_code
            and prev["flow_temperature"] == flow
            and prev["return_temperature"] == ret
            and prev["pump_status"] == pump
        )

    @staticmethod
    def _is_inferred_heating(
        prev_code: int | None,
        prev_flow: float | None,
        prev_pump: int | None,
        cur_code: int | None,
        cur_flow: float | None,
        cur_pump: int | None,
    ) -> bool:
        """S.4 被 2 分钟采样跳过时：预运行/点火 -> 后延时 + 明显升温 => 补判燃烧。"""
        # S.5/6/7 本身就是水泵/风机延时状态；增量推送常缺 pump_status，不据此判定
        if cur_code not in CH_POST_CODES or cur_flow is None:
            return False
        if cur_flow < CH_POST_MIN_TEMP:
            return False
        if prev_code in CH_POST_CODES and prev_flow is not None and prev_flow >= CH_POST_MIN_TEMP:
            return False
        if prev_code in CH_PRE_CODES:
            return True
        return prev_flow is None or (cur_flow - prev_flow) >= CH_POST_TEMP_RISE

    @staticmethod
    def _insert_inferred_event(
        conn: sqlite3.Connection,
        start_ts: float,
        end_ts: float,
        end_code: int | None,
        source: str,
    ) -> bool:
        overlap = conn.execute(
            """
            SELECT 1 FROM events
            WHERE category = 'heating'
              AND start_ts < ?
              AND (end_ts IS NULL OR end_ts > ?)
            LIMIT 1
            """,
            (end_ts + 5, start_ts - 5),
        ).fetchone()
        if overlap is not None:
            return False
        duration = max(0.0, end_ts - start_ts) / 60.0
        conn.execute(
            """
            INSERT INTO events (
                category, start_ts, end_ts, last_burn_ts, duration_min,
                confirmed_min, start_code, end_code, source, note
            ) VALUES ('heating', ?, ?, ?, ?, ?, 4, ?, ?, ?)
            """,
            (
                start_ts,
                end_ts,
                end_ts,
                duration,
                duration,
                end_code,
                source,
                f"补判：S.{end_code} 高温后延时",
            ),
        )
        return True

    def backfill_inferred_events(self, since: float = 0.0) -> int:
        """扫描历史样本，补齐被采样跳过的燃烧事件（幂等）。"""
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT ts, s_code, flow_temperature, return_temperature, pump_status, raw_json
                FROM samples WHERE ts >= ? ORDER BY ts ASC
                """,
                (since,),
            ).fetchall()
            clean: list[sqlite3.Row] = []
            prev: sqlite3.Row | None = None
            for row in rows:
                if self._is_duplicate(
                    prev,
                    float(row["ts"]),
                    row["s_code"],
                    row["flow_temperature"],
                    row["return_temperature"],
                    row["pump_status"],
                ):
                    continue
                clean.append(row)
                prev = row
            added = 0
            for index in range(1, len(clean)):
                earlier, current = clean[index - 1], clean[index]
                if self._is_inferred_heating(
                    earlier["s_code"],
                    earlier["flow_temperature"],
                    earlier["pump_status"],
                    current["s_code"],
                    current["flow_temperature"],
                    current["pump_status"],
                ):
                    if self._insert_inferred_event(
                        conn,
                        float(earlier["ts"]),
                        float(current["ts"]),
                        current["s_code"],
                        "inferred",
                    ):
                        added += 1
            return added

    def ingest(self, attrs: dict[str, Any], source: str = "cloud") -> dict[str, Any]:
        now = time.time()
        s_code = parse_s_code(attrs.get("burn_status"))
        category = BURN_CODES.get(s_code, (None, None))[0] if s_code is not None else None
        raw_status = None if attrs.get("burn_status") is None else str(attrs.get("burn_status"))
        flow = as_float(attrs.get("Flow_temperature"))
        ret = as_float(attrs.get("return_temperature"))
        pump = as_int(attrs.get("pump_status"))
        with self.connect() as conn:
            prev_sample = conn.execute("SELECT * FROM samples ORDER BY id DESC LIMIT 1").fetchone()
            if self._is_duplicate(prev_sample, now, s_code, flow, ret, pump):
                return {
                    "ts": float(prev_sample["ts"]),
                    "s_code": s_code,
                    "category": category,
                    "event": None,
                    "dedup": True,
                }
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
                    flow,
                    ret,
                    first_float(attrs, DHW_SETPOINT_KEYS),
                    as_float(attrs.get("DHW_readSetPoint")),
                    first_float(attrs, CH_WATER_SETPOINT_KEYS),
                    first_float(attrs, DHW_FLOW_KEYS),
                    as_float(attrs.get("Room_Temperature")),
                    as_float(attrs.get("Outdoor_Temperature")),
                    as_float(attrs.get("Tank_temperature")),
                    pump,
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

            inferred = False
            if prev_sample is not None and self._is_inferred_heating(
                prev_sample["s_code"],
                prev_sample["flow_temperature"],
                prev_sample["pump_status"],
                s_code,
                flow,
                pump,
            ):
                inferred = self._insert_inferred_event(
                    conn, float(prev_sample["ts"]), now, s_code, source + "_inferred"
                )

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

            return {
                "ts": now,
                "s_code": s_code,
                "category": category,
                "event": event_action,
                "inferred": inferred,
            }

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
        account: str = "",
        _stats: dict[str, Any] | None = None,
    ) -> None:
        raw_text = None
        if raw is not None:
            try:
                raw_text = json.dumps(raw, ensure_ascii=False, default=str)
            except (TypeError, ValueError):
                raw_text = str(raw)
        now = time.time()
        norm_key = str(key)
        norm_date = str(date)
        norm_account = str(account or "").strip()
        with self.connect() as conn:
            if _stats is not None:
                existed = conn.execute(
                    """SELECT id FROM utility_records
                       WHERE key=? AND date=? AND source=? AND account=?""",
                    (norm_key, norm_date, source, norm_account),
                ).fetchone()
                if existed is None:
                    _stats["added"] = int(_stats.get("added", 0)) + 1
                else:
                    _stats["updated"] = int(_stats.get("updated", 0)) + 1
                _stats.setdefault("dates", []).append(norm_date)
            conn.execute(
                """
                INSERT INTO utility_records
                    (key, date, ts, usage, cost, unit, note, source, raw_json, created_at, account)
                VALUES (?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(key, date, source, account) DO UPDATE SET
                    ts=excluded.ts, usage=excluded.usage, cost=excluded.cost,
                    unit=excluded.unit, note=excluded.note,
                    raw_json=excluded.raw_json, created_at=excluded.created_at
                """,
                (
                    norm_key, norm_date, now, float(usage), cost, unit, note,
                    source, raw_text, now, norm_account,
                ),
            )

    def utility_records(
        self,
        key: str | None = None,
        days: int = 30,
        limit: int = 400,
        account: str | None = None,
    ) -> list[dict[str, Any]]:
        since = time.time() - max(1, min(days, 3660)) * 86400
        clauses = ["ts >= ?"]
        params: list[Any] = [since]
        if key:
            clauses.append("key = ?")
            params.append(key)
        if account is not None:
            clauses.append("account = ?")
            params.append(str(account).strip())
        with self.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT id, key, date, ts, usage, cost, unit, note, source, raw_json, account
                FROM utility_records
                WHERE {' AND '.join(clauses)}
                ORDER BY date DESC, id DESC
                LIMIT ?
                """,
                (*params, limit),
            ).fetchall()
        records: list[dict[str, Any]] = []
        for row in rows:
            raw_text = row["raw_json"]
            records.append({
                "id": row["id"],
                "key": row["key"],
                "date": row["date"],
                "ts": row["ts"],
                "usage": row["usage"],
                "cost": row["cost"],
                "unit": row["unit"],
                "note": row["note"],
                "source": row["source"],
                "raw": raw_text,
                "bands": _extract_bands(raw_text),
                "account": row["account"],
            })
        self._attach_electricity_estimates(records)
        return records

    def _attach_electricity_estimates(self, records: list[dict[str, Any]]) -> None:
        """为电力日记录附加阶梯电价预估（非分时 + 峰谷分时两种口径）。

        阶梯按年度累计，需要该年度完整日明细，因此单独从库里取同户号全年数据，
        不受本次查询 days/limit 限制。预估仅作为未出账日费用与峰谷对比依据。
        """
        elec = [
            r for r in records
            if r.get("key") == "electricity" and not str(r.get("source") or "").endswith("_month")
        ]
        if not elec:
            return
        legacy_tou = bool(read_ui_config().get("electricityTou", False))
        tou_by_account = {
            str(item.get("account") or ""): bool(item.get("tou", False))
            for item in read_utility_accounts()
            if item.get("key") == "electricity"
        }
        tiers = UTILITY_TIERS["electricity"]["periods"][0]["tiers"]
        accounts = sorted({str(r.get("account") or "") for r in elec})
        years = sorted({
            str(r.get("date") or "")[:4] for r in elec
            if len(str(r.get("date") or "")) >= 4 and str(r.get("date"))[:4].isdigit()
        })
        if not accounts or not years:
            return
        placeholders = ",".join("?" for _ in accounts)
        sql = (
            "SELECT account, date, usage, raw_json FROM utility_records "
            "WHERE key = 'electricity' AND source NOT LIKE '%_month' "
            f"AND date >= ? AND date <= ? AND account IN ({placeholders})"
        )
        with self.connect() as conn:
            db_rows = conn.execute(sql, (years[0] + "-01-01", years[-1] + "-12-31", *accounts)).fetchall()
        # 同户号同一天多来源时只取用量最大的一条，避免重复累计阶梯电量
        per_day: dict[tuple[str, str], tuple[float, float]] = {}
        for row in db_rows:
            date = str(row["date"] or "")
            if len(date) < 10:
                continue
            account = str(row["account"] or "")
            usage = float(row["usage"] or 0.0)
            bands = _extract_bands(row["raw_json"])
            valley = float(bands.get("valley") or 0.0) if bands else 0.0
            key = (account, date)
            prev = per_day.get(key)
            if prev is None or usage > prev[0]:
                per_day[key] = (usage, valley)
        grouped: dict[tuple[str, str], list[tuple[str, float, float]]] = {}
        for (account, date), (usage, valley) in per_day.items():
            grouped.setdefault((account, date[:4]), []).append((date, usage, valley))
        estimates: dict[tuple[str, str], dict[str, Any]] = {}
        for (account, _year), items in grouped.items():
            items.sort(key=lambda x: x[0])
            tou_on = tou_by_account.get(account, legacy_tou)
            cum = 0.0
            for date, usage, valley in items:
                estimate = _electricity_day_estimate(usage, cum, valley, tiers, tou_on)
                estimates[(account, date)] = estimate
                cum = estimate["annualUsage"]
        for record in elec:
            record["estimate"] = estimates.get(
                (str(record.get("account") or ""), str(record.get("date") or ""))
            )

    def utility_accounts(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT key, account, COUNT(*) AS count, MIN(date) AS firstDate, MAX(date) AS lastDate,
                       GROUP_CONCAT(DISTINCT source) AS sources
                FROM utility_records
                GROUP BY key, account
                ORDER BY key, account
                """
            ).fetchall()
        result = [dict(row) for row in rows]
        for item in result:
            raw = str(item.pop("sources", "") or "")
            item["sources"] = sorted({s for s in raw.split(",") if s})
        return result

    def utility_summary(
        self, key: str, days: int = 30, account: str | None = None
    ) -> dict[str, Any]:
        records = self.utility_records(key, days, 1000, account=account)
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

    def add_utility_fetch_log(
        self,
        key: str,
        account: str = "",
        channel: str = "",
        trigger: str = "auto",
        status: str = "ok",
        duration_ms: int = 0,
        added: int = 0,
        updated: int = 0,
        first_date: str = "",
        last_date: str = "",
        message: str = "",
        detail: Any = None,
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
                INSERT INTO utility_fetch_logs
                    (ts, key, account, channel, trigger, status, duration_ms,
                     added, updated, first_date, last_date, message, detail)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    time.time(), str(key), str(account or ""), str(channel or ""),
                    str(trigger or "auto"), str(status or "ok"), int(duration_ms or 0),
                    int(added or 0), int(updated or 0), str(first_date or ""),
                    str(last_date or ""), str(message or ""), detail_text,
                ),
            )

    def query_utility_fetch_logs(
        self,
        start: float,
        end: float,
        key: str | None = None,
        account: str | None = None,
        status: str | None = None,
        trigger: str | None = None,
        keyword: str | None = None,
        limit: int = 300,
    ) -> dict[str, Any]:
        clauses = ["ts >= ?", "ts <= ?"]
        params: list[Any] = [start, end]
        if key:
            clauses.append("key = ?")
            params.append(key)
        if account:
            clauses.append("account = ?")
            params.append(account)
        if status:
            clauses.append("status = ?")
            params.append(status)
        if trigger:
            clauses.append("trigger = ?")
            params.append(trigger)
        if keyword:
            like = f"%{keyword}%"
            clauses.append("(message LIKE ? OR channel LIKE ? OR account LIKE ? OR first_date LIKE ? OR last_date LIKE ?)")
            params.extend([like] * 5)
        where = " AND ".join(clauses)
        with self.connect() as conn:
            total = conn.execute(
                f"SELECT COUNT(*) AS n FROM utility_fetch_logs WHERE {where}", params
            ).fetchone()["n"]
            bounds = conn.execute(
                f"SELECT MIN(ts) AS lo, MAX(ts) AS hi FROM utility_fetch_logs WHERE {where}",
                params,
            ).fetchone()
            rows = conn.execute(
                f"""
                SELECT id, ts, key, account, channel, trigger, status, duration_ms,
                       added, updated, first_date, last_date, message, detail
                FROM utility_fetch_logs
                WHERE {where}
                ORDER BY ts DESC, id DESC
                LIMIT ?
                """,
                (*params, max(1, min(limit, 5000))),
            ).fetchall()
            facets = conn.execute(
                "SELECT DISTINCT key, account, status, trigger FROM utility_fetch_logs"
            ).fetchall()
        return {
            "logs": [dict(row) for row in rows],
            "total": total,
            "oldestTs": bounds["lo"],
            "newestTs": bounds["hi"],
            "keys": sorted({r["key"] for r in facets if r["key"]}),
            "accounts": sorted({r["account"] for r in facets if r["account"]}),
            "statuses": sorted({r["status"] for r in facets if r["status"]}),
            "triggers": sorted({r["trigger"] for r in facets if r["trigger"]}),
        }

    def cleanup_utility_fetch_logs(self, before_ts: float) -> int:
        with self.connect() as conn:
            cursor = conn.execute(
                "DELETE FROM utility_fetch_logs WHERE ts < ?", (before_ts,)
            )
            return cursor.rowcount

    def query_utility_history(
        self,
        key: str | None = None,
        account: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        source: str | None = None,
        keyword: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        clauses: list[str] = []
        params: list[Any] = []
        if key:
            clauses.append("key = ?")
            params.append(key)
        if account:
            clauses.append("account = ?")
            params.append(account)
        if date_from:
            clauses.append("date >= ?")
            params.append(date_from)
        if date_to:
            clauses.append("date <= ?")
            params.append(date_to)
        if source:
            clauses.append("source = ?")
            params.append(source)
        if keyword:
            clauses.append("(note LIKE ? OR date LIKE ? OR source LIKE ? OR account LIKE ?)")
            like = f"%{keyword}%"
            params.extend([like] * 4)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with self.connect() as conn:
            total = conn.execute(
                f"SELECT COUNT(*) AS n FROM utility_records{where}", params
            ).fetchone()["n"]
            rows = conn.execute(
                f"""
                SELECT id, key, date, ts, usage, cost, unit, note, source, account, created_at
                FROM utility_records{where}
                ORDER BY date DESC, id DESC
                LIMIT ? OFFSET ?
                """,
                (*params, max(1, min(limit, 500)), max(0, offset)),
            ).fetchall()
            sources = conn.execute("SELECT DISTINCT source FROM utility_records").fetchall()
        return {
            "records": [dict(row) for row in rows],
            "total": total,
            "sources": sorted({r["source"] for r in sources if r["source"]}),
        }

    def update_utility_record(
        self,
        record_id: int,
        usage: float,
        cost: float | None,
        note: str,
    ) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT id, key, date, usage, cost, note, account FROM utility_records WHERE id=?",
                (int(record_id),),
            ).fetchone()
            if row is None:
                return None
            conn.execute(
                """UPDATE utility_records
                   SET usage=?, cost=?, note=?, ts=?, created_at=?
                   WHERE id=?""",
                (float(usage), cost, str(note or ""), time.time(), time.time(), int(record_id)),
            )
            return dict(row)

    def delete_utility_record(self, record_id: int) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT id, key, date, usage, cost, note, account FROM utility_records WHERE id=?",
                (int(record_id),),
            ).fetchone()
            if row is None:
                return None
            conn.execute("DELETE FROM utility_records WHERE id=?", (int(record_id),))
            return dict(row)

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
        prev_point: dict[str, Any] | None = None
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
            if (
                prev_point is not None
                and float(point["ts"]) - float(prev_point["ts"]) < DUPLICATE_WINDOW_SEC
                and all(
                    point[key] == prev_point[key]
                    for key in ("sCode", "flowTemp", "returnTemp", "pump")
                )
            ):
                continue
            s_code = point["sCode"]
            point["burning"] = s_code in BURN_CODES if s_code is not None else None
            point["chBurning"] = s_code == 4 if s_code is not None else None
            point["dhwBurning"] = s_code in (14, 24) if s_code is not None else None
            points.append(point)
            prev_point = point
        for index in range(1, len(points)):
            earlier, current = points[index - 1], points[index]
            if cls._is_inferred_heating(
                earlier["sCode"],
                earlier["flowTemp"],
                earlier["pump"],
                current["sCode"],
                current["flowTemp"],
                current["pump"],
            ):
                earlier["chBurning"] = True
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
        sample_count = len(points)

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
            "sampleCount": sample_count,
            "truncated": sample_count > max_points,
        }

    def summary(self) -> dict[str, Any]:
        now = time.time()
        local = datetime.now()
        today_start = local.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        elapsed = min(max(now - today_start, 0.0), 86400)
        yesterday_start = today_start - 86400
        week_start = now - 7 * 86400
        try:
            last_year_local = local.replace(year=local.year - 1)
        except ValueError:
            last_year_local = local.replace(year=local.year - 1, day=28)
        last_year_start = last_year_local.replace(
            hour=0, minute=0, second=0, microsecond=0
        ).timestamp()

        with self.connect() as conn:
            open_row = conn.execute(
                "SELECT * FROM events WHERE end_ts IS NULL ORDER BY start_ts DESC LIMIT 1"
            ).fetchone()
            last_sample = conn.execute("SELECT * FROM samples ORDER BY id DESC LIMIT 1").fetchone()
            sample_rows = conn.execute(
                "SELECT ts, raw_json FROM samples ORDER BY id DESC LIMIT 300"
            ).fetchall()

            def window_stats(start: float, end: float) -> dict[str, Any]:
                event_rows = conn.execute(
                    """
                    SELECT * FROM events
                    WHERE start_ts <= ? AND (end_ts IS NULL OR end_ts >= ?)
                    ORDER BY start_ts ASC
                    """,
                    (end, start),
                ).fetchall()
                sample_window = conn.execute(
                    """
                    SELECT ts, s_code, flow_temperature, return_temperature, tank_temperature,
                           dhw_inlet_flow, pump_status, fan_status, triple_valve_status,
                           dhw_switch, dhw_temperature, raw_json
                    FROM samples WHERE ts >= ? AND ts <= ?
                    ORDER BY ts ASC
                    """,
                    (start, end),
                ).fetchall()
                events = [self._row_event(row, end) for row in event_rows]
                bucket: dict[str, Any] = {
                    category: {"count": 0, "totalMin": 0.0, "closedCount": 0}
                    for category in CATEGORY_LABELS
                }
                for event in events:
                    item = bucket.get(event["category"])
                    if item is None:
                        continue
                    item["count"] += 1
                    item["totalMin"] += event["durationMin"]
                    if not event["open"]:
                        item["closedCount"] += 1
                for item in bucket.values():
                    item["totalMin"] = round(item["totalMin"], 1)
                points = self._build_points(sample_window)
                bucket["range"] = self._range_stats(points, events, start, end)
                return bucket

        stats: dict[str, dict[str, dict[str, float]]] = {}
        stats["today"] = window_stats(today_start, now)
        stats["yesterday"] = window_stats(yesterday_start, yesterday_start + elapsed)
        stats["lastYear"] = window_stats(last_year_start, last_year_start + elapsed)
        stats["week"] = window_stats(week_start, now)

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


def render_utility_placeholders(text: str, cfg: dict[str, Any]) -> str:
    today = datetime.now()
    mapping = {
        "account": str(cfg.get("account") or ""),
        "mdmCode": str(cfg.get("mdmCode") or ""),
        "badge": str(cfg.get("badge") or ""),
        "cid": str(cfg.get("cid") or ""),
        "token": str(cfg.get("token") or ""),
        "today": today.strftime("%Y-%m-%d"),
        "beginDate": (today - timedelta(days=30)).strftime("%Y-%m-%d"),
        "endDate": today.strftime("%Y-%m-%d"),
    }
    result = str(text or "")
    for key, value in mapping.items():
        result = result.replace("{" + key + "}", value)
    return result


def _fetch_utility_http(cfg: dict[str, Any]) -> Any:
    url = render_utility_placeholders(str(cfg.get("url") or "").strip(), cfg)
    if not url:
        raise ValueError("未配置接口地址")
    method = str(cfg.get("method") or "GET").upper()
    try:
        headers = json.loads(render_utility_placeholders(str(cfg.get("headers") or "{}"), cfg))
        if not isinstance(headers, dict):
            raise ValueError("请求头必须是 JSON 对象")
    except json.JSONDecodeError as error:
        raise ValueError("请求头 JSON 格式错误：" + str(error)) from error
    body_text = str(cfg.get("body") or "")
    body = (
        render_utility_placeholders(body_text, cfg).encode("utf-8")
        if method in ("POST", "PUT", "PATCH")
        else None
    )
    if body is not None and "Content-Type" not in headers:
        headers["Content-Type"] = "application/json; charset=utf-8"
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    with urllib.request.urlopen(request, timeout=int(cfg.get("timeout") or 10)) as response:
        payload = response.read().decode("utf-8", errors="replace")
    try:
        return json.loads(payload)
    except json.JSONDecodeError as error:
        raise ValueError("接口返回的不是合法 JSON：" + str(error)) from error


def fetch_utility(
    cfg: dict[str, Any],
    store: Store | None = None,
    key: str | None = None,
    full: bool = False,
    tracker: UtilityFetchTracker | None = None,
) -> dict[str, Any]:
    account = str(cfg.get("account") or "").strip()
    if str(cfg.get("preset") or "") == "kunlun_volume":
        existing: list[dict[str, Any]] = []
        if store is not None and key:
            existing = store.utility_records(key, days=3660, limit=1000, account=account)
        # 库内历史未成形（<100 条）或显式 full 时做全量回填，避免增量早停漏掉更早历史
        known_dates = None if full or len(existing) < 100 else {str(row["date"]) for row in existing}
        data = kunlun_volume_days(cfg, known_dates=known_dates)
        if not data and existing:
            latest = existing[0]
            return {
                "date": str(latest["date"]),
                "usage": float(latest["usage"] or 0),
                "cost": latest["cost"],
                "raw": {"_batchCount": 0, "upToDate": True},
                "account": account,
            }
    elif str(cfg.get("preset") or "") == "kunlun_official":
        h5_token = str(cfg.get("h5Token") or "").strip()
        if h5_token:
            rows, _ = kunlun_h5_days(cfg, h5_token, store=None, days=31)
            data = rows
        else:
            token = str(cfg.get("token") or "")
            if not token:
                raise ValueError("官网认证令牌为空，请先完成绑定")
            body_text = render_utility_placeholders(str(cfg.get("body") or ""), cfg)
            body_obj = json.loads(body_text) if body_text else {}
            result = kunlun_api_post(
                "close/recharge/getMonthlyTotalGasVolume",
                body_obj,
                token=token,
                timeout=int(cfg.get("timeout") or 15),
            )
            kunlun_api_ok(result, "官网用气明细查询失败")
            data = kunlun_normalize_rows(kunlun_extract_rows(result))
    else:
        data = _fetch_utility_http(cfg)
    if bool(cfg.get("batch")) and isinstance(data, list):
        if store is None or not key:
            raise ValueError("批量回填模式需要本地数据库")
        rows: list[tuple[str, float, float | None, dict[str, Any]]] = []
        for item in data:
            if not isinstance(item, dict):
                continue
            item_usage = lookup_path(item, str(cfg.get("usagePath") or ""))
            if item_usage is None:
                continue
            try:
                item_usage_value = float(item_usage)
            except (TypeError, ValueError):
                continue
            item_cost = (
                lookup_path(item, str(cfg.get("costPath") or ""))
                if cfg.get("costPath")
                else None
            )
            try:
                item_cost_value = float(item_cost) if item_cost is not None else None
            except (TypeError, ValueError):
                item_cost_value = None
            item_date = lookup_path(item, str(cfg.get("datePath") or "")) if cfg.get("datePath") else None
            rows.append(
                (
                    normalize_utility_date(item_date),
                    item_usage_value,
                    item_cost_value,
                    item,
                )
            )
        if not rows:
            raise ValueError("接口返回列表为空或未匹配到用量字段")
        rows.sort(key=lambda row: row[0])
        upsert = tracker.upsert if tracker is not None else store.upsert_utility
        for row_date, row_usage, row_cost, row_raw in rows:
            upsert(
                key, row_date, row_usage, row_cost, "", "", "http", row_raw, account=account
            )
        latest = rows[-1]
        return {
            "date": latest[0],
            "usage": latest[1],
            "cost": latest[2],
            "raw": {"_batchCount": len(rows), "latest": latest[3]},
            "account": account,
        }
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
    raw = data if isinstance(data, dict) else {"value": data}
    if str(cfg.get("valueKind") or "usage") == "cumulative":
        if store is None or not key:
            raise ValueError("累计读数模式需要历史基线")
        prev_reading = None
        for row in store.utility_records(key, days=366, limit=1000, account=account):
            try:
                raw_json = json.loads(row["raw"] or "{}")
            except json.JSONDecodeError:
                continue
            if isinstance(raw_json, dict) and raw_json.get("_meterReading") is not None:
                prev_reading = float(raw_json["_meterReading"])
                break
        if prev_reading is None:
            # 首次采集自动建立表读数基线，下一次采集按差分计算日用量
            raw["_meterReading"] = usage
            return {
                "date": normalize_utility_date(date_value),
                "usage": 0.0,
                "cost": None,
                "raw": raw,
                "account": account,
            }
        delta = usage_value - prev_reading
        if delta < 0 or delta > 1000:
            raise ValueError(
                f"表读数异常（基线 {prev_reading} → 当前 {usage_value}），已忽略，请核对户号或换表"
            )
        usage_value = round(delta, 2)
        raw["_meterReading"] = usage
        raw["_prevReading"] = prev_reading
    return {
        "date": normalize_utility_date(date_value),
        "usage": usage_value,
        "cost": cost_value,
        "raw": raw,
        "account": account,
    }


def is_sgcc_preset(key: str, item: dict[str, Any]) -> bool:
    return key == "electricity" and str(item.get("preset") or "") == "sgcc_app"


def is_cdgas_preset(key: str, item: dict[str, Any]) -> bool:
    return key == "gas" and str(item.get("preset") or "") == "cdgas_iot"


def _cdgas_estimate_cost(delta: float, steps: list[dict[str, Any]]) -> float | None:
    """按微网厅返回的阶梯余量与单价估算一次差分用量的气费。"""
    levels = {"一阶梯": 1, "二阶梯": 2, "三阶梯": 3}
    tiers: list[tuple[int, float, float | None]] = []
    try:
        for step in steps or []:
            level = levels.get(str(step.get("stepNum") or ""))
            price = float(step.get("stepPrice") or 0)
            if not level or price <= 0:
                continue
            remain = step.get("stepLevRemain")
            remain_value = None if remain in (None, "") else max(0.0, float(remain))
            tiers.append((level, price, remain_value))
        if not tiers:
            return None
        tiers.sort()
        left = delta
        cost = 0.0
        for _, price, remain in tiers:
            if left <= 0:
                break
            take = left if remain is None else min(left, remain)
            cost += take * price
            left -= take
        if left > 0:
            cost += left * tiers[-1][1]
        return round(cost, 2)
    except (TypeError, ValueError):
        return None


def cdgas_fetch_records(
    cfg: dict[str, Any],
    store: "Store",
    logger: CollectorLogger,
    account: str = "",
    full: bool = False,
    tracker: UtilityFetchTracker | None = None,
) -> dict[str, Any]:
    """成都燃气远传表：回填月度账单，按累计读数差分生成每日用量。"""
    upsert = tracker.upsert if tracker is not None else store.upsert_utility
    client = CdgasClient(
        DATA_DIR,
        str(cfg.get("cdgasUser") or ""),
        str(cfg.get("cdgasPassword") or ""),
        account,
    )

    def on_log(level: str, message: str) -> None:
        logger.log(level, "cdgas_iot", message, source="utility")

    snapshot = client.snapshot()
    if snapshot["steps"]:
        client.save_steps(snapshot["steps"])
    card = str(snapshot["card"] or account)
    target = account or card
    months = 0
    for row in snapshot["bills"]:
        ym = str(row.get("ym") or "")
        if len(ym) != 6 or not ym.isdigit():
            continue
        if row.get("gasAmount") in (None, ""):
            continue
        try:
            usage = float(row["gasAmount"])
        except (TypeError, ValueError):
            continue
        try:
            cost = float(row["payableGasFee"]) if row.get("payableGasFee") not in (None, "") else None
        except (TypeError, ValueError):
            cost = None
        month = f"{ym[:4]}-{ym[4:]}"
        raw = {
            "meter": card, "source": "cdgas_iot_month", "granularity": "month",
            "billMonth": month, "arrears": row.get("arreasAll"), "settleFlag": row.get("settleFlag"),
        }
        upsert(
            "gas", f"{month}-01", usage, cost, "m³", "月度账单", "cdgas_iot_month",
            raw, account=target,
        )
        months += 1

    reading = snapshot["meter"]
    if not reading:
        raise CdgasError("该户号未返回远传表读数（非物联网/远传表或无权限）", "no_meter")
    volume = float(reading["volume"])
    read_at = str(reading.get("readAt") or "")
    read_date = read_at[:10] if len(read_at) >= 10 else time.strftime("%Y-%m-%d")
    prev, _, _ = client.get_baseline()
    days = 0
    if prev is None:
        client.set_baseline(volume, read_date, read_at)
        on_log("INFO", f"成都燃气户号 {card} 建立远传表读数基线 {volume} m³（{read_at}），下次读数变化后生成日用量")
    elif volume < prev or volume - prev > 1000:
        raise CdgasError(
            f"远传表读数异常（{prev} → {volume} m³），已忽略，请核对户号或换表", "bad_reading"
        )
    else:
        delta = round(volume - prev, 2)
        if delta > 0:
            try:
                usage_date = (
                    datetime.strptime(read_date, "%Y-%m-%d") - timedelta(days=1)
                ).strftime("%Y-%m-%d")
            except ValueError:
                usage_date = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
            cost = _cdgas_estimate_cost(delta, snapshot["steps"])
            raw = {
                "meter": card, "source": "cdgas_iot", "_meterReading": volume,
                "_prevReading": prev, "readAt": read_at, "card": card,
            }
            upsert(
                "gas", usage_date, delta, cost, "m³", "成都燃气远传表差分",
                "cdgas_iot", raw, account=target,
            )
            client.set_baseline(volume, read_date, read_at)
            days = 1
    return {
        "days": days, "months": months, "reading": volume,
        "readAt": read_at, "card": card,
    }


def discover_cdgas_accounts(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """登录成都燃气微网厅，读取名下燃气卡与远传表可用性。"""
    client = CdgasClient(
        DATA_DIR,
        str(cfg.get("cdgasUser") or ""),
        str(cfg.get("cdgasPassword") or ""),
    )
    return client.discover_accounts()


def sgcc_fetch_records(
    cfg: dict[str, Any],
    store: "Store",
    logger: CollectorLogger,
    account: str = "",
    full: bool = False,
    tracker: UtilityFetchTracker | None = None,
) -> dict[str, Any]:
    def on_log(level: str, message: str) -> None:
        logger.log(level, "sgcc_app", message, source="utility")

    return sgcc_collect(
        cfg,
        tracker.upsert if tracker is not None else store.upsert_utility,
        data_dir=str(DATA_DIR),
        account=account,
        full=full,
        on_log=on_log,
    )


def read_cdgas_tiers() -> list[dict[str, Any]] | None:
    """把微网厅返回的阶梯单价转换成首页卡片可用的阶梯规则。"""
    cfg = read_utility_config()["gas"]
    if str(cfg.get("preset") or "") != "cdgas_iot":
        return None
    client = CdgasClient(
        DATA_DIR,
        str(cfg.get("cdgasUser") or ""),
        str(cfg.get("cdgasPassword") or ""),
        str(cfg.get("account") or ""),
    )
    names = {"一阶梯": "第一档", "二阶梯": "第二档", "三阶梯": "第三档"}
    tiers: list[dict[str, Any]] = []
    for step in client.get_steps():
        if not isinstance(step, dict):
            continue
        name = names.get(str(step.get("stepNum") or ""))
        try:
            price = float(step.get("stepPrice"))
        except (TypeError, ValueError):
            continue
        if not name or price <= 0:
            continue
        cap = step.get("stepLev")
        try:
            up_to = float(cap) if cap not in (None, "") else None
        except (TypeError, ValueError):
            up_to = None
        tiers.append({"name": name, "upTo": up_to, "price": price})
    return tiers or None


class UtilityFetchTracker:
    """记录单次能源数据拉取的开始/结束、写入统计与结果，写入专用拉取日志表。"""

    def __init__(
        self,
        store: "Store",
        logger: "CollectorLogger",
        key: str,
        account: str = "",
        channel: str = "",
        trigger: str = "auto",
    ) -> None:
        self.store = store
        self.logger = logger
        self.key = str(key)
        self.account = str(account or "").strip()
        self.channel = str(channel or "")
        self.trigger = str(trigger or "auto")
        self.started = time.time()
        self.stats: dict[str, Any] = {"added": 0, "updated": 0, "dates": []}
        self.message = ""

    def upsert(self, *args: Any, **kwargs: Any) -> None:
        kwargs["_stats"] = self.stats
        self.store.upsert_utility(*args, **kwargs)

    def finish(self, error: Any = None) -> dict[str, Any]:
        duration_ms = int((time.time() - self.started) * 1000)
        dates = sorted({str(d) for d in self.stats.get("dates", []) if d})
        added = int(self.stats.get("added", 0))
        updated = int(self.stats.get("updated", 0))
        status = "failed" if error is not None else ("empty" if not dates else "ok")
        message = str(error) if error is not None else self.message
        self.store.add_utility_fetch_log(
            key=self.key,
            account=self.account,
            channel=self.channel,
            trigger=self.trigger,
            status=status,
            duration_ms=duration_ms,
            added=added,
            updated=updated,
            first_date=dates[0] if dates else "",
            last_date=dates[-1] if dates else "",
            message=message,
        )
        label = f"{self.key}" + (f"（{self.account}）" if self.account else "")
        summary = f"{label} {self.trigger} 拉取" + (
            "失败：" + message if error is not None
            else f"完成：新增 {added} 条、更新 {updated} 条，耗时 {duration_ms} ms"
        )
        self.logger.log(
            "WARN" if error is not None else "INFO",
            "utility_fetch",
            summary,
            {
                "key": self.key, "account": self.account, "channel": self.channel,
                "trigger": self.trigger, "status": status, "durationMs": duration_ms,
                "added": added, "updated": updated,
                "firstDate": dates[0] if dates else "", "lastDate": dates[-1] if dates else "",
            },
            quiet=True,
            source="utility",
        )
        return {
            "status": status, "added": added, "updated": updated,
            "durationMs": duration_ms, "firstDate": dates[0] if dates else "",
            "lastDate": dates[-1] if dates else "", "message": message,
        }

    def __enter__(self) -> "UtilityFetchTracker":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.finish(exc)


class UtilityPoller(threading.Thread):
    """按页面配置定时拉取电力/燃气用量；配置修改后下一轮自动生效。"""

    def __init__(self, store: Store, logger: CollectorLogger) -> None:
        super().__init__(daemon=True, name="utility-poller")
        self.store = store
        self.logger = logger
        self.stop_event = threading.Event()
        self.last_run: dict[tuple[str, str], float] = {}
        self.last_error: dict[tuple[str, str], str] = {}
        self.retry_at: dict[tuple[str, str], float] = {}

    def run(self) -> None:
        while not self.stop_event.wait(30):
            config = read_config_file()
            now = time.time()
            pull_times = utility_pull_times(config)
            slot = latest_pull_slot(pull_times, now)
            active: set[tuple[str, str]] = set()
            for key, item, account in utility_targets(config):
                tag = (key, account)
                active.add(tag)
                sgcc = is_sgcc_preset(key, item)
                cdgas = is_cdgas_preset(key, item)
                if not item["enabled"] or item["mode"] != "http" or (not item["url"] and not sgcc and not cdgas):
                    self.last_error.pop(tag, None)
                    self.retry_at.pop(tag, None)
                    continue
                if self.retry_at.get(tag, 0) > now:
                    continue
                if slot is not None:
                    if slot <= self.last_run.get(tag, 0):
                        continue
                    self.last_run[tag] = slot
                else:
                    interval = int(item["intervalMin"]) * 60
                    if now - self.last_run.get(tag, 0) < interval:
                        continue
                    self.last_run[tag] = now
                self.retry_at.pop(tag, None)
                label = f"{item['name']}（{account}）" if account else item["name"]
                channel = "sgcc_web" if sgcc else str(item.get("preset") or "http")
                with UtilityFetchTracker(
                    self.store, self.logger, key, account=account,
                    channel=channel, trigger="auto",
                ) as tracker:
                    try:
                        if sgcc:
                            result = sgcc_fetch_records(
                                item, self.store, self.logger, account=account, tracker=tracker
                            )
                            recovered_text = (
                                f"{label} 恢复采集：{result['days']} 天，户号 {result['meter']}"
                            )
                        elif cdgas:
                            result = cdgas_fetch_records(
                                item, self.store, self.logger, account=account, tracker=tracker
                            )
                            recovered_text = (
                                f"{label} 恢复采集：日用量 {result['days']} 天，户号 {result['card']}"
                            )
                        else:
                            record = fetch_utility(item, self.store, key, tracker=tracker)
                            tracker.upsert(
                                key,
                                record["date"],
                                record["usage"],
                                record["cost"],
                                str(item["unit"]),
                                "自动采集",
                                "http",
                                record["raw"],
                                account=account,
                            )
                            recovered_text = f"{label} 恢复采集"
                        if sgcc:
                            tracker.message = f"日明细 {result.get('days', 0)} 天，月账单 {result.get('monthly', 0)} 条"
                        elif cdgas:
                            tracker.message = (
                                f"远传表 {result.get('reading', 0)} m³（{result.get('readAt', '')}），"
                                f"日用量 {result.get('days', 0)} 天，月账单 {result.get('months', 0)} 条"
                            )
                        if self.last_error.pop(tag, None):
                            self.logger.log(
                                "INFO",
                                "utility_recovered",
                                recovered_text,
                                source="utility",
                            )
                    except Exception as error:
                        delay = (
                            UTILITY_RETRY_DELAY
                            if getattr(error, "status", "") in ("rate_limited", "captcha_required")
                            else UTILITY_ERROR_RETRY_DELAY
                        )
                        # 登录额度/安全验证或瞬时失败按退避时间重试，不必等下一次定时任务
                        self.retry_at[tag] = now + delay
                        message = str(error)
                        if self.last_error.get(tag) != message:
                            self.logger.log(
                                "WARN",
                                "utility_fetch_failed",
                                f"{label} 拉取失败: {message}",
                                source="utility",
                            )
                            self.last_error[tag] = message
            for tag in list(self.last_error):
                if tag not in active:
                    self.last_error.pop(tag, None)
                    self.retry_at.pop(tag, None)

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
    if result.get("inferred") and logger is not None:
        code = result["s_code"]
        logger.log(
            "INFO",
            "burner_event_inferred",
            f"补判地暖点火 S.{code} {CODE_LABELS.get(code, '')}",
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

    def _utility_fetch_log_filters(self) -> dict[str, Any]:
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
                hours = int(query.get("hours", ["168"])[0])
                hours = max(1, min(hours, 8760))
                end = now
                start = end - hours * 3600
            limit = int(query.get("limit", ["300"])[0])
        except ValueError as error:
            raise ValueError("能源拉取日志查询参数无效：" + str(error)) from error
        clean = lambda name: (query.get(name, [""])[0] or "").strip() or None
        return {
            "start": start,
            "end": end,
            "limit": max(1, min(limit, 5000)),
            "key": clean("key"),
            "account": clean("account"),
            "status": clean("status"),
            "trigger": clean("trigger"),
            "keyword": clean("keyword"),
        }

    def _utility_history_filters(self) -> dict[str, Any]:
        query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        clean = lambda name: (query.get(name, [""])[0] or "").strip() or None
        try:
            limit = int(query.get("limit", ["50"])[0])
            offset = int(query.get("offset", ["0"])[0])
        except ValueError as error:
            raise ValueError("历史数据查询参数无效：" + str(error)) from error
        return {
            "key": clean("key"),
            "account": clean("account"),
            "date_from": clean("from"),
            "date_to": clean("to"),
            "source": clean("source"),
            "keyword": clean("keyword"),
            "limit": max(1, min(limit, 5000)),
            "offset": max(0, offset),
        }

    def do_GET(self) -> None:  # noqa: N802
        path = urllib.parse.urlparse(self.path).path
        try:
            if path in ("/", "/index.html"):
                body = (STATIC / "index.html").read_bytes()
                self._send(200, body, "text/html; charset=utf-8")
                return
            if path in ("/utility", "/utility.html"):
                body = (STATIC / "utility.html").read_bytes()
                self._send(200, body, "text/html; charset=utf-8")
                return
            if path.startswith("/static/"):
                relative = path[len("/static/") :]
                allowed = ("index.html", "utility.html", "app.js", "styles.css", "wechat-mp-qrcode.png")
                if relative not in allowed:
                    self._send(404, b"not found", "text/plain; charset=utf-8")
                    return
                target = STATIC / relative
                if not target.exists():
                    self._send(404, b"not found", "text/plain; charset=utf-8")
                    return
                content_type = "image/png" if relative.endswith(".png") else "text/plain; charset=utf-8"
                self._send(200, target.read_bytes(), content_type)
                return
            if path == "/api/config":
                self._json(config_view())
                return
            if path == "/api/app/info":
                query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                refresh = str((query.get("refresh") or [""])[0]).lower() in ("1", "true", "yes")
                self._json(app_release_info(refresh=refresh))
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
            if path == "/api/utility/gas/captcha":
                query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                mobile = (query.get("mobile", [""])[0] or "").strip()
                need_captcha = True
                if mobile:
                    try:
                        shown = kunlun_api_ok(
                            kunlun_api_post("open/user/showCaptcha", {"mobile": mobile}),
                            "验证码状态查询失败",
                        )
                        need_captcha = bool(shown.get("data"))
                    except Exception:
                        pass
                image = ""
                captcha_id = ""
                try:
                    result = kunlun_api_ok(
                        kunlun_api_post("open/kaptcha/getCode", {}), "图形验证码获取失败"
                    )
                    data = result.get("data") or {}
                    captcha_id = str(data.get("captchaId") or "")
                    if data.get("captcha"):
                        image = "data:image/jpeg;base64," + str(data["captcha"])
                except Exception as error:
                    self._json({"error": str(error)}, 400)
                    return
                self._json({"ok": True, "needCaptcha": need_captcha, "captchaId": captcha_id, "image": image})
                return
            if path == "/api/utility/config":
                self._json(
                    {
                        "utility": public_utility_config(),
                        "accounts": read_utility_accounts(),
                        "dataAccounts": self.store.utility_accounts(),
                        "sgccMeters": read_sgcc_meters(str(DATA_DIR)),
                        "ui": read_ui_config(),
                        "presets": UTILITY_PRESETS,
                        "kunlunRegions": [
                            KUNLUN_REGION_BY_CODE[code] for code, _, _, _ in KUNLUN_REGIONS
                        ],
                        "kunlunProvinces": KUNLUN_PROVINCES,
                        "tiers": UTILITY_TIERS,
                        "cdgasTiers": read_cdgas_tiers(),
                        "channelLabels": UTILITY_CHANNEL_LABELS,
                        "pullTimes": utility_pull_times(read_config_file()),
                    }
                )
                return
            if path == "/api/utility/accounts":
                self._json(
                    {
                        "accounts": read_utility_accounts(),
                        "dataAccounts": self.store.utility_accounts(),
                    }
                )
                return
            if path in ("/api/utility/fetch-logs", "/api/utility/fetch-logs/export"):
                try:
                    filters = self._utility_fetch_log_filters()
                except ValueError as error:
                    self._json({"error": str(error)}, 400)
                    return
                result = self.store.query_utility_fetch_logs(
                    **{k: v for k, v in filters.items()
                       if k in ("start", "end", "key", "account", "status", "trigger", "keyword", "limit")}
                )
                if path.endswith("/export"):
                    buffer = io.StringIO()
                    writer = csv.writer(buffer)
                    writer.writerow(["时间", "能源", "户号", "通道", "方式", "状态",
                                     "新增", "更新", "起始日期", "结束日期", "耗时(ms)", "说明"])
                    for row in result["logs"]:
                        writer.writerow([
                            datetime.fromtimestamp(row["ts"]).strftime("%Y-%m-%d %H:%M:%S"),
                            "用电" if row["key"] == "electricity" else "用气",
                            row["account"], row["channel"], row["trigger"], row["status"],
                            row["added"], row["updated"], row["first_date"], row["last_date"],
                            row["duration_ms"], row["message"],
                        ])
                    body = ("\ufeff" + buffer.getvalue()).encode("utf-8")
                    self._send(200, body, "text/csv; charset=utf-8")
                    return
                result["start"] = filters["start"]
                result["end"] = filters["end"]
                self._json(result)
                return
            if path in ("/api/utility/history", "/api/utility/history/export"):
                try:
                    filters = self._utility_history_filters()
                except ValueError as error:
                    self._json({"error": str(error)}, 400)
                    return
                if path.endswith("/export"):
                    filters["limit"] = 5000
                    filters["offset"] = 0
                result = self.store.query_utility_history(**filters)
                result["accounts"] = self.store.utility_accounts()
                if path.endswith("/export"):
                    buffer = io.StringIO()
                    writer = csv.writer(buffer)
                    writer.writerow(["日期", "能源", "户号", "用量", "费用", "单位", "来源", "备注", "入库时间"])
                    for row in result["records"]:
                        writer.writerow([
                            row["date"], row["key"], row["account"], row["usage"],
                            "" if row["cost"] is None else row["cost"], row["unit"],
                            row["source"], row["note"],
                            datetime.fromtimestamp(row["created_at"]).strftime("%Y-%m-%d %H:%M:%S"),
                        ])
                    body = ("\ufeff" + buffer.getvalue()).encode("utf-8")
                    self._send(200, body, "text/csv; charset=utf-8")
                    return
                self._json(result)
                return
            if path == "/api/utility/records":
                query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                try:
                    key = (query.get("key", [""])[0] or "").strip() or None
                    days = int(query.get("days", ["30"])[0])
                    days = max(1, min(days, 3660))
                    limit = int(query.get("limit", ["400"])[0])
                    limit = max(1, min(limit, 1000))
                except ValueError:
                    self._json({"error": "invalid query"}, 400)
                    return
                account = query.get("account", [None])[0]
                account = None if account is None else account.strip()
                if key and key not in UTILITY_KEYS:
                    self._json({"error": "unknown utility key"}, 400)
                    return
                result: dict[str, Any] = {
                    "records": self.store.utility_records(key, days, limit, account=account),
                    "accounts": self.store.utility_accounts(),
                }
                if key:
                    result["summary"] = self.store.utility_summary(key, 366, account=account)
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
            if path == "/api/utility/accounts":
                self._check_local_json()
                payload = self._read_json()
                accounts = payload.get("accounts") if isinstance(payload, dict) else payload
                if not isinstance(accounts, list):
                    raise ValueError("户号列表格式错误")
                normalized = write_utility_accounts(accounts)
                self.logger.log(
                    "INFO", "utility_accounts_saved", "多户号档案已保存", source="utility"
                )
                self._json(
                    {
                        "ok": True,
                        "accounts": normalized,
                        "dataAccounts": self.store.utility_accounts(),
                    }
                )
                return
            if path == "/api/utility/test":
                self._check_local_json()
                payload = self._read_json()
                cfg = normalize_utility({payload.get("key", "electricity"): payload.get("config", payload)})
                key = str(payload.get("key") or "electricity")
                if key not in UTILITY_KEYS:
                    raise ValueError("未知能耗数据源")
                account = str(payload.get("account") or "").strip()
                channel = "sgcc_web" if is_sgcc_preset(key, cfg[key]) else str(cfg[key].get("preset") or "http")
                with UtilityFetchTracker(
                    self.store, self.logger, key, account=account,
                    channel=channel, trigger="test",
                ) as tracker:
                    if is_cdgas_preset(key, cfg[key]) and not cfg[key].get("cdgasPassword"):
                        cfg[key]["cdgasPassword"] = read_utility_config()[key].get("cdgasPassword", "")
                    if is_cdgas_preset(key, cfg[key]):
                        result = cdgas_fetch_records(
                            cfg[key], self.store, self.logger, account=account, tracker=tracker
                        )
                        tracker.message = (
                            f"远传表 {result.get('reading', 0)} m³，日用量 {result.get('days', 0)} 天，"
                            f"月账单 {result.get('months', 0)} 条"
                        )
                        self._json({"ok": True, "result": result})
                        return
                    if is_sgcc_preset(key, cfg[key]):
                        if not cfg[key].get("sgccPasswordMd5"):
                            cfg[key]["sgccPasswordMd5"] = read_utility_config()[key].get(
                                "sgccPasswordMd5", ""
                            )
                        result = sgcc_fetch_records(
                            cfg[key], self.store, self.logger,
                            account=account, tracker=tracker,
                        )
                        tracker.message = f"日明细 {result.get('days', 0)} 天，月账单 {result.get('monthly', 0)} 条"
                        self._json({"ok": True, "result": result})
                        return
                    record = fetch_utility(cfg[key], self.store, key, tracker=tracker)
                    self._json({"ok": True, "record": record})
                    return
            if path == "/api/utility/meters":
                """统一登录读取户号：电力走网上国网，燃气走成都燃气微网厅。"""
                self._check_local_json()
                payload = self._read_json() or {}
                key = str(payload.get("key") or "").strip()
                if key not in UTILITY_KEYS:
                    raise ValueError("未知能源类型")
                incoming: dict[str, Any] = {}
                if key == "electricity":
                    for field in ("sgccUser", "sgccPassword", "enabled", "historyDays"):
                        if field in payload:
                            incoming[field] = payload[field]
                else:
                    for field in ("cdgasUser", "cdgasPassword", "enabled"):
                        if field in payload:
                            incoming[field] = payload[field]
                if incoming:
                    write_utility_config({key: incoming})
                cfg = read_utility_config()[key]
                force = bool(payload.get("force"))
                if key == "electricity":
                    user = str(payload.get("sgccUser") or cfg.get("sgccUser") or "").strip()
                    digest = str(cfg.get("sgccPasswordMd5") or "").strip().lower()
                    if not user or len(digest) != 32:
                        raise ValueError("请先填写网上国网手机号与密码")
                    cached = read_sgcc_meters(str(DATA_DIR))
                    if not force and cached:
                        self._json({
                            "ok": True, "key": key, "meters": cached, "cached": True,
                            "accounts": read_utility_accounts(),
                        })
                        return
                    try:
                        result = sgcc_discover_meters(
                            user, digest, str(DATA_DIR),
                            on_log=lambda level, msg: self.logger.log(
                                level, "sgcc_meters", msg, source="utility"),
                        )
                    except SgccError as error:
                        self._json({"ok": False, "error": str(error),
                                    "status": error.status}, 400)
                        return
                    self.logger.log(
                        "INFO", "sgcc_meters_loaded",
                        f"读取国网绑定户号 {len(result['meters'])} 个（待选择接入）", source="utility",
                    )
                    self._json({
                        "ok": True, "key": key, "meters": result["meters"], "cached": False,
                        "accounts": read_utility_accounts(),
                        "channel": result["channel"], "sessionDays": result["sessionDays"],
                    })
                    return
                if str(cfg.get("preset") or "") != "cdgas_iot":
                    raise ValueError("当前燃气模板无需登录，请切换到「成都燃气 · 物联网表」或直接在户号管理填写燃气户号")
                try:
                    meters = discover_cdgas_accounts(cfg)
                except CdgasError as error:
                    self._json({"ok": False, "error": str(error), "status": error.status}, 400)
                    return
                self.logger.log(
                    "INFO", "cdgas_meters_loaded",
                    f"读取成都燃气微网厅燃气卡 {len(meters)} 个（待选择接入）", source="utility",
                )
                self._json({
                    "ok": True, "key": key, "meters": meters, "cached": False,
                    "accounts": read_utility_accounts(),
                })
                return
            if path == "/api/utility/select":
                """统一确认接入：把弹框勾选的户号写入户号管理。"""
                self._check_local_json()
                payload = self._read_json() or {}
                key = str(payload.get("key") or "").strip()
                if key not in UTILITY_KEYS:
                    raise ValueError("未知能源类型")
                accounts = payload.get("accounts")
                if not isinstance(accounts, list):
                    raise ValueError("请选择要接入的户号")
                chosen = [str(a).strip() for a in accounts if str(a).strip()]
                if key == "electricity":
                    meters = read_sgcc_meters(str(DATA_DIR))
                    if not meters:
                        raise ValueError("请先登录网上国网读取绑定户号")
                    raw_tou = payload.get("tou")
                    tou_flags = (
                        {str(k).strip(): bool(v) for k, v in raw_tou.items()}
                        if isinstance(raw_tou, dict) else None
                    )
                    normalized = sync_sgcc_meter_accounts(meters, chosen, tou_flags)
                else:
                    meters = payload.get("meters")
                    if not isinstance(meters, list) or not meters:
                        meters = [{"account": a} for a in chosen]
                    normalized = sync_cdgas_accounts(meters, chosen)
                self.logger.log(
                    "INFO", "utility_meters_selected",
                    f"确认接入{key == 'electricity' and '电力' or '燃气'}户号 {chosen}",
                    source="utility",
                )
                self._json({
                    "ok": True, "key": key, "accounts": normalized, "selected": chosen,
                    "utility": public_utility_config(), "ui": read_ui_config(),
                })
                return
            if path == "/api/utility/sgcc/meters":
                self._check_local_json()
                payload = self._read_json() or {}
                force = bool(payload.get("refresh"))
                cfg = read_utility_config()["electricity"]
                user = str(payload.get("sgccUser") or cfg.get("sgccUser") or "").strip()
                digest = str(cfg.get("sgccPasswordMd5") or "").strip().lower()
                if not user or len(digest) != 32:
                    raise ValueError("请先保存网上国网手机号与密码")
                cached = read_sgcc_meters(str(DATA_DIR))
                if not force and cached:
                    self._json({"ok": True, "meters": cached, "cached": True})
                    return
                try:
                    result = sgcc_discover_meters(
                        user, digest, str(DATA_DIR),
                        on_log=lambda level, msg: self.logger.log(
                            level, "sgcc_meters", msg, source="utility"),
                    )
                except SgccError as error:
                    self._json({"ok": False, "error": str(error),
                                "status": error.status}, 400)
                    return
                accounts = read_utility_accounts()
                self.logger.log(
                    "INFO", "sgcc_meters_loaded",
                    f"读取国网绑定户号 {len(result['meters'])} 个（待选择接入）", source="utility",
                )
                self._json({
                    "ok": True, "meters": result["meters"], "accounts": accounts,
                    "channel": result["channel"], "sessionDays": result["sessionDays"],
                    "cached": False,
                })
                return
            if path == "/api/utility/sgcc/select":
                self._check_local_json()
                payload = self._read_json() or {}
                meters = read_sgcc_meters(str(DATA_DIR))
                if not meters:
                    raise ValueError("请先验证国网账号并读取绑定户号")
                selected = payload.get("accounts")
                if not isinstance(selected, list):
                    raise ValueError("请选择要接入的户号")
                chosen = [str(a).strip() for a in selected if str(a).strip()]
                raw_tou = payload.get("tou")
                tou_flags = (
                    {str(k).strip(): bool(v) for k, v in raw_tou.items()}
                    if isinstance(raw_tou, dict) else None
                )
                accounts = sync_sgcc_meter_accounts(meters, chosen, tou_flags)
                self.logger.log(
                    "INFO", "sgcc_meters_selected",
                    f"确认接入国网户号 {chosen}", source="utility",
                )
                self._json({
                    "ok": True, "accounts": accounts, "selected": chosen,
                    "utility": public_utility_config(), "ui": read_ui_config(),
                })
                return
            if path == "/api/utility/sgcc/auth":
                self._check_local_json()
                payload = self._read_json() or {}
                action = str(payload.get("action") or "").strip()
                cfg = read_utility_config()["electricity"]
                user = str(payload.get("sgccUser") or cfg.get("sgccUser") or "").strip()
                digest = str(cfg.get("sgccPasswordMd5") or "").strip().lower()
                if payload.get("sgccPassword"):
                    digest = hashlib.md5(str(payload["sgccPassword"]).encode("utf-8")).hexdigest()
                if not user or len(digest) != 32:
                    raise ValueError("请先保存网上国网手机号与密码")
                def sgcc_web_fallback() -> None:
                    try:
                        web = WebChannel(
                            user, digest, sgcc_web_state_path(str(DATA_DIR)),
                            on_log=lambda level, msg: self.logger.log(
                                level, "sgcc_web", msg, source="utility"),
                        )
                        web.login()
                        rows = serialize_meters(web.meters())
                        if not rows:
                            raise SgccError("当前国网账号下未查到已绑定户号，请先在「网上国网」App 绑定户号", "no_meter")
                    except SgccError as web_error:
                        self._json({"ok": False, "error": str(web_error),
                                    "status": web_error.status}, 400)
                        return
                    session_days = max(0, (web.expires_at - int(time.time())) // 86400)
                    write_sgcc_meters(str(DATA_DIR), rows, "sgcc_web", session_days)
                    self._json({
                        "ok": True, "needSmsCode": False, "channel": "web",
                        "meters": rows, "accounts": read_utility_accounts(),
                        "sessionDays": session_days,
                    })

                client = SgccAppClient(
                    user, digest, sgcc_state_path(str(DATA_DIR)),
                    on_log=lambda level, msg: self.logger.log(level, "sgcc_app", msg, source="utility"),
                )
                if action == "sms":
                    try:
                        client.login()
                    except SgccError as error:
                        if error.status == "new_device":
                            key = client.send_device_sms()
                            full = read_config_file()
                            u = dict((full.get("utility") or {}).get("electricity") or {})
                            u["sgccSmsKey"] = key
                            u["sgccUser"] = user
                            u["sgccPasswordMd5"] = digest
                            full.setdefault("utility", {})["electricity"] = u
                            write_config_file_raw(full)
                            self._json({"ok": True, "needSmsCode": True,
                                        "message": "已发送新设备短信，请输入 6 位验证码"})
                            return
                        if error.status == "captcha_required":
                            sgcc_web_fallback()
                            return
                        self._json({"ok": False, "error": str(error), "status": error.status}, 400)
                        return
                    rows = serialize_meters(client.meters)
                    session_days = max(0, (client.expires_at - int(time.time())) // 86400)
                    write_sgcc_meters(str(DATA_DIR), rows, "sgcc_app", session_days)
                    self._json({
                        "ok": True, "needSmsCode": False,
                        "meters": rows, "accounts": read_utility_accounts(),
                        "sessionDays": session_days,
                    })
                    return
                if action == "verify":
                    code = str(payload.get("code") or "").strip()
                    key = str(cfg.get("sgccSmsKey") or "")
                    if not code or not key:
                        raise ValueError("请先发送短信并填写 6 位验证码")
                    try:
                        client.login(force=True, code=code, code_key=key)
                    except SgccError as error:
                        if error.status == "captcha_required":
                            sgcc_web_fallback()
                            return
                        self._json({"ok": False, "error": str(error), "status": error.status}, 400)
                        return
                    full = read_config_file()
                    u = dict((full.get("utility") or {}).get("electricity") or {})
                    u["sgccSmsKey"] = ""
                    full.setdefault("utility", {})["electricity"] = u
                    write_config_file_raw(full)
                    cfg["sgccSmsKey"] = ""
                    rows = serialize_meters(client.meters)
                    session_days = max(0, (client.expires_at - int(time.time())) // 86400)
                    write_sgcc_meters(str(DATA_DIR), rows, "sgcc_app", session_days)
                    self._json({
                        "ok": True, "needSmsCode": False, "channel": "sgcc_app",
                        "meters": rows, "accounts": read_utility_accounts(),
                        "sessionDays": session_days,
                    })
                    return
                raise ValueError("未知国网认证操作：" + action)
            if path == "/api/utility/gas/bind":
                self._check_local_json()
                payload = self._read_json()
                action = str(payload.get("action") or "").strip()
                gas_cfg = read_utility_config()["gas"]
                if action == "query":
                    body = {
                        name: str(payload.get(name) or "").strip()
                        for name in ("customerName", "phone", "idNmb")
                    }
                    if len([value for value in body.values() if value]) < 2:
                        raise ValueError("请至少填写户名、手机号、身份证号中的两项")
                    result = kunlun_api_ok(
                        kunlun_api_post("others/getUserCodeByParam", body), "未查询到户号"
                    )
                    data = result.get("data") or {}
                    user_code = str(data.get("userCode") or "")
                    if not user_code:
                        raise ValueError("未查询到户号，请核对户名或手机号")
                    full = read_utility_config()
                    gas = dict(full["gas"])
                    gas.update(
                        {
                            "account": user_code,
                            "mdmCode": gas.get("mdmCode") or "9A83",
                            "cid": gas.get("cid") or "5000000100",
                        }
                    )
                    full["gas"] = gas
                    write_utility_config(full)
                    self._json(
                        {
                            "ok": True,
                            "userCode": user_code,
                            "customerName": str(data.get("customerName") or ""),
                            "address": str(data.get("address") or ""),
                            "config": read_utility_config()["gas"],
                        }
                    )
                    return
                if action == "send":
                    mobile = str(payload.get("mobile") or "").strip()
                    captcha_id = str(payload.get("captchaId") or "").strip()
                    captcha = str(payload.get("captcha") or "").strip()
                    if len(mobile) != 11 or not mobile.isdigit():
                        raise ValueError("请输入 11 位手机号")
                    if not captcha_id or not captcha:
                        raise ValueError("请输入图形验证码")
                    result = kunlun_api_ok(
                        kunlun_api_post(
                            "open/user/sendCaptcha",
                            {
                                "mobile": mobile,
                                "mdmCode": gas_cfg.get("mdmCode") or "9A83",
                                "type": 2,
                                "captchaId": captcha_id,
                                "captcha": captcha,
                            },
                        ),
                        "短信验证码发送失败",
                    )
                    self._json({"ok": True, "message": str(result.get("message") or "短信验证码已发送")})
                    return
                if action == "login":
                    mobile = str(payload.get("mobile") or "").strip()
                    dynamic_code = str(payload.get("dynamicCode") or "").strip()
                    if len(mobile) != 11 or not mobile.isdigit():
                        raise ValueError("请输入 11 位手机号")
                    if not dynamic_code:
                        raise ValueError("请输入短信验证码")
                    body: dict[str, Any] = {"mobile": mobile, "dynamicCode": dynamic_code}
                    if payload.get("captchaId") and payload.get("captcha"):
                        body["captchaId"] = str(payload["captchaId"])
                        body["captcha"] = str(payload["captcha"])
                    result = kunlun_api_ok(
                        kunlun_api_post("open/user/codeLogin", body), "短信登录失败"
                    )
                    token = str((result.get("data") or {}).get("token") or "")
                    if not token:
                        raise ValueError("登录未返回有效令牌")
                    kunlun_save_auth(token)
                    bind_message = ""
                    user_code = str(payload.get("userCode") or gas_cfg.get("account") or "").strip()
                    verify_way = str(payload.get("verifyWay") or "").strip()
                    verify_content = str(payload.get("verifyContent") or "").strip()
                    if user_code and verify_way in ("1", "2", "3") and verify_content:
                        try:
                            bind_result = kunlun_api_ok(
                                kunlun_api_post(
                                    "close/user/addUserCode",
                                    {
                                        "cid": gas_cfg.get("cid") or "5000000100",
                                        "userCode": user_code,
                                        "verifyWay": verify_way,
                                        "verifyContent": verify_content,
                                    },
                                    token=token,
                                ),
                                "户号绑定失败",
                            )
                            bind_message = str(bind_result.get("message") or "户号绑定成功")
                        except Exception as error:
                            bind_message = "户号绑定提示：" + str(error)
                    fetch_error = ""
                    count = 0
                    official_cfg = kunlun_official_config(read_utility_config()["gas"], token)
                    try:
                        row = fetch_utility(official_cfg, self.store, "gas")
                        count = int((row.get("raw") or {}).get("_batchCount") or 0)
                        kunlun_save_auth(token, apply_preset=True)
                    except Exception as error:
                        message = str(error)
                        if message in ("请求失败", "官网用气明细查询失败"):
                            message = "官网未查到该户号近31天明细，请确认户号已在官网网上营业厅绑定（956100）"
                        fetch_error = message
                    self.logger.log("INFO", "kunlun_bind", "昆仑燃气官网绑定完成", source="utility")
                    self._json(
                        {
                            "ok": True,
                            "tokenSaved": True,
                            "bindMessage": bind_message,
                            "count": count,
                            "fetchError": fetch_error,
                        }
                    )
                    return
                if action == "h5":
                    h5_token = str(payload.get("h5Token") or "").strip().strip('"').strip("'")
                    if h5_token.lower().startswith("bearer "):
                        h5_token = h5_token[7:].strip()
                    if not h5_token:
                        raise ValueError("请填写昆仑慧享家 H5 访问令牌")
                    rows, info = kunlun_h5_days(
                        gas_cfg,
                        h5_token,
                        self.store,
                        days=31,
                        customer_name=str(payload.get("customerName") or "").strip(),
                        tel_num=str(payload.get("phone") or "").strip(),
                    )
                    full = read_utility_config()
                    gas = dict(full["gas"])
                    gas.update(
                        {
                            "h5Token": h5_token,
                            "account": info["customerCode"] or gas.get("account") or "",
                            "badge": info["badge"] or gas.get("badge") or "",
                        }
                    )
                    full["gas"] = gas
                    write_utility_config(full)
                    self.logger.log("INFO", "kunlun_h5_bind", "昆仑慧享家 H5 用气明细回填成功", source="utility")
                    self._json(
                        {
                            "ok": True,
                            "count": len(rows),
                            "account": info["customerCode"],
                            "message": f"已从 H5 回填近31天用气明细 {len(rows)} 条",
                        }
                    )
                    return
                if action == "fetch":
                    cfg = read_utility_config()["gas"]
                    if not cfg.get("token"):
                        raise ValueError("尚未完成官网绑定")
                    cfg = kunlun_official_config(cfg)
                    with UtilityFetchTracker(
                        self.store, self.logger, "gas",
                        account=str(cfg.get("account") or "").strip(),
                        channel="kunlun_official", trigger="manual",
                    ) as tracker:
                        row = fetch_utility(cfg, self.store, "gas", tracker=tracker)
                        count = int((row.get("raw") or {}).get("_batchCount") or 0)
                        self._json({"ok": True, "count": count, "record": row})
                        return
                raise ValueError("未知绑定操作：" + action)
            if path == "/api/utility/refresh":
                self._check_local_json()
                refresh_payload = self._read_json() or {}
                full_refresh = bool(refresh_payload.get("full"))
                only_account = str(refresh_payload.get("account") or "").strip()
                only_key = str(refresh_payload.get("key") or "").strip()
                config = read_config_file()
                refreshed: dict[str, Any] = {}
                for key, item, account in utility_targets(config):
                    if only_account and account != only_account:
                        continue
                    if only_key and key != only_key:
                        continue
                    tag = f"{key}:{account}" if account else key
                    sgcc = is_sgcc_preset(key, item)
                    cdgas = is_cdgas_preset(key, item)
                    if not item["enabled"] or item["mode"] != "http" or (not item["url"] and not sgcc and not cdgas):
                        continue
                    channel = "sgcc_web" if sgcc else str(item.get("preset") or "http")
                    with UtilityFetchTracker(
                        self.store, self.logger, key, account=account,
                        channel=channel, trigger="manual",
                    ) as tracker:
                        try:
                            if sgcc:
                                result = sgcc_fetch_records(
                                    item, self.store, self.logger, account=account,
                                    full=full_refresh, tracker=tracker,
                                )
                                self.server.utility.last_run[(key, account)] = time.time()  # type: ignore[attr-defined]
                                refreshed[tag] = {"ok": True, "result": result}
                                tracker.message = f"日明细 {result.get('days', 0)} 天，月账单 {result.get('monthly', 0)} 条"
                            elif cdgas:
                                result = cdgas_fetch_records(
                                    item, self.store, self.logger, account=account,
                                    full=full_refresh, tracker=tracker,
                                )
                                self.server.utility.last_run[(key, account)] = time.time()  # type: ignore[attr-defined]
                                refreshed[tag] = {"ok": True, "result": result}
                                tracker.message = (
                                    f"远传表 {result.get('reading', 0)} m³（{result.get('readAt', '')}），"
                                    f"日用量 {result.get('days', 0)} 天，月账单 {result.get('months', 0)} 条"
                                )
                            else:
                                record = fetch_utility(item, self.store, key, full=full_refresh, tracker=tracker)
                                tracker.upsert(
                                    key, record["date"], record["usage"], record["cost"],
                                    str(item["unit"]), "手动刷新", "http", record["raw"],
                                    account=account,
                                )
                                self.server.utility.last_run[(key, account)] = time.time()  # type: ignore[attr-defined]
                                refreshed[tag] = {"ok": True, "record": record}
                        except (SgccError, CdgasError) as error:
                            refreshed[tag] = {"ok": False, "error": str(error), "status": error.status}
                        except Exception as error:
                            message = str(error)
                            if key == "gas" and item.get("preset") == "kunlun_official":
                                if "403" in message:
                                    message = "官网认证已失效，请重新完成绑定"
                                elif message in ("请求失败", "官网用气明细查询失败"):
                                    message = "官网未查到该户号近31天明细，请确认户号已在官网网上营业厅绑定（956100）"
                            needs_token = str(item.get("preset") or "") in (
                                "kunlun_official", "kunlun_daily", "kunlun_31days"
                            )
                            need_bind = key == "gas" and needs_token and (
                                not item.get("token")
                                or any(word in message for word in ("令牌", "登录", "绑定", "403"))
                            )
                            refreshed[tag] = {"ok": False, "error": message, "needBind": need_bind}
                self._json({"ok": True, "refreshed": refreshed})
                return
            if path == "/api/utility/fetch-logs/cleanup":
                self._check_local_json()
                payload = self._read_json() or {}
                try:
                    keep_days = float(payload.get("keepDays", 30))
                    keep_days = max(1, min(keep_days, 3660))
                    before_ts = time.time() - keep_days * 86400
                except (TypeError, ValueError) as error:
                    raise ValueError("清理参数无效：" + str(error)) from error
                deleted = self.store.cleanup_utility_fetch_logs(before_ts)
                self.logger.log(
                    "INFO", "utility_fetch_log_cleanup",
                    f"清理能源拉取日志 {deleted} 条", {"keepDays": keep_days},
                    quiet=True, source="utility",
                )
                self._json({"ok": True, "deleted": deleted, "beforeTs": before_ts})
                return
            if path == "/api/utility/history/update":
                self._check_local_json()
                payload = self._read_json() or {}
                try:
                    record_id = int(payload.get("id") or 0)
                    usage = float(payload.get("usage"))
                    cost_raw = payload.get("cost")
                    cost = None if cost_raw in (None, "") else float(cost_raw)
                    if usage < 0 or (cost is not None and cost < 0):
                        raise ValueError("用量和费用不能为负数")
                except (TypeError, ValueError) as error:
                    raise ValueError("修改参数无效：" + str(error)) from error
                old = self.store.update_utility_record(record_id, usage, cost, str(payload.get("note") or ""))
                if old is None:
                    self._json({"error": "记录不存在"}, 404)
                    return
                self.logger.log(
                    "INFO", "utility_history_update",
                    f"手工修正 {old['key']} {old['date']} 用量 {usage} 费用 {cost}",
                    {"id": record_id, "old": old, "usage": usage, "cost": cost},
                    source="utility",
                )
                self._json({"ok": True, "old": old})
                return
            if path == "/api/utility/history/delete":
                self._check_local_json()
                payload = self._read_json() or {}
                try:
                    record_id = int(payload.get("id") or 0)
                except (TypeError, ValueError) as error:
                    raise ValueError("删除参数无效：" + str(error)) from error
                old = self.store.delete_utility_record(record_id)
                if old is None:
                    self._json({"error": "记录不存在"}, 404)
                    return
                self.logger.log(
                    "INFO", "utility_history_delete",
                    f"手工删除 {old['key']} {old['date']} 用量 {old['usage']}",
                    {"id": record_id, "record": old},
                    source="utility",
                )
                self._json({"ok": True, "old": old})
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
    listen_hosts = list(config["extra_hosts"])
    listen_hosts.extend(
        [config["tailscale_host"]] if config["tailscale_host"] else tailscale_hosts()
    )
    for host in listen_hosts:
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
        print(f"家庭能耗仪表盘: http://{host}:{config['port']}")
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
