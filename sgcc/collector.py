"""网上国网 → 本项目 utility_records 的采集适配层。

App 通道为主；当 App 登录触发图形验证码风控（RK007/RK008/RK1003）时，
自动切换到网页纯 HTTP 通道（无需浏览器与人工过题）继续取数。
按户号隔离写入，月度账单电费按当月日用电量比例分摊到每日，
使首页 30 天卡片、悬浮提示与 /utility 详情页的费用、阶梯与同比环比全部沿用现有口径。
"""
from __future__ import annotations

import json
import os
import time
from datetime import date, datetime, timedelta
from typing import Any, Callable

from .app_client import CHINA, Meter, SgccAppClient, SgccError, parse_daily_rows, parse_monthly_rows
from .web_client import WebChannel, parse_web_daily_rows, parse_web_monthly_rows

DAILY_CHUNK = 40          # 单次日明细窗口上限（与官方近 30 天口径留余量）
DAILY_MAX_DAYS = 366      # historyDays=0 时的最大日明细回溯
MONTH_MAX_YEARS = 3       # 网上国网官方月度账单近 3 年


def sgcc_state_path(data_dir: str) -> str:
    return os.path.join(data_dir, "sgcc_device.json")


def sgcc_web_state_path(data_dir: str) -> str:
    return os.path.join(data_dir, "sgcc_web_session.json")


def sgcc_meters_cache_path(data_dir: str) -> str:
    return os.path.join(data_dir, "sgcc_meters.json")


def serialize_meters(meters: list[Meter]) -> list[dict[str, Any]]:
    """登录读取到的户号清单：明文户号 + 国网返回的脱敏户名/地址与供电所。"""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for m in meters:
        account = str(m.cons_no_src or m.cons_no or "").strip()
        if not account or account in seen:
            continue
        seen.add(account)
        out.append({
            "account": account,
            "name": m.cons_name,
            "address": m.elec_addr,
            "orgName": m.org_name,
            "isDefault": bool(m.is_default),
            "proNo": m.pro_no,
            "orgNo": m.org_no,
        })
    return out


def read_sgcc_meters(data_dir: str) -> list[dict[str, Any]]:
    try:
        with open(sgcc_meters_cache_path(data_dir), "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return []
    rows = data.get("meters") if isinstance(data, dict) else data
    return [r for r in rows if isinstance(r, dict) and r.get("account")] if isinstance(rows, list) else []


def write_sgcc_meters(data_dir: str, meters: list[dict[str, Any]],
                      channel: str = "", session_days: int = 0) -> None:
    os.makedirs(data_dir, exist_ok=True)
    path = sgcc_meters_cache_path(data_dir)
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"meters": meters, "channel": channel,
                       "sessionDays": session_days, "savedAt": int(time.time())},
                      f, ensure_ascii=False, indent=2)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except OSError:
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"meters": meters, "channel": channel,
                       "sessionDays": session_days, "savedAt": int(time.time())},
                      f, ensure_ascii=False, indent=2)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass


def sgcc_discover_meters(
    user: str,
    digest: str,
    data_dir: str,
    on_log: Callable[[str, str], None] | None = None,
) -> dict[str, Any]:
    """登录国网（App 优先，风控自动切网页）并读取账号下绑定的户号。"""
    client = SgccAppClient(user, digest, sgcc_state_path(data_dir), on_log=on_log)
    channel = "sgcc_app"
    expires_at = 0
    try:
        client.login()
        meters = client.meters
        expires_at = client.expires_at
    except SgccError as error:
        if error.status != "captcha_required":
            raise
        if on_log:
            on_log("INFO", "App 通道触发图形验证码风控，读取户号自动切换网页通道")
        web = WebChannel(user, digest, sgcc_web_state_path(data_dir), on_log=on_log)
        web.login()
        meters = web.meters()
        expires_at = web.expires_at
        channel = "sgcc_web"
    rows = serialize_meters(meters)
    if not rows:
        raise SgccError("当前国网账号下未查到已绑定户号，请先在「网上国网」App 绑定户号", "no_meter")
    session_days = max(0, (expires_at - int(time.time())) // 86400)
    write_sgcc_meters(data_dir, rows, channel, session_days)
    return {"meters": rows, "channel": channel, "sessionDays": session_days}


def _pick_meter(meters: list[Meter], account: str, label: str = "国网") -> Meter:
    if not meters:
        raise SgccError(f"当前{label}账号下未查到已绑定户号，请先在「网上国网」App 绑定户号", "no_meter")
    wanted = str(account or "").strip()
    if not wanted:
        return next((m for m in meters if m.is_default), meters[0])
    for m in meters:
        if wanted in (m.cons_no_src, m.cons_no, m.account_id):
            return m
    choices = "、".join(sorted({m.cons_no_src or m.cons_no for m in meters if (m.cons_no_src or m.cons_no)}))
    raise SgccError(
        f"当前{label}账号未绑定户号 {wanted}（账号下可用户号：{choices or '无'}）", "account_not_bound"
    )


def _date_windows(end: date, days: int) -> list[tuple[date, date]]:
    start = end - timedelta(days=days - 1)
    windows: list[tuple[date, date]] = []
    cur = start
    while cur <= end:
        stop = min(cur + timedelta(days=DAILY_CHUNK - 1), end)
        windows.append((cur, stop))
        cur = stop + timedelta(days=1)
    return windows


def _collect_common(
    cfg: dict[str, Any],
    store_upsert: Callable[..., None],
    *,
    meters: list[Meter],
    meter: Meter,
    daily: Callable[[date, date], dict[str, Any]],
    monthly: Callable[[int], dict[str, Any]],
    parse_daily: Callable[[dict[str, Any]], list[dict[str, Any]]],
    parse_monthly: Callable[[dict[str, Any]], dict[str, dict[str, Any]]],
    account: str,
    full: bool,
    channel: str,
    expires_at: int,
    restrict_account: bool = True,
) -> dict[str, Any]:
    cons = meter.cons_no_src or meter.cons_no
    target_account = cons if restrict_account else (str(account or "").strip() or cons)

    try:
        history_days = int(cfg.get("historyDays") or 0)
    except (TypeError, ValueError):
        history_days = 0
    if full or history_days <= 0:
        days = DAILY_MAX_DAYS
    else:
        days = max(history_days, DAILY_CHUNK)

    today = datetime.now(CHINA).date()
    end = today - timedelta(days=1)     # 国网日电量滞后一天发布
    raw_days: dict[str, dict[str, Any]] = {}
    for start, stop in _date_windows(end, days):
        for row in parse_daily(daily(start, stop)):
            raw_days[row["date"]] = row

    years = sorted(
        {today.year, today.year - 1, today.year - 2} | {int(d[:4]) for d in raw_days},
        reverse=True,
    )[:MONTH_MAX_YEARS]
    monthly_bills: dict[str, dict[str, Any]] = {}
    for year in years:
        monthly_bills.update(parse_monthly(monthly(year)))

    month_usage: dict[str, float] = {}
    for day, row in raw_days.items():
        ym = day[:7]
        month_usage[ym] = month_usage.get(ym, 0.0) + float(row["usage"])
    for day, row in raw_days.items():
        ym = day[:7]
        bill = monthly_bills.get(ym) or {}
        cost = bill.get("cost")
        if cost is not None and month_usage.get(ym, 0) > 0:
            row["cost"] = round(cost * row["usage"] / month_usage[ym], 2)
            row["monthBillCost"] = cost
        else:
            row["cost"] = None

    for day in sorted(raw_days):
        row = raw_days[day]
        raw = {k: v for k, v in row.items() if k != "date"}
        raw["meter"] = cons
        raw["source"] = channel
        store_upsert(
            "electricity", day, row["usage"], row["cost"], "kWh",
            "自动采集", channel, raw, account=target_account,
        )

    month_source = channel + "_month"
    monthly_count = 0
    for ym in sorted(monthly_bills):
        bill = monthly_bills[ym]
        if bill.get("usage") is None:
            continue
        raw = {
            "meter": cons, "source": month_source,
            "granularity": "month", "billMonth": ym,
        }
        store_upsert(
            "electricity", f"{ym}-01", bill["usage"], bill.get("cost"), "kWh",
            "月度账单", month_source, raw, account=target_account,
        )
        monthly_count += 1
    return {
        "days": len(raw_days),
        "months": len(monthly_bills),
        "monthly": monthly_count,
        "latest": max(raw_days) if raw_days else None,
        "meter": cons,
        "meters": serialize_meters(meters),
        "sessionDays": max(0, (expires_at - int(time.time())) // 86400),
        "channel": channel,
    }


def _collect_web(
    user: str,
    digest: str,
    store_upsert: Callable[..., None],
    *,
    data_dir: str,
    account: str,
    full: bool,
    on_log: Callable[[str, str], None] | None,
) -> dict[str, Any]:
    def log(level: str, message: str) -> None:
        if on_log:
            on_log(level, message)

    web = WebChannel(user, digest, sgcc_web_state_path(data_dir), on_log=log)
    try:
        web.login()
        meters = web.meters()
        meter = _pick_meter(meters, account, "网页")
        result = _collect_common(
            {}, store_upsert,
            meters=meters, meter=meter,
            daily=lambda start, stop: web.daily(
                meter, start.isoformat(), stop.isoformat(), start.year
            ),
            monthly=lambda year: web.monthly(meter, year),
            parse_daily=parse_web_daily_rows,
            parse_monthly=parse_web_monthly_rows,
            account=account, full=full, channel="sgcc_web",
            expires_at=web.expires_at, restrict_account=True,
        )
        write_sgcc_meters(data_dir, result["meters"], "sgcc_web", result["sessionDays"])
        return result
    except SgccError as error:
        if error.status == "captcha_required":
            raise SgccError(
                "国网要求滑块/点选安全验证，App 与网页通道均被拦截；"
                "请先在「网上国网」App 手工登录一次，或明日再试", "captcha_required"
            ) from error
        raise


def sgcc_collect(
    cfg: dict[str, Any],
    store_upsert: Callable[..., None],
    *,
    data_dir: str,
    account: str = "",
    full: bool = False,
    on_log: Callable[[str, str], None] | None = None,
    restrict_account: bool = True,  # noqa: F811 - 兼容既有调用签名
) -> dict[str, Any]:
    """App 通道登录一次（15 天内自动续期）；触发图形验证码风控时自动切网页通道。"""
    user = str(cfg.get("sgccUser") or "").strip()
    digest = str(cfg.get("sgccPasswordMd5") or "").strip().lower()
    if not user or len(digest) != 32:
        raise SgccError("请先在能耗设置中填写网上国网手机号与密码", "invalid_auth")
    client = SgccAppClient(user, digest, sgcc_state_path(data_dir), on_log=on_log)
    try:
        client.login()
    except SgccError as error:
        if error.status != "captcha_required":
            raise
        if on_log:
            on_log("INFO", "App 通道触发图形验证码风控，自动切换网页通道取数")
        return _collect_web(user, digest, store_upsert, data_dir=data_dir,
                            account=account, full=full, on_log=on_log)

    meter = _pick_meter(client.meters, account)
    result = _collect_common(
        cfg, store_upsert,
        meters=client.meters, meter=meter,
        daily=lambda start, stop: client.daily(meter, start, stop),
        monthly=lambda year: client.monthly(meter, year),
        parse_daily=parse_daily_rows,
        parse_monthly=parse_monthly_rows,
        account=account, full=full, channel="sgcc_app",
        expires_at=client.expires_at, restrict_account=restrict_account,
    )
    write_sgcc_meters(data_dir, result["meters"], "sgcc_app", result["sessionDays"])
    return result
