"""网上国网 App 通道：纯 HTTP 登录与取数，无浏览器、无验证码、无第三方依赖。

移植自 tiejiang29/state_grid（MIT，取数与解析逻辑沿用 bilezhou/state_grid，MIT），
仅保留本项目需要的登录、设备令牌、日/月电量与余额接口，并把 HA 的异步会话换成了
标准库 urllib。仅供查询本人已绑定的户号：

    网关 https://csc-service.sgcc.com.cn:28630
    登录 emss-uia-center-front/member/c2/f01     令牌约 15 天（1296000s）
    新设备短信 emss-uia-center-front/member/c1/f01
    日电量 emss-bia-bill-front/member/c11/f01    七天内/任意日期窗口，dayElePq 等
    月电量 emss-bia-bill-front/member/c51/f04    ym / monthPq / monthAmt
    余额   emss-bia-balance-front/member/c16/f01
"""
from __future__ import annotations

import base64
import hashlib
import json
import random
import secrets
import string
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

from .aes import aes_ecb_encrypt
from .crypt import AA, BB, SM4_DECRYPT, SM4_ENCRYPT, m_hash, m_kdf

APP_BASE_URL = "https://csc-service.sgcc.com.cn:28630"
LOGIN_PATH = "emss-uia-center-front/member/c2/f01"
DEVICE_SMS_PATH = "emss-uia-center-front/member/c1/f01"
DAILY_PATH = "emss-bia-bill-front/member/c11/f01"
MONTHLY_PATH = "emss-bia-bill-front/member/c51/f04"
BALANCE_PATH = "emss-bia-balance-front/member/c16/f01"

SERVER_PUBLIC_KEY_HEX = (
    "0409C10D38CF7B4E28097EAAA519E3157C9B4E72194CD13BD11932CE40ED5624A"
    "FEFF27F78893E4C4FC2029DA147AB6CEAE0CDC8E3A547EFCDC5AB91757FE1CA60"
)
CLIENT_PRIVATE_KEY_HEX = "50C4AF48DF75808050729977AA6BC127DC21A404755C660B94222F9D50FA4A75"
CHECK_CODE_AES_KEY = b"LNPO+ISJ+QeqNemFK+3OMUdexSn2i6pB"
APP_VERSION = "3.2.3"
TOKEN_LIFE_SAFETY_S = 86400
TOKEN_CACHE_MS = 14_400_000
CHINA = timezone(timedelta(hours=8))
RATE_LIMIT_CODES = {"11401", "RK001"}
CAPTCHA_CODES = {"RK007", "RK008", "RK1003"}
SESSION_DEAD_CODES = {"-200", "-201"}


class SgccError(RuntimeError):
    """带可读分类的国网 App 通道异常。"""

    def __init__(self, message: str, status: str = "unknown") -> None:
        super().__init__(message)
        self.status = status


# ────────────────────────────── 国密信封 ──────────────────────────────
def compact_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _sm4_key_bytes(key_text: str) -> bytes:
    return key_text[:16].encode("ascii")


def sm4_encrypt_hex(plain: str | bytes, key_text: str) -> str:
    raw = plain.encode("utf-8") if isinstance(plain, str) else plain
    c = AA(mode=SM4_ENCRYPT)
    c.set_key(_sm4_key_bytes(key_text), SM4_ENCRYPT)
    return c.crypt_ecb(raw).hex().upper()


def sm4_decrypt_hex(cipher_hex: str, key_text: str) -> bytes:
    c = AA(mode=SM4_DECRYPT)
    c.set_key(_sm4_key_bytes(key_text), SM4_DECRYPT)
    return c.crypt_ecb(bytes.fromhex(cipher_hex))


def sm2_wrap(key_text: str, public_key_hex: str) -> str:
    c = BB(public_key=public_key_hex[2:] if public_key_hex.startswith("04") else public_key_hex,
           mode=1)
    return "04" + c.encrypt(key_text.encode("ascii")).hex().lower()


_DERIVED_PUBLIC: str | None = None


def _derive_public(private_hex: str) -> str:
    global _DERIVED_PUBLIC
    if _DERIVED_PUBLIC:
        return _DERIVED_PUBLIC
    probe = BB(public_key="0" * 128, mode=1)
    _DERIVED_PUBLIC = probe._kg(int(private_hex, 16), probe.ecc_table["g"])
    return _DERIVED_PUBLIC


def sm2_unwrap(wrapped_hex: str, private_hex: str) -> str:
    """解响应 respKey（C1‖C3‖C2，KDF 长度按字节，C3=SM3(x2‖明文‖y2)）。"""
    wire = wrapped_hex[2:] if wrapped_hex.lower().startswith("04") else wrapped_hex
    c = BB(public_key=_derive_public(private_hex), mode=1)
    para = c.para_len
    c1, c3, c2 = wire[:2 * para], wire[2 * para:2 * para + 64], wire[2 * para + 64:]
    shared = c._kg(int(private_hex, 16), c1)
    stream = m_kdf(shared.encode("utf-8"), len(c2) // 2)
    plain_hex = ("%0" + str(len(c2)) + "x") % (int(c2, 16) ^ int(stream, 16))
    x2, y2 = shared[:para], shared[para:2 * para]
    if m_hash([b for b in bytes.fromhex(x2 + plain_hex + y2)]).lower() != c3.lower():
        raise ValueError("SM2 解密校验失败")
    return bytes.fromhex(plain_hex).decode("ascii")


def build_envelope(payload: Any) -> dict[str, str]:
    key_text = uuid4().hex
    ts = str(int(time.time() * 1000))
    data = sm4_encrypt_hex(compact_json(payload), key_text)
    skey = sm2_wrap(key_text, SERVER_PUBLIC_KEY_HEX)
    return {"data": data, "sign": m_hash(list((skey + data + ts).encode())).lower(),
            "skey": skey, "timestamp": ts}


def parse_envelope(outer: dict[str, Any]) -> Any:
    key_text = sm2_unwrap(str(outer["respKey"]), CLIENT_PRIVATE_KEY_HEX)
    return json.loads(sm4_decrypt_hex(str(outer["encryptData"]), key_text).decode("utf-8"))


# ────────────────────────────── 请求体 ──────────────────────────────
def _java_string_hash(value: str) -> int:
    out = 0
    for ch in value:
        out = (31 * out + ord(ch)) & 0xFFFFFFFF
    return out


def _java_map_order(value: Any) -> Any:
    if isinstance(value, dict):
        buckets: dict[int, list[str]] = {}
        for key in value:
            h = _java_string_hash(str(key))
            h ^= h >> 16
            buckets.setdefault(h & 15, []).append(str(key))
        return {k: _java_map_order(value[k])
                for b in sorted(buckets) for k in buckets[b]}
    if isinstance(value, list):
        return [_java_map_order(v) for v in value]
    return value


def login_md5(params: dict[str, Any]) -> str:
    material = "".join(k + json.dumps(_java_map_order(params[k]), ensure_ascii=False,
                                     separators=(",", ":")) for k in sorted(params))
    return hashlib.md5(material.encode("utf-8")).hexdigest()


def check_code(account: str, ts_ms: int) -> str:
    """24 位随机数 + AES-256/ECB(account+毫秒时间戳) 的 hex。"""
    cipher = aes_ecb_encrypt(CHECK_CODE_AES_KEY, f"{account}{ts_ms}".encode("utf-8"))
    return f"{secrets.randbits(63):024d}" + cipher.hex()


@dataclass
class Meter:
    account_id: str
    cons_no: str
    cons_no_src: str
    pro_no: str
    org_no: str
    elec_type: str
    cons_name: str = ""
    elec_addr: str = ""
    org_name: str = ""
    is_default: bool = False

    @property
    def cons_type(self) -> str:
        if self.elec_type == "04" or (self.elec_type == "02" and self.pro_no == "11102"):
            return "02"
        return "01"

    @classmethod
    def from_api(cls, v: dict[str, Any]) -> "Meter":
        def first(*keys: str, default: str = "") -> str:
            for k in keys:
                if v.get(k) not in (None, ""):
                    return str(v[k])
            return default

        def display(*keys: str) -> str:
            for k in keys:
                val = first(k)
                if val and not val.startswith("99:"):
                    return val
            return ""

        cons = first("powerUserNo", "consNo")
        return cls(account_id=first("id", "userId", default=cons),
                   cons_no=cons,
                   cons_no_src=first("powerUserNo_dst", "consNo_dst", default=cons),
                   pro_no=first("proNo", "provinceId"),
                   org_no=first("orgNo"),
                   elec_type=first("elecType", "constType", default="01"),
                   cons_name=display("consName_dst", "consName"),
                   elec_addr=display("elecAddr_dst", "elecAddr"),
                   org_name=first("orgName"),
                   is_default=str(v.get("isDefault") or "") == "1")


def _daily_payload(a: Meter, start: date, end: date) -> dict[str, Any]:
    return {"serviceCode": "BCP_000026", "source": "app", "target": a.pro_no,
            "data": {"acctId": "acctid01", "channelCode": "SGAPP",
                     "consNo": a.cons_no_src, "consNosrc": a.cons_no_src,
                     "endTime": end.isoformat(), "consType": a.cons_type,
                     "funcCode": "ALIPAY_01", "orgNo": a.org_no, "proCode": a.pro_no,
                     "promotCode": "1", "promotType": "1", "serialNo": "", "srvCode": "",
                     "startTime": start.isoformat(), "userName": "acctid01"}}


def _monthly_payload(a: Meter, year: int) -> dict[str, Any]:
    return {"serviceCode": "BCP_000026", "source": "app", "target": a.pro_no,
            "data": {"year": year, "consNo": a.cons_no_src, "provinceCode": a.pro_no,
                     "startYm": "%d01" % year, "endYm": "%d12" % year,
                     "funcCode": "ALIPAY_01"}}


def _balance_payload(a: Meter, user_id: str) -> dict[str, Any]:
    return {"serviceCode": "0101143", "source": "app", "target": a.pro_no,
            "data": {"srvCode": "", "serialNo": "", "channelCode": "0902",
                     "funcCode": "A1007200", "acctId": user_id, "userName": "acctid01",
                     "promotType": "1", "promotCode": "1", "userAccountId": user_id,
                     "list": [{"consNoSrc": a.cons_no_src, "proCode": a.pro_no,
                               "sceneType": a.elec_type, "consNo": a.cons_no,
                               "orgNo": a.org_no}]}}


def _login_payload(account: str, password_md5: str, model: str,
                   release: str, code: str = "", code_key: str = "") -> dict[str, Any]:
    ts = int(time.time() * 1000)
    push = "000000,000000"
    return {
        "quInfo": {"code": code, "codeKey": code_key, "account": account,
                   "password": password_md5,
                   "optSys": "Android", "pushId": push,
                   "addressCity": "", "addressProvince": "", "addressRegion": ""},
        "uscInfo": {"isEncrypt": "false", "devciceIp": "127.0.0.1", "devciceId": "000000",
                    "tenant": "state_grid", "member": "2202",
                    "optSys": f"Android {release}", "operatorType": "",
                    "devciceName": model, "pushId": push},
        "checkCode": check_code(account, ts),
        "avalonValidCode": "",
    }


def _device_sms_payload(account: str, model: str, release: str) -> dict[str, Any]:
    return {
        "uscInfo": {"tenant": "state_grid", "member": "2202",
                    "devciceId": "000000", "devciceName": model, "devciceIp": "127.0.0.1"},
        "quInfo": {"voiceCodeFlag": False, "account": account, "sendType": 0,
                   "businessType": "logindevice"},
    }


class SgccAppClient:
    """维护一份持久化的合成设备画像与 15 天登录态；过期自动静默重登。"""

    def __init__(self, account: str, password_md5: str, state_path: str,
                 on_log: Any = None) -> None:
        self.account = str(account or "").strip()
        self.password_md5 = str(password_md5 or "").strip().lower()
        self.state_path = state_path
        self.on_log = on_log
        self.doc: dict[str, Any] = {}
        self.token = ""
        self.user_id = ""
        self.province = ""
        self.meters: list[Meter] = []
        self.raw_meters: list[dict[str, Any]] = []
        self.expires_at = 0
        self.needs_device_sms = False
        self.code_key = ""
        self._load()

    def _log(self, message: str, level: str = "WARN") -> None:
        if self.on_log:
            try:
                self.on_log(level, message)
            except Exception:
                pass

    def _load(self) -> None:
        try:
            with open(self.state_path, "r", encoding="utf-8") as fh:
                self.doc = json.load(fh)
            if not isinstance(self.doc, dict):
                self.doc = {}
        except (OSError, json.JSONDecodeError):
            self.doc = {}
        if not self.doc.get("seed_b64"):
            now = int(time.time() * 1000)
            self.doc = {
                "seed_b64": base64.b64encode(secrets.token_bytes(32)).decode("ascii"),
                "boot_epoch_ms": now - random.randrange(86_400_000 * 13),
            }
            self._save()

    def _save(self) -> None:
        import os
        os.makedirs(os.path.dirname(os.path.abspath(self.state_path)), exist_ok=True)
        tmp = self.state_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self.doc, fh, ensure_ascii=False)
        os.replace(tmp, self.state_path)
        try:
            os.chmod(self.state_path, 0o600)
        except OSError:
            pass

    def _profile(self):
        from .turing.feature_profile import StableProfile
        return StableProfile(base64.b64decode(self.doc["seed_b64"]),
                             boot_epoch_ms=int(self.doc.get("boot_epoch_ms") or 0))

    @property
    def app_guid(self) -> str:
        guid = self.doc.get("app_guid")
        if guid:
            return str(guid)
        alpha = string.ascii_letters + string.digits
        guid = "".join(alpha[v % len(alpha)] for v in self._profile().bytes("app-guid", 60))
        self.doc["app_guid"] = guid
        self._save()
        return guid

    @property
    def identity(self) -> tuple[str, str]:
        idn = self._profile().identity()
        return str(idn.model), str(idn.release)

    def _device_token(self) -> tuple[str, str]:
        from .turing.device_token import generate_device_token
        cached, stamp = str(self.doc.get("token") or ""), int(self.doc.get("token_ms") or 0)
        if cached and 0 <= int(time.time() * 1000) - stamp <= TOKEN_CACHE_MS:
            return cached, str(stamp)[:10]
        gen = generate_device_token(self._profile())
        self.doc.update({"token": gen.token, "token_ms": gen.timestamp_ms})
        self._save()
        return gen.token, gen.token_time

    def _post(self, path: str, payload: Any, *, token: str, token_time: str,
              model: str, release: str, login_params=None,
              session_token: str | None = None) -> dict[str, Any] | None:
        now = datetime.now(CHINA)
        headers = {
            "Content-Type": "application/json; charset=UTF-8",
            "timeStamp": (now.strftime("%Y%m%d%H%M%S") if login_params is not None
                          else now.strftime("%Y%m%d%H%M%S%f")[:17]
                          + "".join(str(random.randrange(10)) for _ in range(6))),
            "t": session_token if session_token is not None else "",
            "userid": self.user_id if session_token is not None else "0",
            "AppGuid": self.app_guid,
            "AppGuidNew": "".join(random.choice(string.ascii_letters + string.digits)
                                  for _ in range(40)) + now.strftime("%Y%m%d%H%M%S%f")[:17]
            + str(random.randrange(100, 1000)),
            "security": "android", "appcode": "WSGW-SG1001-APP", "datacenter": "99",
            "AccessMethod": "App", "deviceTokenTX": token, "deviceTokenTXTime": token_time,
            "province": self.province if session_token is not None else "",
            "version": APP_VERSION, "wsgwType": "android", "ip": "127.0.0.1", "os": "android",
            "User-Agent": "okhttp/3.14.9",
        }
        if login_params is not None:
            headers["md5"] = login_md5(login_params)
        body = json.dumps(build_envelope(payload), ensure_ascii=False,
                          separators=(",", ":")).encode("utf-8")
        req = urllib.request.Request(f"{APP_BASE_URL}/{path}", data=body,
                                     headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=25) as resp:
                outer = json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, OSError, ValueError, json.JSONDecodeError) as exc:
            self._log(f"App 通道 {path} 请求失败：{type(exc).__name__} {str(exc)[:80]}")
            return None
        if not isinstance(outer, dict) or "respKey" not in outer:
            self._log(f"App 通道 {path} 返回不是加密信封：{str(outer)[:100]}")
            return None
        try:
            return parse_envelope(outer)
        except Exception as exc:
            self._log(f"App 通道 {path} 响应解不开：{type(exc).__name__} {str(exc)[:80]}")
            return None

    def load_session(self) -> bool:
        s = self.doc.get("session") or {}
        self.token, self.user_id = str(s.get("token") or ""), str(s.get("user_id") or "")
        self.province = str(s.get("province") or "")
        self.raw_meters = [v for v in (s.get("accounts") or []) if isinstance(v, dict)]
        self.meters = [Meter.from_api(v) for v in self.raw_meters]
        if not self.token:
            return False
        left = int(s.get("expires_at") or 0) - time.time()
        if left > TOKEN_LIFE_SAFETY_S:
            return True
        self._log(f"App 会话剩余 {max(left, 0) / 86400.0:.2f} 天，本轮重新登录")
        return False

    def _save_session(self) -> None:
        self.doc["session"] = {
            "token": self.token, "user_id": self.user_id, "province": self.province,
            "expires_at": self.expires_at, "accounts": self.raw_meters,
        }
        self._save()

    def _classify_login_error(self, plain: dict[str, Any] | None) -> tuple[str, str]:
        if plain is None:
            return "cannot_connect", "无法连接国网网关，请稍后重试"
        data = plain.get("data") or {}
        srv = data.get("srvrt") or {}
        code = str(plain.get("code") or "")
        result_code = str(srv.get("resultCode") or "")
        text = str(srv.get("resultMessage") or plain.get("message") or "")
        if code in RATE_LIMIT_CODES or "RK001" in text or "日额度" in text:
            return "rate_limited", "今日登录额度已达上限（RK001），请明日再试"
        if result_code == "4006" or "新设备" in text:
            self.needs_device_sms = True
            return "new_device", "需要一次新设备短信验证，请点击下方「发送短信」并输入验证码"
        if "验证码" in text:
            return "invalid_code", "短信验证码错误或已过期，请重新获取"
        if code in CAPTCHA_CODES:
            return "captcha_required", "账号触发图形验证码风控，正在自动切换网页通道"
        if "密码" in text or "账号" in text or result_code in ("0100", "0101"):
            return "invalid_auth", "手机号或密码不正确"
        return "unknown", text[:100] or f"登录失败（code={code}）"

    def login(self, force: bool = False, code: str = "", code_key: str = "") -> None:
        self.needs_device_sms = False
        if not force and not code and self.load_session():
            return
        if not self.account or len(self.password_md5) != 32:
            raise SgccError("请先配置网上国网手机号与密码", "invalid_auth")
        model, release = self.identity
        token, token_time = self._device_token()
        params = _login_payload(self.account, self.password_md5, model, release,
                                code=code, code_key=code_key)
        plain = self._post(LOGIN_PATH, params, token=token, token_time=token_time,
                           model=model, release=release, login_params=params)
        biz = ((plain or {}).get("data") or {}).get("bizrt") or {}
        ui = biz.get("userInfo") or {}
        if isinstance(ui, list):
            ui = ui[0] if ui else {}
        if not biz.get("token"):
            status, message = self._classify_login_error(plain)
            self._log(f"App 登录未完成：{status} / {message[:60]}")
            raise SgccError(message, status)
        self.token = str(biz["token"])
        self.user_id = str(ui.get("userId") or "")
        self.province = str(ui.get("addressProvince") or "")
        life = int(biz.get("tokenExpireTime") or 1296000)
        self.expires_at = int(time.time()) + life
        self.raw_meters = ui.get("powerUserList") or []
        self.meters = [Meter.from_api(v) for v in self.raw_meters if isinstance(v, dict)]
        self.code_key = ""
        self._save_session()
        self._log(f"App 登录成功，令牌有效期 {life // 86400} 天，电表 {len(self.meters)} 块", "INFO")

    def send_device_sms(self) -> str:
        model, release = self.identity
        token, token_time = self._device_token()
        plain = self._post(DEVICE_SMS_PATH,
                           _device_sms_payload(self.account, model, release),
                           token=token, token_time=token_time,
                           model=model, release=release)
        data = (plain or {}).get("data") or {}
        biz = data.get("bizrt") or {}
        key = str(biz.get("codeKey") or "") if isinstance(biz, dict) else ""
        if key:
            self.code_key = key
        else:
            srv = data.get("srvrt") or {}
            raise SgccError(str(srv.get("resultMessage") or "新设备短信发送失败")[:100], "sms_failed")
        return key

    @staticmethod
    def _session_rejected(plain: Any) -> bool:
        if not isinstance(plain, dict):
            return False
        code = str(plain.get("code") or "")
        srv = ((plain.get("data") or {}).get("srvrt") or {})
        text = str(srv.get("resultMessage") or plain.get("message") or "")
        return code in SESSION_DEAD_CODES or "登录状态已失效" in text

    def _authed(self, path: str, payload: Any) -> dict[str, Any] | None:
        if not self.token:
            self.login()
        model, release = self.identity
        token, token_time = self._device_token()
        plain = self._post(path, payload, token=token, token_time=token_time,
                           model=model, release=release, session_token=self.token)
        if self._session_rejected(plain):
            self.doc.pop("session", None)
            self._save()
            self.token = self.user_id = self.province = ""
            self.meters = []
            self.raw_meters = []
            self.login(force=True)
            model, release = self.identity
            token, token_time = self._device_token()
            return self._post(path, payload, token=token, token_time=token_time,
                              model=model, release=release, session_token=self.token)
        return plain

    def daily(self, meter: Meter, start: date, end: date) -> dict[str, Any] | None:
        return self._authed(DAILY_PATH, _daily_payload(meter, start, end))

    def monthly(self, meter: Meter, year: int) -> dict[str, Any] | None:
        return self._authed(MONTHLY_PATH, _monthly_payload(meter, year))

    def balance(self, meter: Meter) -> dict[str, Any] | None:
        return self._authed(BALANCE_PATH, _balance_payload(meter, self.user_id))


def parse_daily_rows(plain: dict[str, Any] | None) -> list[dict[str, Any]]:
    """解析 c11/f01 的 sevenEleList → [{date, usage, peak, valley, flat, sharp}]。"""
    rows = ((plain or {}).get("data") or {}).get("sevenEleList") or []
    out: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        day = str(row.get("day") or "").replace("-", "")
        if len(day) != 8:
            continue
        try:
            dt = datetime.strptime(day, "%Y%m%d").date()
        except ValueError:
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
            "date": dt.isoformat(),
            "usage": usage,
            "peak": num("thisPPq"), "valley": num("thisVPq"),
            "flat": num("thisNPq"), "sharp": num("thisTPq"),
        })
    return out


def parse_monthly_rows(plain: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    """解析 c51/f04 的 list → {'YYYY-MM': {usage, cost}}。"""
    out: dict[str, dict[str, Any]] = {}
    for it in ((plain or {}).get("data") or {}).get("list") or []:
        if not isinstance(it, dict):
            continue
        ym = str(it.get("ym") or "")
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
