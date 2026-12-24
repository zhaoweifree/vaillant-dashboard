"""网上国网网页通道（纯 HTTP 兜底）：App 触发图形验证码风控时自动接管。

移植自 tiejiang29/state_grid（MIT）的 web_api.py 与 data_client.py 业务载荷，
仅保留本项目需要的登录、户号列表、日电量与月账单，零第三方依赖、不开浏览器。

实测要点（上游 2026-10 记录）：
  1. 登录体只发 `params`，多发 loginKey/code/Channels 会被服务端硬拒；
  2. 首轮空手发一次 c44/f06 拿 RK1003（服务端挂题），再补
     complexSliderRet=0 + complexSliderType=clickImg 重发，服务端不回头核对腾讯组件；
  3. 同一组风控码（RK007/RK008/RK1003）在 App 侧要人过题，在网页侧无需过题；
  4. Authorization/t 取令牌前半段，信封内层 _access_token/_t 取后半段；
  5. 会话与 bearer 持久化在 data/sgcc_web_session.json（权限 0600）。
"""
from __future__ import annotations

import json
import os
import random
import time
import urllib.error
from datetime import datetime
import urllib.parse
import urllib.request
from http.cookiejar import CookieJar
from typing import Any

from .app_client import CHINA, Meter, SgccError
from .crypt import a, b, c, d, e

BASE_API = "https://www.95598.cn/api"
KEY_API = "/oauth2/outer/c02/f02"
AUTHORIZE_API = "/oauth2/oauth/authorize"
WEB_TOKEN_API = "/oauth2/outer/getWebToken"
LOGIN_API = "/osg-web0004/open/c44/f06"
METER_API = "/osg-open-uc0001/member/c9/f02"
DAILY_API = "/osg-web0004/member/c24/f01"
MONTHLY_API = "/osg-open-bc0001/member/c01/f02"

APP_KEY = "0329843199564c55809c77959792b558"
APP_SECRET = "4c1974786ee54d3bb4fb82c1ec5cd1a8"
SERVER_PUBLIC_KEY = (
    "04461932EDC916BFEF2EA324056296214E8281FDF9F962C82E28D59C7B98BB5ED"
    "479801B8AB8F86E933B73A136A431D40E0FF769A7209E63E67C8B9326F277A058"
)
LOGIN_STATE = "state_grid"
LOGIN_MEMBER = "0902"
JSON_TYPE = "application/json;charset=UTF-8"
BEARER_LIFE_SAFETY_S = 300
TOKEN_FALLBACK_S = 15 * 86400
CAPTCHA_CODES = {"RK007", "RK008", "RK1003"}
RATE_LIMIT_CODES = {"11401", "RK001"}

CONFIGURATION: dict[str, Any] = {
    "uscInfo": {"member": LOGIN_MEMBER, "devciceIp": "", "devciceId": "", "tenant": LOGIN_STATE},
    "source": "SGAPP",
    "target": "32101",
    "channelCode": LOGIN_MEMBER,
    "channelNo": LOGIN_MEMBER,
    "day": {
        "channelCode": LOGIN_MEMBER, "clearCache": "11", "funcCode": "WEBALIPAY_01",
        "promotCode": "1", "promotType": "1", "serviceCode": "BCP_000026", "source": "app",
    },
}


def _dump(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def _payload(plain: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(plain, dict):
        return {}
    data = plain.get("data")
    if isinstance(data, dict):
        biz = data.get("bizrt")
        return biz if isinstance(biz, dict) else data
    return plain


def _srvrt(plain: dict[str, Any]) -> dict[str, Any]:
    data = plain.get("data") if isinstance(plain, dict) else None
    srv = data.get("srvrt") if isinstance(data, dict) else None
    return srv if isinstance(srv, dict) else {}


def _decrypt(plain: dict[str, Any], key: str) -> dict[str, Any]:
    if not isinstance(plain, dict):
        return {}
    blob = plain.get("encryptData")
    if not blob and isinstance(plain.get("data"), str):
        blob = plain["data"]
    if blob and key:
        try:
            inner = json.loads(b(str(blob), key))
            if isinstance(inner, dict):
                return inner
        except Exception:
            pass
    return plain


def _classify(code: str, srvrt: dict[str, Any], plain: dict[str, Any]) -> str:
    text = str(srvrt.get("resultMessage") or plain.get("message") or "")
    result_code = str(srvrt.get("resultCode") or "")
    if code in RATE_LIMIT_CODES or "RK001" in text:
        return "rate_limited"
    if code in CAPTCHA_CODES:
        return "captcha_required"
    if "验证码" in text:
        return "invalid_code"
    if result_code in ("0100", "0101") or "密码" in text or "账号" in text:
        return "invalid_auth"
    if not plain:
        return "cannot_connect"
    return "unknown"


def _classify_error(code: str, srvrt: dict[str, Any], plain: dict[str, Any]) -> SgccError:
    status = _classify(code, srvrt, plain)
    text = str(srvrt.get("resultMessage") or plain.get("message") or "")[:100]
    messages = {
        "rate_limited": "今日登录额度已达上限（RK001），请明日再试",
        "captcha_required": "国网要求滑块/点选安全验证，App 与网页通道均被拦截；请先在「网上国网」App 手工登录一次，或明日再试",
        "invalid_code": "短信验证码错误或已过期，请重新获取",
        "invalid_auth": "手机号或密码不正确",
        "cannot_connect": "无法连接国网网关，请稍后重试",
    }
    return SgccError(messages.get(status, text or f"登录失败（code={code}）"), status)


class WebChannel:
    """网页通道会话：握手、登录、bearer 续期与加密业务请求。"""

    def __init__(self, account: str, password_digest: str, state_path: str,
                 on_log: Any = None) -> None:
        self.account = str(account or "").strip()
        self.password_digest = str(password_digest or "").strip().lower()
        self.state_path = state_path
        self.on_log = on_log
        self.key_code = ""
        self.public_key = SERVER_PUBLIC_KEY
        self.token = ""
        self.user_info: dict[str, Any] = {}
        self.access_token = ""
        self.bearer_deadline = 0.0
        self.expires_at = 0
        self.cooldown_until = 0.0
        self.last_error = ""
        self._opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(CookieJar())
        )
        self.load()

    def _log(self, message: str, level: str = "DEBUG") -> None:
        if self.on_log:
            self.on_log(level, message)

    def load(self) -> None:
        try:
            with open(self.state_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            return
        if str(data.get("account") or "") != self.account:
            return
        if str(data.get("passwordDigest") or "") != self.password_digest:
            return
        self.key_code = str(data.get("keyCode") or "")
        self.public_key = str(data.get("publicKey") or "") or SERVER_PUBLIC_KEY
        self.token = str(data.get("token") or "")
        info = data.get("userInfo")
        self.user_info = info if isinstance(info, dict) else {}
        self.access_token = str(data.get("accessToken") or "")
        self.bearer_deadline = float(data.get("bearerDeadline") or 0)
        self.expires_at = int(data.get("expiresAt") or 0)
        self.cooldown_until = float(data.get("cooldownUntil") or 0)

    def save(self) -> None:
        tmp = self.state_path + ".tmp"
        data = {
            "account": self.account, "passwordDigest": self.password_digest,
            "keyCode": self.key_code, "publicKey": self.public_key,
            "token": self.token, "userInfo": self.user_info,
            "accessToken": self.access_token, "bearerDeadline": self.bearer_deadline,
            "expiresAt": self.expires_at, "cooldownUntil": self.cooldown_until,
            "savedAt": int(time.time()),
        }
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.state_path)
        except OSError:
            with open(self.state_path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
            try:
                os.chmod(self.state_path, 0o600)
            except OSError:
                pass

    def _raw(self, url: str, body: Any, headers: dict[str, str]) -> dict[str, Any]:
        time.sleep(random.uniform(0.3, 0.5))
        raw = body.encode("utf-8") if isinstance(body, str) else json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        req = urllib.request.Request(url, data=raw, headers=headers, method="POST")
        try:
            with self._opener.open(req, timeout=25) as resp:
                text = resp.read().decode("utf-8", "replace")
        except (urllib.error.URLError, OSError) as exc:
            self.last_error = "cannot_connect"
            self._log(f"网页通道请求失败：{type(exc).__name__} {str(exc)[:80]}")
            return {}
        if not text.startswith("{"):
            self.last_error = "cannot_connect"
            return {}
        try:
            plain = json.loads(text)
            return plain if isinstance(plain, dict) else {}
        except ValueError:
            return {}

    def _headers(self, ts: int, with_key: bool = True) -> dict[str, str]:
        headers = {
            "Accept": JSON_TYPE, "Content-Type": JSON_TYPE, "version": "1.0",
            "source": "0901", "timestamp": str(ts), "wsgwType": "web", "appKey": APP_KEY,
            "User-Agent": "Mozilla/5.0",
        }
        if with_key and self.key_code:
            headers["keyCode"] = self.key_code
        return headers

    def _envelope(self, payload: Any, ts: int, wrap: bool = True) -> dict[str, str]:
        inner = payload if not wrap else {
            "_access_token": self.access_token[len(self.access_token) // 2:] if self.access_token else "",
            "_t": self.token[len(self.token) // 2:] if self.token else "",
            "_data": payload, "_s": ts,
        }
        cipher = a(_dump(inner), self.key_code)
        return {"data": cipher + c(cipher + str(ts)), "skey": d(self.key_code, self.public_key),
                "timestamp": str(ts)}

    def _post(self, api: str, payload: Any, ts: int = 0, wrap: bool = True) -> dict[str, Any]:
        ts = ts or int(time.time() * 1000)
        headers = self._headers(ts)
        if api in (METER_API, DAILY_API, MONTHLY_API) and self.access_token:
            headers["Authorization"] = "Bearer " + self.access_token[:len(self.access_token) // 2]
            headers["t"] = self.token[:len(self.token) // 2]
        plain = self._raw(BASE_API + api, self._envelope(payload, ts, wrap), headers)
        return _decrypt(plain, self.key_code)

    def _post_form(self, api: str, payload: dict[str, Any], key: str, ts: int) -> dict[str, Any]:
        headers = self._headers(ts, with_key=False)
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        plain = self._raw(BASE_API + api, urllib.parse.urlencode(payload), headers)
        return _decrypt(plain, key)

    def handshake(self) -> bool:
        local_key = e(32, 16, 2)
        ts = int(time.time() * 1000)
        cipher = a(_dump({"client_id": APP_KEY, "client_secret": APP_SECRET}), local_key)
        body = {"data": cipher + c(cipher + str(ts)), "skey": d(local_key, SERVER_PUBLIC_KEY),
                "client_id": APP_KEY, "timestamp": str(ts)}
        plain = self._raw(BASE_API + KEY_API, body, self._headers(ts))
        biz = _payload(_decrypt(plain, local_key))
        key_code = str(biz.get("keyCode") or "")
        if not key_code:
            self.last_error = _classify(str(plain.get("code") or ""), _srvrt(plain), plain)
            return False
        self.key_code = key_code
        self.public_key = str(biz.get("publicKey") or "") or SERVER_PUBLIC_KEY
        return True

    def _login_body(self, with_answer: bool) -> dict[str, Any]:
        body = {"params": {
            "uscInfo": {"devciceIp": "", "tenant": LOGIN_STATE, "member": LOGIN_MEMBER,
                        "devciceId": ""},
            "quInfo": {"optSys": "android", "pushId": "000000", "addressProvince": "110100",
                       "password": self.password_digest.upper(),
                       "addressRegion": "110101", "account": self.account,
                       "addressCity": "330100"},
        }}
        if with_answer:
            body["complexSliderRet"] = 0
            body["complexSliderType"] = "clickImg"
        return body

    def _attempt_login(self) -> bool:
        if not self.handshake():
            raise SgccError("无法连接国网网页网关，请稍后重试", "cannot_connect")
        ts = int(time.time() * 1000)
        plain = self._post(LOGIN_API, self._login_body(False), ts)
        code = str(plain.get("code") or "")
        biz = _payload(plain)
        if not biz.get("token"):
            if code not in CAPTCHA_CODES:
                err = _classify_error(code, _srvrt(plain), plain)
                self.last_error = err.status
                raise err
            plain = self._post(LOGIN_API, self._login_body(True), ts + 1)
            code = str(plain.get("code") or "")
            biz = _payload(plain)
        if not biz.get("token"):
            err = _classify_error(code, _srvrt(plain), plain)
            self.last_error = err.status
            raise err
        self.token = str(biz["token"])
        info = biz.get("userInfo")
        self.user_info = info[0] if isinstance(info, list) and info else (info or {})
        self.expires_at = int(time.time()) + TOKEN_FALLBACK_S
        self.save()
        self._log("网页通道登录成功", "INFO")
        return True

    def ensure_bearer(self) -> bool:
        if self.access_token and time.time() < self.bearer_deadline:
            return True
        if not self.token:
            return False
        ts = int(time.time() * 1000)
        auth = self._post_form(AUTHORIZE_API, {
            "client_id": APP_KEY, "response_type": "code", "redirect_url": "/test",
            "timestamp": ts, "rsi": self.token}, self.token, ts)
        url = str(_payload(auth).get("redirect_url") or "")
        at = url.find("code=")
        if at < 0:
            self.last_error = _classify(str(auth.get("code") or ""), _srvrt(auth), auth)
            return False
        code32 = url[at + 5:at + 37]
        tok = self._post(WEB_TOKEN_API, {
            "grant_type": "authorization_code", "sign": c(APP_KEY + str(ts)),
            "client_secret": APP_SECRET, "state": "464606a4-184c-4beb-b442-2ab7761d0796",
            "key_code": self.key_code, "client_id": APP_KEY, "timestamp": ts,
            "code": code32}, ts, wrap=False)
        biz = _payload(tok)
        self.access_token = str(biz.get("access_token") or "")
        life = int(biz.get("expiresIn") or 1800)
        self.bearer_deadline = time.time() + max(60, life - BEARER_LIFE_SAFETY_S)
        if not self.access_token:
            self.last_error = _classify(str(tok.get("code") or ""), _srvrt(tok), tok)
            return False
        self.last_error = ""
        self.save()
        return True

    def login(self, force: bool = False) -> "WebChannel":
        # 已登录会话优先续 bearer，不受当日登录额度冷却影响
        if not force and self.token and self.expires_at > time.time() + 86400 and self.ensure_bearer():
            return self
        if time.time() < self.cooldown_until:
            raise SgccError("网页通道今日登录额度已用完（RK001），请明日再试", "rate_limited")
        try:
            self._attempt_login()
        except SgccError as err:
            if err.status == "rate_limited":
                now = datetime.now(CHINA)
                self.cooldown_until = now.replace(hour=23, minute=59, second=59).timestamp()
                self.save()
            raise
        self.ensure_bearer()
        return self

    def call(self, api: str, payload: Any) -> dict[str, Any]:
        if not self.ensure_bearer():
            self.login(force=True)
        plain = self._post(api, payload)
        code = str(plain.get("code") or "")
        text = str(_srvrt(plain).get("resultMessage") or plain.get("message") or "")
        if code in ("-200", "-201") or "登录状态已失效" in text:
            self.login(force=True)
            plain = self._post(api, payload)
        if str(plain.get("code") or "") not in ("1", "0000", "000000"):
            raise SgccError(
                str(_srvrt(plain).get("resultMessage") or plain.get("message") or "网页通道取数失败")[:100],
                "web_failed",
            )
        return plain

    def meters(self) -> list[Meter]:
        user_id = str(self.user_info.get("userId") or "")
        plain = self.call(METER_API, {
            "serviceCode": "01010049", "source": "0902", "target": "-1",
            "channelCode": "09", "channelNo": "09", "uscInfo": CONFIGURATION["uscInfo"],
            "quInfo": {"userId": user_id}, "token": self.token,
        })
        rows = ((plain.get("data") or {}).get("bizrt") or {}).get("powerUserList") or []
        out: list[Meter] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            row.setdefault("consNo_dst", row.get("consNo") or row.get("consNoSrc") or "")
            m = Meter.from_api(row)
            if m.cons_no or m.cons_no_src:
                out.append(m)
        return out

    def _account_fields(self, meter: Meter) -> dict[str, Any]:
        return {
            "userId": str(self.user_info.get("userId") or ""),
            "consNo": meter.cons_no_src or meter.cons_no,
            "orgNo": meter.org_no, "proCode": meter.pro_no or meter.elec_type,
        }

    def daily(self, meter: Meter, start: str, end: str, year: int) -> dict[str, Any]:
        """日电量 c24/f01：params3.data 必须带 consType，否则接口返回空 data。"""
        cfg = CONFIGURATION["day"]
        target = meter.pro_no or ""
        return self.call(DAILY_API, {
            "params1": {
                "serviceCode": "BCP_000026", "source": "SGAPP", "target": CONFIGURATION["target"],
                "uscInfo": CONFIGURATION["uscInfo"],
                "quInfo": {"userId": str(self.user_info.get("userId") or "")},
                "token": self.token,
            },
            "params3": {
                "data": {
                    **self._account_fields(meter),
                    "consType": meter.cons_type,
                    "acctId": str(self.user_info.get("userId") or ""),
                    "startTime": start, "endTime": end,
                    "queryYear": year, "serialNo": "", "srvCode": "",
                    "userName": str(self.user_info.get("loginAccount")
                                    or self.user_info.get("nickname") or ""),
                    "funcCode": cfg["funcCode"], "channelCode": cfg["channelCode"],
                    "clearCache": cfg["clearCache"], "promotCode": cfg["promotCode"],
                    "promotType": cfg["promotType"],
                },
                "serviceCode": cfg["serviceCode"], "source": cfg["source"], "target": target,
            },
            "params4": "010103",
        })

    def monthly(self, meter: Meter, year: int) -> dict[str, Any]:
        return self.call(MONTHLY_API, {
            "data": {
                **self._account_fields(meter),
                "channelCode": "0902", "clearCache": "11",
                "accessToken": meter.cons_type,
                "funcCode": "ALIPAY_01", "promotCode": "1", "promotType": "1",
                "serialNo": "", "srvCode": "", "userName": "",
                "provinceCode": meter.pro_no or meter.elec_type,
                "userAccountId": str(self.user_info.get("userId") or ""),
                "queryYear": year,
            },
            "serviceCode": "BCP_000026", "source": "web", "target": meter.pro_no,
        })


def parse_web_daily_rows(plain: dict[str, Any] | None) -> list[dict[str, Any]]:
    """解析 c24/f01 的 sevenEleList（day 可能是 YYYYMMDD 或 YYYY-MM-DD）。"""
    rows = ((plain or {}).get("data") or {}).get("sevenEleList") or []
    out: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        day = str(row.get("day") or "").replace("-", "")
        if len(day) != 8:
            continue
        def num(key: str) -> float | None:
            v = row.get(key)
            if v in (None, "", "-"):
                return None
            try:
                return round(float(v), 2)
            except (TypeError, ValueError):
                return None
        usage = num("dayElePq")
        if usage is None:
            continue
        out.append({
            "date": f"{day[:4]}-{day[4:6]}-{day[6:8]}",
            "usage": usage,
            "peak": num("thisPPq"), "valley": num("thisVPq"),
            "flat": num("thisNPq"), "sharp": num("thisTPq"),
        })
    return out


def parse_web_monthly_rows(plain: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    """解析 c01/f02 的 mothEleList → {'YYYY-MM': {usage, cost}}。"""
    out: dict[str, dict[str, Any]] = {}
    for it in ((plain or {}).get("data") or {}).get("mothEleList") or []:
        if not isinstance(it, dict):
            continue
        ym = str(it.get("month") or "")
        if len(ym) != 6 or not ym.isdigit():
            continue
        def num(key: str) -> float | None:
            v = it.get(key)
            if v in (None, "", "-"):
                return None
            try:
                return round(float(v), 2)
            except (TypeError, ValueError):
                return None
        usage = num("monthPq")
        if usage is None:
            usage = num("monthEleNum")
        cost = num("monthAmt")
        if cost is None:
            cost = num("monthEleCost")
        out[f"{ym[:4]}-{ym[4:]}"] = {"usage": usage, "cost": cost}
    return out
