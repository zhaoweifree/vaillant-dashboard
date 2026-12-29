"""成都燃气微网厅（m.cdgas.com）纯标准库客户端。

参考社区逆向协议：RSA-1024 + AES-128-ECB 会话握手，手机号/密码登录，
读取远传表累计读数、月度账单、阶梯单价与欠费。仅用于查询本人已绑定户号。
"""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
import shutil
import string
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from cdgas.crypto import (
    aes_decrypt,
    aes_encrypt,
    der_spki,
    generate_rsa_key,
    parse_public_der,
    rsa_decrypt_pkcs1v15,
    rsa_encrypt_pkcs1v15,
)

ORIGIN = "https://m.cdgas.com"
WEB_ENTRY_URL = f"{ORIGIN}/page/index.html?state=1"
MOBILE_USER_AGENT = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 18_5 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.5 Mobile/15E148 Safari/604.1"
)
TIMEOUT = 25
HISTORY_PAGE_SIZE = 50


class CdgasError(Exception):
    def __init__(self, message: str, status: str = "api") -> None:
        super().__init__(message)
        self.status = status


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _unb64(value: str) -> bytes:
    return base64.b64decode(value)


def _http_request(
    url: str, headers: dict[str, str], body: bytes | None = None
) -> tuple[int, bytes]:
    """发送请求并返回 (HTTP 状态码, 响应体)。

    微网厅 WAF 会按 TLS 客户端指纹拒绝 Python urllib 的请求（统一回 400 参数错误），
    因此优先调用系统 curl（OpenSSL 指纹可被服务端接受），不可用时回退标准库。
    """
    curl = shutil.which("curl")
    if curl:
        cmd = [
            curl, "-s", "-S", "--max-time", str(TIMEOUT),
            "-w", "\n__CDGAS_STATUS__%{http_code}",
        ]
        for key, value in headers.items():
            cmd.extend(["-H", f"{key}: {value}"])
        if body is not None:
            cmd.extend(["--data-binary", "@-"])
        cmd.append(url)
        try:
            proc = subprocess.run(
                cmd, input=body or b"", capture_output=True, timeout=TIMEOUT + 5
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise CdgasError(f"连接微网厅失败：{error}", "network") from None
        raw = proc.stdout
        marker = b"\n__CDGAS_STATUS__"
        if marker not in raw:
            raise CdgasError("微网厅响应格式异常", "network")
        payload, status_text = raw.rsplit(marker, 1)
        try:
            status = int(status_text.strip())
        except ValueError:
            raise CdgasError("微网厅状态码异常", "network") from None
        if proc.returncode != 0:
            detail = proc.stderr.decode("utf-8", "replace").strip()[:120]
            raise CdgasError(f"连接微网厅失败：{detail or 'curl error'}", "network")
        return status, payload
    method = "POST" if body is not None else "GET"
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with _OPENER.open(req, timeout=TIMEOUT) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        raise CdgasError(f"连接微网厅失败：{error}", "network") from None


class CdgasClient:
    """会话复用 + 失效自动重登；状态按手机号隔离缓存到本地 data 目录。"""

    def __init__(
        self,
        data_dir: str | Path,
        mobile: str,
        password: str,
        account: str = "",
    ) -> None:
        self.data_dir = Path(data_dir)
        self.mobile = str(mobile or "").strip()
        self.password = str(password or "")
        self.account = str(account or "").strip()
        self._lock = threading.RLock()
        digest = hashlib.sha256(self.mobile.encode("utf-8")).hexdigest()[:12]
        self._state_path = self.data_dir / f"cdgas_state_{digest}.json"
        self._private: dict[str, int] | None = None
        self._public: tuple[int, int] | None = None
        self._aes_key = b""
        self._secret = ""
        self._token = ""
        self._domain = ""
        self._card = ""
        self._baseline: dict[str, Any] = {}
        self._load_state()

    def _load_state(self) -> None:
        try:
            state = json.loads(self._state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if state.get("mobile") != self.mobile:
            return
        private = state.get("private")
        if isinstance(private, dict) and all(isinstance(private.get(k), int) for k in ("n", "e", "d")):
            self._private = private
        public = state.get("public")
        if isinstance(public, list) and len(public) == 2 and all(isinstance(v, int) for v in public):
            self._public = (public[0], public[1])
        try:
            self._aes_key = _unb64(state.get("aesKey", ""))
        except (ValueError, TypeError):
            self._aes_key = b""
        self._secret = str(state.get("secret") or "")
        self._token = str(state.get("token") or "")
        self._domain = str(state.get("domain") or "")
        self._card = str(state.get("card") or "")
        for field in ("meterReading", "meterDate", "meterReadAt", "meterTs"):
            if field in state:
                self._baseline[field] = state[field]

    def _save_state(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        state = {
            "mobile": self.mobile,
            "private": self._private,
            "public": list(self._public) if self._public else None,
            "aesKey": _b64(self._aes_key),
            "secret": self._secret,
            "token": self._token,
            "domain": self._domain,
            "card": self._card,
            "ts": int(time.time()),
            **self._baseline,
        }
        try:
            self._state_path.write_text(
                json.dumps(state, ensure_ascii=False), encoding="utf-8"
            )
            self._state_path.chmod(0o600)
        except OSError:
            pass

    def _reset_session(self) -> None:
        self._private = None
        self._public = None
        self._aes_key = b""
        self._secret = ""
        self._token = ""
        self._domain = ""
        self._save_state()

    def _request(self, path: str, payload: dict[str, Any] | None = None) -> Any:
        headers = {
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": MOBILE_USER_AGENT,
            "part": "WECHAT",
            "fromDomainId": self._domain,
            "secret": self._secret,
            "token": self._token,
            "busyToken": "",
            "openId": "",
            "formUrl": "",
            "Origin": ORIGIN,
            "Referer": WEB_ENTRY_URL,
        }
        body: bytes | None = None
        if payload is not None:
            plain = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            if self._public is not None:
                if len(self._aes_key) != 16:
                    raise CdgasError("会话 AES 密钥缺失", "expired")
                body = json.dumps(
                    {
                        "data": _b64(aes_encrypt(self._aes_key, plain)),
                        "key": _b64(rsa_encrypt_pkcs1v15(self._public, self._aes_key)),
                    },
                    separators=(",", ":"),
                ).encode("utf-8")
            else:
                body = plain
        status, raw = _http_request(f"{ORIGIN}/api{path}", headers, body)
        if status == 401:
            raise CdgasError(f"{path} 会话失效（401）", "expired") from None
        if status >= 400:
            raise CdgasError(f"{path} 请求失败（HTTP {status}）", "network")
        try:
            envelope = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise CdgasError(f"{path} 返回非 JSON 响应", "api") from None
        if not isinstance(envelope, dict):
            raise CdgasError(f"{path} 响应格式错误", "api")
        if envelope.get("key") and self._private is not None:
            try:
                aes_key = rsa_decrypt_pkcs1v15(self._private, _unb64(envelope["key"]))
                plain = aes_decrypt(aes_key, _unb64(envelope["data"]))
                envelope = json.loads(plain.decode("utf-8"))
            except (ValueError, TypeError, KeyError, UnicodeDecodeError) as error:
                raise CdgasError(f"{path} 响应解密失败：{error}", "api") from None
        if envelope.get("success") is True:
            return envelope.get("obj")
        code = str(envelope.get("code") or "")
        message = str(envelope.get("msg") or "")
        if self._token and (
            code in ("110", "120", "401") or (path == "/my/getUserInfo" and code == "999")
        ):
            raise CdgasError(f"{path} 会话已过期（{code}）", "expired")
        if path == "/login/doLoginByPwd":
            if any(
                reason in message for reason in ("密码错误", "密码不正确", "密码有误", "账号不存在", "用户不存在", "未注册")
            ):
                raise CdgasError("成都燃气微网厅账号或密码错误", "auth_failed")
            if code == "400" and ("参数错误" in message or not message):
                raise CdgasError("成都燃气微网厅手机号或登录密码错误", "auth_failed")
        raise CdgasError(f"{path} 拒绝请求（{code or 'unknown'}）：{message}", "api")

    def _login(self) -> None:
        if not self.mobile or not self.password:
            raise CdgasError("请先填写成都燃气微网厅手机号与密码", "auth_failed")
        status, _ = _http_request(
            WEB_ENTRY_URL,
            {
                "User-Agent": MOBILE_USER_AGENT,
                "Origin": ORIGIN,
                "Referer": WEB_ENTRY_URL,
            },
        )
        if status >= 400:
            raise CdgasError(f"微网厅入口返回 HTTP {status}", "network")
        self._private = generate_rsa_key()
        self._aes_key = "".join(
            secrets.choice(string.ascii_letters + string.digits) for _ in range(16)
        ).encode("ascii")
        self._public = None
        self._secret = ""
        self._token = ""
        self._domain = ""
        exchange = self._request(
            "/sec/serverKey", {"key": _b64(der_spki(self._private["n"], self._private["e"])), "data": ""}
        )
        try:
            self._public = parse_public_der(_unb64(exchange["data"]))
            self._secret = str(exchange["key"])
            if not self._secret:
                raise ValueError("Missing secret")
        except (AttributeError, KeyError, TypeError, ValueError) as error:
            raise CdgasError(f"微网厅密钥交换失败：{error}", "api") from None
        result = self._request(
            "/login/doLoginByPwd",
            {"mobile": self.mobile, "password": self.password, "wechatProId": ""},
        )
        token = str((result or {}).get("token") or "") if isinstance(result, dict) else ""
        if not token:
            raise CdgasError("微网厅登录未返回 token", "auth_failed")
        self._token = token
        self._domain = str((result or {}).get("domainId") or "")
        self._save_state()

    def _authenticated(self, operation):
        with self._lock:
            if not self._token or not self._public or not self._private:
                self._login()
            try:
                return operation()
            except CdgasError as error:
                if error.status != "expired":
                    raise
                self._login()
                return operation()

    def default_card(self) -> str:
        def operation() -> str:
            profile = self._request("/my/getUserInfo")
            card = (profile or {}).get("defaultCasCode")
            number = str(card.get("consNo") or "").strip() if isinstance(card, dict) else ""
            if not number:
                raise CdgasError("微网厅未设置默认燃气卡号", "no_card")
            if self.account and number != self.account:
                raise CdgasError(
                    f"默认燃气卡为 {number}，与配置的户号 {self.account} 不一致，请在微网厅切换默认卡",
                    "card_changed",
                )
            self._card = number
            self._save_state()
            return number

        return self._authenticated(operation)

    def discover_accounts(self) -> list[dict[str, Any]]:
        """登录后读取微网厅名下燃气卡并检测远传表可用性，供弹框勾选接入。"""
        def operation() -> list[dict[str, Any]]:
            profile = self._request("/my/getUserInfo") or {}
            card = profile.get("defaultCasCode") if isinstance(profile, dict) else None
            default = (
                str(card.get("consNo") or "").strip()
                if isinstance(card, dict)
                else str(card or "").strip()
            )
            candidates: dict[str, dict[str, Any]] = {}
            card_keys = ("consNo", "casCode", "cardNo", "gasCardNo", "userCode")

            def walk(node: Any) -> None:
                if isinstance(node, dict):
                    number = ""
                    for key in card_keys:
                        raw = node.get(key)
                        if isinstance(raw, str) and raw.strip().isdigit() and len(raw.strip()) >= 8:
                            number = raw.strip()
                            break
                    if number:
                        existing = candidates.get(number, {
                            "account": number, "name": "", "address": "", "isDefault": False,
                        })
                        for key in ("customerName", "userName", "name", "realName"):
                            value = node.get(key)
                            if isinstance(value, str) and value.strip() and not existing["name"]:
                                existing["name"] = value.strip()
                                break
                        for key in ("address", "userAddress", "gasAddress"):
                            value = node.get(key)
                            if isinstance(value, str) and value.strip() and not existing["address"]:
                                existing["address"] = value.strip()
                                break
                        candidates[number] = existing
                    for value in node.values():
                        walk(value)
                elif isinstance(node, list):
                    for item in node:
                        walk(item)

            walk(profile)
            if default and default not in candidates:
                candidates[default] = {
                    "account": default, "name": "", "address": "", "isDefault": True,
                }
            if default:
                candidates[default]["isDefault"] = True
            result: list[dict[str, Any]] = []
            for item in candidates.values():
                try:
                    reading = self._request("/readMeter/flowData", {"consNo": item["account"]})
                    item["hasMeter"] = isinstance(reading, dict) and reading.get("readNum") not in (None, "")
                except CdgasError:
                    item["hasMeter"] = False
                result.append(item)
            result.sort(key=lambda x: (not x["isDefault"], not x["hasMeter"], x["account"]))
            return result

        return self._authenticated(operation)

    def get_steps(self) -> list[dict[str, Any]]:
        try:
            state = json.loads(self._state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        steps = state.get("steps")
        return steps if isinstance(steps, list) else []

    def save_steps(self, steps: list[dict[str, Any]]) -> None:
        self._baseline["steps"] = steps
        self._save_state()

    def get_baseline(self) -> tuple[float | None, str, str]:
        """读取上次已入库的远传表读数基线 (累计读数, 读数日期, 采集时间)。"""
        try:
            value = self._baseline.get("meterReading")
            volume = float(value) if value is not None else None
        except (TypeError, ValueError):
            volume = None
        return volume, str(self._baseline.get("meterDate") or ""), str(self._baseline.get("meterReadAt") or "")

    def set_baseline(self, volume: float, date_text: str, read_at: str = "") -> None:
        self._baseline.update({
            "meterReading": float(volume),
            "meterDate": str(date_text),
            "meterReadAt": str(read_at),
            "meterTs": int(time.time()),
        })
        self._save_state()

    def meter_reading(self, card: str = "") -> dict[str, Any] | None:
        number = card or self.account or self._card
        if not number:
            return None
        try:
            result = self._authenticated(
                lambda: self._request("/readMeter/flowData", {"consNo": number})
            )
        except CdgasError:
            return None
        if not isinstance(result, dict):
            return None
        try:
            volume = float(result.get("readNum"))
        except (TypeError, ValueError):
            return None
        return {
            "volume": volume,
            "readAt": str(result.get("readTime") or ""),
        }

    def bills(self, card: str = "") -> list[dict[str, Any]]:
        number = card or self.account or self._card
        if not number:
            return []

        def fetch_page(page: int) -> dict[str, Any]:
            return self._request(
                "/micro/bill/feeRecord",
                {
                    "consNo": number,
                    "pageNo": page,
                    "pageSize": HISTORY_PAGE_SIZE,
                    "settleFlag": "",
                    "beginTime": "",
                    "endTime": "",
                    "feeType": 0,
                },
            )

        first = self._authenticated(lambda: fetch_page(1))
        try:
            page_count = max(1, int(first.get("pageCount") or 1))
            rows = list(first.get("result") or [])
            for page in range(2, page_count + 1):
                rows.extend(self._authenticated(lambda p=page: fetch_page(p)).get("result") or [])
        except (AttributeError, TypeError, ValueError):
            return []
        return [row for row in rows if isinstance(row, dict)]

    def arrearage(self, card: str = "") -> dict[str, Any]:
        number = card or self.account or self._card
        return self._authenticated(lambda: self._request("/micro/bill/arrearage", {"consNo": number})) or {}

    def step_fee_info(self) -> list[dict[str, Any]]:
        result = self._authenticated(lambda: self._request("/micro/bill/stepFeeInfo", {}))
        return result if isinstance(result, list) else []

    def snapshot(self) -> dict[str, Any]:
        card = self.default_card()
        return {
            "card": card,
            "meter": self.meter_reading(card),
            "bills": self.bills(card),
            "arrearage": self.arrearage(card),
            "steps": self.step_fee_info(),
        }
