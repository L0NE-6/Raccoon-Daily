#!/usr/bin/env python3
"""
🐻 小浣熊 登录工具（微信扫码登录）
------------------------------------------------------------
在电脑上生成登录二维码 → 用微信扫一扫 → 自动换取登录态（含续期凭据）。
这是官方客户端当前（v1.0.35）的登录方式；旧版网页授权保留为 --web 备选。

用法:
  python raccoon_login.py                 # 微信扫码登录（默认，推荐）
  python raccoon_login.py --png qr.png    # 扫码模式额外保存二维码图片
  python raccoon_login.py --note 主号     # 指定备注名
  python raccoon_login.py --no-verify     # 跳过登录后校验
  python raccoon_login.py --legacy-qr     # 旧版扫码流程（本地造 32 位 code）
  python raccoon_login.py --web           # 旧版网页授权（粘贴 office-raccoon:// 回调）
  python raccoon_login.py --auth-file [路径]  # 导入桌面客户端 auth.json
                                          # 默认自动探测 ~/.office-raccoon/agent/config/auth.json（新版）
                                          # 及 ~/.box-agent/config/auth.json（旧版）

输出（直接作为 RACCOON_TOKENS 的一行）:
  备注|token||office_identity  # auth.json 带组织身份且没有 refresh_token 时
  备注|token|refresh_token      # 上游下发 refresh_token 时（推荐）
  备注|token|refresh_token|office_identity  # 组织账号（组织身份来自 auth.json）
  备注|token                    # 上游没有下发 refresh_token 时

说明:
  · 扫码流程（v1.3.1 起）：向 IAM 申请一次性二维码
    `POST /api/iam/v1/auth/mp/qrcode` → 服务端下发 qrcode_code 与 scan_path →
    拼 `…/login/mp?code=…&appname=商汤小浣熊&source=platform` →
    每 2 秒轮询 `POST /api/iam/v1/auth/mp/qrcode/login` 直到 success。
  · 旧版扫码流程（本地生成 32 位 code → `/api/web/auth/v1/login_with_qrcode_code`）
    保留为 `--legacy-qr`，新接口不可用时也会自动回退。
  · 终端里显示二维码需要可选依赖 qrcode（`pip install qrcode`）；装不了可
    用 --png 保存图片、或改用 --web 旧流程。
  · 新版扫码换到的 IAM access_token 有效期约 30 天（JWT exp），不再下发
    refresh_token；旧账号带 refresh_token 的仍会自动续期。

依赖：requests（二维码显示另需可选的 qrcode）。
"""
import os
import json
import re
import sys
import time
import urllib.parse
import uuid
import webbrowser

import requests

import urllib3
urllib3.disable_warnings()

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    try:
        sys.stdout.reconfigure(errors="replace")
    except Exception:
        pass

ORIGIN = os.environ.get("RACCOON_MAIN_SITE_URL", "").strip().rstrip("/") or "https://xiaohuanxiong.com"
AUTH_BASE = ORIGIN + "/api/web/auth/v1"
IAM_BASE = ORIGIN + "/api/iam/v1"
# 新版扫码（v1.3.1 起）：服务端下发 qrcode_code / scan_path，IAM 接口轮询。
IAM_QR_PATH = "/auth/mp/qrcode"
IAM_QR_POLL_PATH = "/auth/mp/qrcode/login"
IAM_CONFIRM_PATH = "/iam/confirm"
# 旧版扫码（v1.3.0 及之前）：本地造 32 位 code + 网页落地页 + login_with_qrcode_code。
QR_LOGIN_PATH = "/login_with_qrcode_code"
EXCHANGE_PATH = "/login_with_authorization_code"
AUTHORIZE_PATH = "/code/authorize"
SETTINGS_PATH = "/api/web/office/v3/setting_info"
QR_APP_NAME = "商汤小浣熊"
LEGACY_QR_APP_NAME = "商汤小浣熊官网"
QR_SOURCE = "platform"
OAUTH_APP_NAME = "办公小浣熊客户端"
CALLBACK_SCHEME = "office-raccoon"
CALLBACK_HOST = "auth"
CALLBACK_PATH = "/callback"
CLIENT_PLATFORM = "desktop-windows"
CLIENT_NAME = "raccoon-work"
CLIENT_VERSION = "v1.1.5"
AUTH_FILENAME = "auth.json"
ORG_IDENTITY_FIELDS = ("officeIdentity", "office_identity")
# 新版桌面客户端把配置迁到 ~/.office-raccoon/agent/config/；
# 旧版 ~/.box-agent/config/ 继续兼容扫描，见 auth_file_candidates()。
DEFAULT_AUTH_DIR = os.path.join(os.path.expanduser("~"), ".office-raccoon", "agent", "config")
LEGACY_AUTH_DIR = os.path.join(os.path.expanduser("~"), ".box-agent", "config")
DEFAULT_AUTH_FILE = os.path.join(DEFAULT_AUTH_DIR, AUTH_FILENAME)
LEGACY_AUTH_FILE = os.path.join(LEGACY_AUTH_DIR, AUTH_FILENAME)
POLL_INTERVAL = 2.0
LOGIN_TIMEOUT = 300.0


def log(msg):
    print("%s %s" % (time.strftime("[%H:%M:%S]"), msg), flush=True)


def mask(text, keep=6):
    text = str(text or "")
    if len(text) <= keep + 4:
        return text
    return text[:keep] + "****" + text[-4:]


def request(method, url, headers=None, body=None, timeout=20, retries=2):
    last = None
    for attempt in range(retries):
        try:
            session = requests.Session()
            session.trust_env = False
            return session.request(method, url, headers=headers or {},
                                   json=body if body is not None else None,
                                   timeout=timeout, verify=False)
        except Exception as error:
            last = error
            if attempt + 1 < retries:
                time.sleep(1.5 * (attempt + 1))
    raise RuntimeError("请求失败: %s" % last)


def json_of(response):
    try:
        return response.json()
    except Exception:
        return {}


def first_text(*values):
    for value in values:
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def credential_org_code(credentials):
    """Read an explicit organization identity from credential fields only."""
    if not isinstance(credentials, dict):
        return ""
    value = first_text(*(credentials.get(key) for key in ORG_IDENTITY_FIELDS))
    if not value or value == "personal":
        return ""
    if not value.isascii() or any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError("小浣熊组织身份格式无效，请重新导入登录态")
    return value


def api_headers(token=None, credentials=None):
    headers = {
        "Accept": "application/json",
        "X-Client-Name": CLIENT_NAME,
        "X-Client-Platform": CLIENT_PLATFORM,
        "X-Client-Version": CLIENT_VERSION,
        "X-Raccoon-Language": "zh",
    }
    if token:
        headers["Authorization"] = "Bearer %s" % token
    org_code = credential_org_code(credentials)
    if org_code:
        headers["X-Org-Code"] = org_code
    return headers


# ---------- 微信扫码登录（新版 IAM 流程） ----------


class QrEndpointUnavailable(RuntimeError):
    """新版扫码接口不可用（用于自动回退旧版扫码流程）。"""


def new_qr_code():
    """32 位 hex code（旧版流程本地生成，与官方客户端 WordArray.random(16) 同形）。"""
    return uuid.uuid4().hex


def iam_headers(language="zh-Hans"):
    """IAM 接口请求头（与官网登录页一致：只带 Accept / Accept-Language）。"""
    return {
        "Accept": "application/json",
        "Accept-Language": language,
    }


def _positive_number(value, default):
    if isinstance(value, bool):
        return default
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if number <= 0:
        return default
    return number


def _poll_interval(value):
    """轮询间隔：官方页面限制在 1~60 秒。"""
    return max(1.0, min(60.0, _positive_number(value, POLL_INTERVAL)))


def create_qr_code():
    """向 IAM 申请一次性扫码二维码，返回服务端下发的 qrcode_code / scan_path。

    官方登录页在用户同意协议后调用 `POST /api/iam/v1/auth/mp/qrcode`，
    响应里带 `qrcode_code`、`scan_path`、`expires_in`、`poll_interval`。
    """
    body = {}
    product_code = (os.environ.get("RACCOON_QR_PRODUCT_CODE") or "").strip()
    if product_code:
        body["product_codes"] = [product_code]
    response = request("POST", IAM_BASE + IAM_QR_PATH, headers=iam_headers(),
                       body=body, retries=1)
    if response.status_code in (404, 405, 501):
        raise QrEndpointUnavailable("HTTP %s" % response.status_code)
    payload = json_of(response)
    if response.status_code >= 400 or payload.get("code") not in ("OK", 0):
        message = first_text(payload.get("message"), payload.get("msg")) or ("HTTP %s" % response.status_code)
        raise RuntimeError("获取扫码二维码失败：%s" % message)
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    code = first_text(data.get("qrcode_code"))
    scan_path = first_text(data.get("scan_path"))
    if not code or not scan_path:
        raise RuntimeError("获取扫码二维码失败：响应缺少 qrcode_code / scan_path")
    return {
        "qrcode_code": code,
        "scan_path": scan_path,
        "expires_in": _positive_number(data.get("expires_in"), 300.0),
        "poll_interval": _positive_number(data.get("poll_interval"), POLL_INTERVAL),
    }


def _valid_scan_path(scan_path):
    """校验服务端下发的扫码落地页路径（必须同源相对路径，禁止跳外域）。"""
    path = str(scan_path or "").strip()
    if (not path.startswith("/") or path.startswith("//")
            or any(char in path for char in "\\ \t\r\n#")):
        raise ValueError("扫码落地页路径无效：%r" % (scan_path,))
    decoded = urllib.parse.unquote(path)
    if (decoded.startswith("//") or re.search(r"%[0-9a-fA-F]{2}", decoded)
            or any(char in decoded for char in "\\ \t\r\n#")):
        raise ValueError("扫码落地页路径无效：%r" % (scan_path,))
    return path


def build_qr_url(scan_path, code):
    """拼二维码链接：`<站点><scan_path>?code=…&appname=…&source=platform`。"""
    path = _valid_scan_path(scan_path)
    base = urllib.parse.urlsplit(ORIGIN)
    url = urllib.parse.urlunsplit((base.scheme, base.netloc, path, "", ""))
    query = urllib.parse.urlencode({
        "code": code,
        "appname": QR_APP_NAME,
        "source": QR_SOURCE,
    })
    return url + "?" + query


def legacy_qr_url(code):
    """旧版二维码链接（本地造 code + 官网落地页，无 source 参数）。"""
    query = urllib.parse.urlencode({"code": code, "appname": LEGACY_QR_APP_NAME})
    return ORIGIN + "/login/mp?" + query


def show_qr(url, png_path=None):
    """终端打印二维码；装了 qrcode 才显示。返回是否成功显示。"""
    shown = False
    try:
        import qrcode
    except Exception:
        return False
    try:
        qr = qrcode.QRCode(border=1)
        qr.add_data(url)
        qr.make(fit=True)
        try:
            qr.print_ascii(invert=True)
            shown = True
        except Exception:
            shown = False
        if png_path:
            try:
                image = qr.make_image(fill_color="black", back_color="white")
                image.save(png_path)
                log("🖼️ 二维码已保存: %s" % png_path)
            except Exception as error:
                log("⚠️ 二维码图片保存失败: %s" % error)
    except Exception as error:
        log("⚠️ 二维码显示失败: %s" % error)
    return shown


def poll_qr(code):
    """轮询一次扫码状态（IAM 接口）：pending / logging / canceled / success / expired。"""
    try:
        response = request("POST", IAM_BASE + IAM_QR_POLL_PATH, headers=iam_headers(),
                           body={"qrcode_code": code}, retries=1)
        payload = json_of(response)
    except Exception:
        return {"status": "pending"}
    code_value = payload.get("code")
    if code_value == "AUTH_QRCODE_EXPIRED":
        return {"status": "expired"}
    if response.status_code >= 400 or code_value not in ("OK", 0):
        return {"status": "pending"}
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    status = str(data.get("status") or "")
    token = first_text(data.get("access_token"), data.get("accessToken"))
    token_type = str(data.get("token_type") or "").lower()
    if status == "success" and token_type and token_type != "bearer":
        return {"status": "pending"}
    return {
        "status": status,
        "access": token,
        "refresh": first_text(data.get("refresh_token"), data.get("refreshToken")),
        "office_identity": credential_org_code(data),
        "poll_interval": data.get("poll_interval"),
        "expires_in": data.get("expires_in"),
    }


def poll_qr_legacy(code):
    """旧版轮询（`login_with_qrcode_code`），仅 `--legacy-qr` 回退时使用。"""
    try:
        response = request("POST", AUTH_BASE + QR_LOGIN_PATH, headers=api_headers(),
                           body={"qrcode_code": code}, retries=1)
        payload = json_of(response)
    except Exception:
        return {"status": "pending"}
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    status = str(data.get("status") or "")
    return {
        "status": status,
        "access": first_text(data.get("access_token")),
        "refresh": first_text(data.get("refresh_token")),
        "office_identity": credential_org_code(data),
    }


def cancel_qr(code):
    """尽力取消当前二维码（刷新 / 超时时调用，失败忽略）。"""
    if not code:
        return
    try:
        request("PUT", IAM_BASE + IAM_QR_PATH, headers=iam_headers(),
                body={"qrcode_code": code, "status": "canceled"}, retries=1)
    except Exception:
        pass


def confirm_iam_session(token):
    """把 IAM 登录态确认到业务会话（官方登录页在带 product_code 登录时同样调用）。"""
    if not token:
        return False
    headers = api_headers(token)
    headers["Content-Type"] = "application/json"
    try:
        response = request("POST", AUTH_BASE + IAM_CONFIRM_PATH, headers=headers,
                           body={}, retries=1)
        payload = json_of(response)
    except Exception:
        return False
    return response.status_code < 400 and payload.get("code") in (0, "OK")


def _print_qr(url, png_path=None):
    print("\n👉 请用微信扫一扫下面的二维码（登录「商汤小浣熊」）：")
    shown = show_qr(url, png_path)
    print("🔗 %s" % url)
    if not shown:
        print("   （未安装 qrcode，终端无法直接显示二维码：pip install qrcode 即可；")
        print("     或把上面的链接自行生成二维码后用微信扫，亦可用 --web 走旧版授权）")
    return shown


def _qr_login_iam(png_path=None):
    """新版扫码主流程：服务端下发 qrcode_code → 扫码 → IAM 轮询换 token。"""
    deadline = time.time() + LOGIN_TIMEOUT
    qr = create_qr_code()
    code = qr["qrcode_code"]
    url = build_qr_url(qr["scan_path"], code)
    _print_qr(url, png_path)
    scanned = False
    interval = _poll_interval(qr["poll_interval"])
    expires_at = time.time() + qr["expires_in"]

    def refresh_qr():
        nonlocal qr, code, url, scanned, interval, expires_at
        cancel_qr(code)
        qr = create_qr_code()
        code = qr["qrcode_code"]
        url = build_qr_url(qr["scan_path"], code)
        interval = _poll_interval(qr["poll_interval"])
        expires_at = time.time() + qr["expires_in"]
        scanned = False
        log("♻️ 二维码已过期，已刷新，请重新扫码")
        show_qr(url)
        print("🔗 %s" % url)

    while time.time() < deadline:
        if time.time() >= expires_at:
            refresh_qr()
        state = poll_qr(code)
        status = state["status"]
        if status == "success" and state.get("access"):
            confirm_iam_session(state["access"])
            return {
                "token": state["access"],
                "refresh_token": state.get("refresh", ""),
                "office_identity": state.get("office_identity", ""),
            }
        if status in ("canceled", "expired"):
            refresh_qr()
        elif status == "logging" and not scanned:
            log("📱 已扫码，请在微信里确认")
            scanned = True
        time.sleep(interval)
    cancel_qr(code)
    raise RuntimeError("登录超时（5 分钟），请重新运行")


def _qr_login_legacy(png_path=None):
    """旧版扫码主流程（本地造 code + login_with_qrcode_code）。"""
    deadline = time.time() + LOGIN_TIMEOUT
    code = new_qr_code()
    url = legacy_qr_url(code)
    _print_qr(url, png_path)
    scanned = False
    while time.time() < deadline:
        state = poll_qr_legacy(code)
        status = state["status"]
        if status == "success" and state.get("access"):
            return {
                "token": state["access"],
                "refresh_token": state.get("refresh", ""),
                "office_identity": state.get("office_identity", ""),
            }
        if status == "canceled":
            code = new_qr_code()
            url = legacy_qr_url(code)
            log("♻️ 二维码已过期，已刷新，请重新扫码")
            show_qr(url)
            print("🔗 %s" % url)
            scanned = False
        elif status == "logging" and not scanned:
            log("📱 已扫码，请在微信里确认")
            scanned = True
        time.sleep(POLL_INTERVAL)
    raise RuntimeError("登录超时（5 分钟），请重新运行")


def qr_login(png_path=None, legacy=False):
    """微信扫码登录主流程（超时 5 分钟，二维码过期自动刷新）。

    默认走新版 IAM 扫码流程；`legacy=True` 或新接口不可用时回退旧版流程。
    """
    if legacy:
        return _qr_login_legacy(png_path)
    try:
        return _qr_login_iam(png_path)
    except QrEndpointUnavailable as error:
        log("⚠️ 新版扫码接口不可用（%s），回退旧版扫码流程" % error)
        return _qr_login_legacy(png_path)


# ---------- 旧版：网页授权（office-raccoon:// 回调） ----------


def build_authorize_url(state):
    query = urllib.parse.urlencode({
        "login_source": "desktop",
        "appname": OAUTH_APP_NAME,
        "state": state,
    })
    return ORIGIN + AUTHORIZE_PATH + "?" + query


def parse_callback(raw_url, expected_state):
    url = urllib.parse.urlsplit(str(raw_url or "").strip())
    host = (url.hostname or "").lower()
    if url.scheme != CALLBACK_SCHEME or host != CALLBACK_HOST or url.path != CALLBACK_PATH:
        raise ValueError("回调地址格式不正确，应为 office-raccoon://auth/callback?code=...&state=...")
    query = urllib.parse.parse_qs(url.query)
    code = first_text(*(query.get("code") or []))
    state = first_text(*(query.get("state") or []))
    if not code:
        raise ValueError("回调地址里没有 code")
    if state != expected_state:
        raise ValueError("回调地址里的 state 与本次发起的不一致，已拒绝（请重新发起）")
    return code


def exchange_code(code):
    headers = api_headers()
    headers["Content-Type"] = "application/json"
    response = request("POST", AUTH_BASE + EXCHANGE_PATH, headers=headers,
                       body={"authorization_code": code})
    payload = json_of(response)
    code_value = payload.get("code")
    if code_value == 200035:
        raise RuntimeError("授权码已失效：回调链接放太久或重复使用，请重新发起登录")
    if code_value not in (0, None) or response.status_code >= 400:
        message = first_text(payload.get("msg"), payload.get("message")) or ("HTTP %s" % response.status_code)
        raise RuntimeError("换取登录态失败：%s" % message)
    data = payload.get("data") or {}
    token = first_text(data.get("access_token"), data.get("accessToken"))
    if not token:
        raise RuntimeError("换取登录态成功但响应缺少 access_token")
    return {
        "token": token,
        "refresh_token": first_text(data.get("refresh_token"), data.get("refreshToken")),
        "office_identity": credential_org_code(data),
    }


def web_login():
    state = uuid.uuid4().hex
    authorize_url = build_authorize_url(state)
    print("👉 请在浏览器打开下面的地址并完成登录：")
    print(authorize_url)
    try:
        webbrowser.open(authorize_url)
    except Exception:
        pass
    print("📋 登录成功后浏览器会跳到 office-raccoon://auth/callback?...")
    print("   若提示无法打开协议，直接复制地址栏里的完整地址。")
    callback = input("🔗 请粘贴完整回调地址: ").strip()
    code = parse_callback(callback, state)
    return exchange_code(code)


def verify(credentials):
    log("🔎 校验 token ...")
    try:
        response = request("GET", ORIGIN + SETTINGS_PATH,
                           headers=api_headers(credentials["token"], credentials))
        if response.status_code == 200:
            log("✅ token 可用")
            return True
        if response.status_code in (401, 403):
            log("⚠️ token 未被接受（HTTP %s）" % response.status_code)
            return False
        log("⚠️ 校验返回 HTTP %s" % response.status_code)
    except Exception as error:
        log("⚠️ 校验异常：%s" % error)
    return False


def auth_file_candidates():
    """桌面客户端 auth.json 的可选路径，按优先级排列（新版在前，旧版兜底）。"""
    paths = [
        DEFAULT_AUTH_FILE,
        LEGACY_AUTH_FILE,
    ]
    for name in ("LOCALAPPDATA", "APPDATA"):
        base = (os.environ.get(name) or "").strip()
        if base:
            paths.append(os.path.join(base, "office-raccoon", "agent", "config", AUTH_FILENAME))
    deduped = []
    for path in paths:
        if path not in deduped:
            deduped.append(path)
    return deduped


def resolve_auth_file(path=""):
    """显式路径优先；未指定时返回第一个存在的 auth.json，全都不存在则报错并列出候选。"""
    if path:
        return path
    for candidate in auth_file_candidates():
        if os.path.isfile(candidate):
            return candidate
    raise RuntimeError(
        "未找到桌面客户端 auth.json，已尝试：\n  "
        + "\n  ".join(auth_file_candidates())
        + "\n请确认客户端已登录，或用 --auth-file <路径> 手动指定"
    )


def login_from_auth_file(path):
    """从桌面客户端 auth.json 导入登录态（与面板「导入凭证文件」同源）。"""
    if not os.path.isfile(path):
        raise RuntimeError("auth.json 不存在：%s" % path)
    # utf-8-sig：兼容 Windows 下带 BOM 的 JSON（记事本/PowerShell 另存常见）
    with open(path, "r", encoding="utf-8-sig") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise RuntimeError("auth.json 不是 JSON 对象")
    token = first_text(data.get("access_token"), data.get("accessToken"))
    refresh = first_text(data.get("refresh_token"), data.get("refreshToken"))
    if not token:
        raise RuntimeError("auth.json 里没有 access_token")
    return {
        "token": token,
        "refresh_token": refresh,
        "office_identity": credential_org_code(data),
    }


def main():
    args = sys.argv[1:]
    do_verify = "--no-verify" not in args
    use_web = "--web" in args
    use_legacy_qr = "--legacy-qr" in args
    use_auth_file = "--auth-file" in args
    note = ""
    png_path = ""
    auth_file = ""
    if "--note" in args:
        try:
            note = args[args.index("--note") + 1]
        except Exception:
            note = ""
    if "--png" in args:
        try:
            png_path = args[args.index("--png") + 1]
        except Exception:
            png_path = ""
    if use_auth_file:
        try:
            auth_file = args[args.index("--auth-file") + 1]
        except Exception:
            auth_file = ""
        if auth_file.startswith("--"):
            auth_file = ""
        auth_file = resolve_auth_file(auth_file)

    print("╔══════════════════════════════════════════╗")
    print("║ 🐻 小浣熊 登录工具（扫码 / auth.json）   ║")
    print("╚══════════════════════════════════════════╝")

    if use_auth_file:
        credentials = login_from_auth_file(auth_file)
        log("✅ 已从 auth.json 导入登录态（%s）" % auth_file)
    else:
        credentials = web_login() if use_web else qr_login(png_path, legacy=use_legacy_qr)
    log("✅ 登录成功  token=%s" % mask(credentials["token"]))
    if do_verify:
        verify(credentials)

    parts = [note or "小浣熊", credentials["token"]]
    org_code = credential_org_code(credentials)
    if credentials.get("refresh_token"):
        parts.append(credentials["refresh_token"])
    elif org_code:
        parts.append("")
    if org_code:
        parts.append(org_code)
    env_line = "|".join(parts)
    print("\n" + "-" * 50)
    print("✅ 将下面这行追加到 RACCOON_TOKENS")
    print("-" * 50)
    print(env_line)
    print("-" * 50)
    if credentials.get("refresh_token"):
        print("💡 已带 refresh_token：脚本会自动续期（约 30 天滚动）")
    else:
        print("💡 本次未下发 refresh_token：IAM access_token 有效期约 30 天（JWT exp），到期重跑登录工具即可")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n已取消")
        sys.exit(130)
    except Exception as error:
        print("❌ %s" % error)
        sys.exit(1)
