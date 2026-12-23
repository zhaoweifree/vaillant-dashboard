"""网上国网 App 通道 → 本项目 utility_records 的采集适配层。

按户号隔离写入，月度账单电费按当月日用电量比例分摊到每日，
使首页 30 天卡片、悬浮提示与 /utility 详情页的费用、阶梯与同比环比全部沿用现有口径。
"""
from __future__ import annotations

import os
from datetime import date, datetime, timedelta
from typing import Any, Callable

from .app_client import CHINA, Meter, SgccAppClient, SgccError, parse_daily_rows, parse_monthly_rows

DAILY_CHUNK = 40          # 单次日明细窗口上限（与官方近 30 天口径留余量）
DAILY_MAX_DAYS = 366      # historyDays=0 时的最大日明细回溯
MONTH_MAX_YEARS = 3       # 网上国网官方月度账单近 3 年


def sgcc_state_path(data_dir: str) -> str:
    return os.path.join(data_dir, "sgcc_device.json")


def _pick_meter(client: SgccAppClient, account: str) -> Meter:
    if not client.meters:
        raise SgccError("当前国网账号下未查到已绑定户号，请先在「网上国网」App 绑定户号", "no_meter")
    wanted = str(account or "").strip()
    if not wanted:
        return client.meters[0]
    for m in client.meters:
        if wanted in (m.cons_no_src, m.cons_no, m.account_id):
            return m
    choices = "、".join(sorted({m.cons_no_src or m.cons_no for m in client.meters if (m.cons_no_src or m.cons_no)}))
    raise SgccError(
        f"当前国网账号未绑定户号 {wanted}（账号下可用户号：{choices or '无'}）", "account_not_bound"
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


def sgcc_collect(
    cfg: dict[str, Any],
    store_upsert: Callable[..., None],
    *,
    data_dir: str,
    account: str = "",
    full: bool = False,
    on_log: Callable[[str, str], None] | None = None,
    restrict_account: bool = True,
) -> dict[str, Any]:
    """登录一次（15 天内自动续期），取日/月电量并批量入库。

    `store_upsert(key, date, usage, cost, unit, note, source, raw, account=...)`
    """
    user = str(cfg.get("sgccUser") or "").strip()
    digest = str(cfg.get("sgccPasswordMd5") or "").strip().lower()
    if not user or len(digest) != 32:
        raise SgccError("请先在能耗设置中填写网上国网手机号与密码", "invalid_auth")
    client = SgccAppClient(user, digest, sgcc_state_path(data_dir), on_log=on_log)
    client.login()
    meter = _pick_meter(client, account)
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
        plain = client.daily(meter, start, stop)
        for row in parse_daily_rows(plain):
            raw_days[row["date"]] = row

    # 月度账单：覆盖日明细涉及的年份，最多近 3 年
    years = sorted({int(d[:4]) for d in raw_days}, reverse=True)[:MONTH_MAX_YEARS]
    if not years:
        years = [today.year]
    monthly: dict[str, dict[str, Any]] = {}
    for year in years:
        plain = client.monthly(meter, year)
        monthly.update(parse_monthly_rows(plain))

    # 月账单电费按当月已入库日电量比例分摊；未出账月份保持 None
    month_usage: dict[str, float] = {}
    for day, row in raw_days.items():
        ym = day[:7]
        month_usage[ym] = month_usage.get(ym, 0.0) + float(row["usage"])
    for day, row in raw_days.items():
        ym = day[:7]
        bill = monthly.get(ym) or {}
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
        raw["source"] = "sgcc_app"
        store_upsert(
            "electricity", day, row["usage"], row["cost"], "kWh",
            "自动采集", "sgcc_app", raw, account=target_account,
        )
    return {
        "days": len(raw_days),
        "months": len(monthly),
        "latest": max(raw_days) if raw_days else None,
        "meter": cons,
        "meters": [m.cons_no_src or m.cons_no for m in client.meters],
        "sessionDays": max(0, (client.expires_at - int(time.time())) // 86400),
    }
