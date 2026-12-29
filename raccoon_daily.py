#!/usr/bin/env python3
"""
🐻 小浣熊 每日签到 - 青龙脚本
------------------------------------------------------------

📌 功能
   小浣熊每日积分任务（成功判据是可用每日积分而不是某一步 200）：
   1. GET /api/web/auth/v1/user_info        页面访问，延期每日积分（best-effort）
   2. GET /api/web/points/v1/balance         余额硬依赖，确认账户可用额度
   3. GET /api/web/points/v2/bills           只认 daily_grant、到期时间与清零配对
      「今日」和 01:30 宽限固定按北京时间（UTC+8），不跟随宿主机时区
   4. 每日积分手动领取（2026-12-09 起）：setting_info.daily_point_claim
      - status=claimable 时用 playwright 打开官网工作台，点「领取积分」→ 拖阿里云滑块
        → 页面自己提交 daily-claim（带 captcha_param）→ 回读 setting_info / 余额 / 账单对账
      - status=claimed 直接记「今日每日积分已领」
      - 浏览器不可用时降级提示，不阻断其它任务；--no-browser-claim 可显式跳过
   3. 新手任务：首次电脑端 / 手机端登录奖励（各一次性，名义 3000 积分）
      - 两条端点互不共享额度：桌面端领过的账号，手机端那条照样能领
      - 领取结果记本机台账（raccoon_onboarding.json），结算过的不再重复探测 / 提示

🔑 环境变量
   RACCOON_TOKENS   【必填】多账号用换行或 & 分隔：
       token
       备注|token
       备注|token|refresh_token   ← 推荐；access 只活 2~3 小时，带 RT 才能自动续期
       备注|token|refresh_token|office_identity   ← 组织账号可附带显式组织身份
     token 为 xiaohuanxiong.com 的登录 JWT（带不带 Bearer 前缀都行）
   RACCOON_TOKEN_FILE   可选，续期缓存文件路径（默认脚本同目录 raccoon_tokens.json）
   RACCOON_STATE_FILE   可选，新手奖励台账文件路径（默认脚本同目录）

   推送通道（均可选）：PUSHPLUS_TOKEN / BARK_URL / WECOM_WEBHOOK / DINGTALK_WEBHOOK / DINGTALK_SECRET

⌨️ 命令
   python raccoon_daily.py                    正常签到 + 自动领取新手奖励
   python raccoon_daily.py --query            只查今日入账，不触发发放、不动新手奖励
   python raccoon_daily.py --skip-onboarding  只做每日签到，不碰新手奖励
   python raccoon_daily.py --only 2           只跑第 2 个账号
   python raccoon_daily.py --no-notify        不推送
   python raccoon_daily.py --no-browser-claim 跳过每日积分浏览器领取（不做验证码）

📄 依赖：requests
   每日积分领取（阿里云滑块验证码）为可选能力：pip install playwright
   并使用系统 Chromium / Google Chrome（或 playwright install chromium）
"""
import base64
import hashlib
import hmac
import json
import math
import os
import random
import shutil
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

import requests

import urllib3
urllib3.disable_warnings()

try:
    sys.stdout.reconfigure(errors="replace")
except Exception:
    pass

ORIGIN = os.environ.get("RACCOON_MAIN_SITE_URL", "").strip() or "https://xiaohuanxiong.com"
GRANT_PATH = "/api/web/desktop/v1/login/points/grant"
MOBILE_GRANT_PATH = "/api/web/mobile/v1/login/points/grant"
SETTINGS_PATH = "/api/web/office/v3/setting_info"
USER_INFO_PATH = "/api/web/auth/v1/user_info"
BALANCE_PATH = "/api/web/points/v1/balance"
BILLS_PATH = "/api/web/points/v2/bills?paging.limit=60&type=income"
REFRESH_PATH = "/api/web/auth/v1/refresh"
TASKS_PATH = "/api/web/points/v1/tasks"
CHAT_PATH = "/api/web/llm/v2/chat/completions"
COMMUNITY_ORIGIN = os.environ.get("RACCOON_COMMUNITY_URL", "").strip() or "https://community.xiaohuanxiong.com"
WINTER_ACTIVITY = os.environ.get("RACCOON_WINTER_ACTIVITY", "").strip() or "2026-winter"
_WINTER_API = "/api/web/community/v1"
WINTER_CALENDAR_PATH = "%s/activities/%s/checkin/calendar" % (_WINTER_API, WINTER_ACTIVITY)
WINTER_MAKEUP_PATH = "%s/activities/%s/checkin/makeup" % (_WINTER_API, WINTER_ACTIVITY)
WINTER_CONSENT_PATH = _WINTER_API + "/winter/consent"
WINTER_REWARDS_PATH = _WINTER_API + "/winter/checkin/rewards"
WINTER_REWARD_CLAIM_PATH = _WINTER_API + "/winter/checkin/rewards/%s/claim"
WINTER_ASSETS_PATH = "%s/activities/%s/me/assets" % (_WINTER_API, WINTER_ACTIVITY)
WINTER_LOTTERY_DRAW_PATH = "%s/activities/%s/lottery/draw" % (_WINTER_API, WINTER_ACTIVITY)
ACTIVE_CHAT_MODEL = os.environ.get("RACCOON_ACTIVE_MODEL", "").strip() or "sn-sensenova-6-8-flash-lite"
CLIENT_NAME = "raccoon-work"
CLIENT_PLATFORM = "desktop-windows"
CLIENT_VERSION = "v1.1.5"
REFRESH_LEAD_SECONDS = 300
TOKEN_STORE_NAME = "raccoon_tokens.json"
ORG_IDENTITY_FIELDS = ("officeIdentity", "office_identity")

ONLY = None
QUERY_ONLY = False
NO_NOTIFY = False
ONBOARDING = True
TASK_CENTER = True
WINTER_EVENT = True
ACTIVE_CHAT = os.environ.get("RACCOON_ACTIVE_CHAT", "").strip().lower() in ("1", "true", "on", "yes")
BROWSER_CLAIM = os.environ.get("RACCOON_BROWSER_CLAIM", "").strip().lower() not in ("0", "false", "off", "no")
BROWSER_CLAIM_TIMEOUT = 90
BROWSER_CLAIM_PATH = "/work/home"
DAILY_CLAIM_PREPARE_PATH = "/api/web/points/v2/daily-claim/prepare"
DAILY_CLAIM_PATH = "/api/web/points/v2/daily-claim"
CAPTCHA_SCENE_ID = "1pkmy0x3"
CAPTCHA_PREFIX = "hk1r5l"
CAPTCHA_SDK_URL = "https://o.alicdn.com/captcha-frontend/aliyunCaptcha/AliyunCaptcha.js"
BROWSER_UA_FALLBACK = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                       "AppleWebKit/537.36 (KHTML, like Gecko) "
                       "Chrome/131.0.0.0 Safari/537.36")
BROWSER_LAUNCH_ARGS = [
    "--disable-blink-features=AutomationControlled",
    "--disable-backgrounding-occluded-windows",
    "--disable-renderer-backgrounding",
    "--disable-background-timer-throttling",
    "--disable-features=CalculateNativeWinOcclusion",
    "--no-sandbox",
    "--disable-dev-shm-usage",
    "--lang=zh-CN",
]
DAILY_CLAIM_ALREADY = 1000204
DAILY_CLAIM_CAPTCHA_INVALID = 1000201
DAILY_CLAIM_PROCESSING = 1000205

BEIJING = timezone(timedelta(hours=8))
DAILY_GRANT = "daily_grant"
DAILY_EXPIRE = "daily_expire"
DAILY_FRESH_SECONDS = 90
GRANT_GRACE_HOUR = 1
GRANT_GRACE_MINUTE = 30
ONBOARDING_NOMINAL_POINTS = 3000
ONBOARDING_TASKS = (
    {"key": "desktop_login_grant", "title": "首次电脑端登录奖励",
     "path": GRANT_PATH, "mobile": False},
    {"key": "mobile_login_grant", "title": "首次手机端登录奖励",
     "path": MOBILE_GRANT_PATH, "mobile": True},
)


def log(msg):
    print("%s %s" % (time.strftime("[%H:%M:%S]"), msg), flush=True)


def mask(text, keep=6):
    text = str(text or "")
    if len(text) <= keep + 4:
        return text
    return text[:keep] + "****" + text[-4:]


def split_accounts(raw):
    out = []
    for chunk in (raw or "").replace("&", "\n").splitlines():
        chunk = chunk.strip().strip('"\'')
        if chunk and not chunk.startswith("#"):
            out.append(chunk)
    return out


def strip_bearer(token):
    token = (token or "").strip()
    if token.lower().startswith("bearer "):
        return token[7:].strip()
    return token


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


def account_identity_label(credentials):
    try:
        return "组织" if credential_org_code(credentials) else "个人"
    except ValueError:
        return "组织字段异常"


def request(method, url, headers=None, body=None, timeout=20, retries=3):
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


def desktop_headers(token, credentials=None):
    headers = {
        "Authorization": "Bearer %s" % strip_bearer(token),
        "X-Client-Name": CLIENT_NAME,
        "X-Client-Platform": CLIENT_PLATFORM,
        "X-Client-Version": CLIENT_VERSION,
        "Accept": "application/json",
    }
    org_code = credential_org_code(credentials)
    if org_code:
        headers["X-Org-Code"] = org_code
    return headers


# ---------- 上游协议 ----------


def trigger_daily(token, credentials=None):
    """GET setting_info 触发服务端按天发放；返回发放弹窗/提示原文。"""
    headers = desktop_headers(token, credentials)
    headers["X-Raccoon-Language"] = "zh"
    response = request("GET", ORIGIN + SETTINGS_PATH, headers=headers)
    payload = json_of(response)
    if response.status_code in (401, 403) or payload.get("code") == 200003:
        raise AuthExpired("登录状态失效，请重新登录（或用 refresh_token 自动续期）")
    if response.status_code != 200:
        raise RuntimeError("setting_info 返回 HTTP %s" % response.status_code)
    data = unwrap_api(payload)
    return {
        "popups": data.get("point_grant_popups"),
        "toast": data.get("point_grant_toast"),
        "daily_point_claim": parse_daily_point_claim(data),
    }


def parse_daily_point_claim(data):
    """解析 setting_info.daily_point_claim（enabled / status / points / business_date_timestamp）。"""
    raw = data.get("daily_point_claim") if isinstance(data, dict) else None
    if not isinstance(raw, dict):
        return {"enabled": False, "status": "", "points": 0,
                "business_date_timestamp": None}
    status = raw.get("status")
    status = status.strip().lower() if isinstance(status, str) else ""
    points = positive_number(raw.get("points"))
    stamp = raw.get("business_date_timestamp")
    if isinstance(stamp, bool) or not isinstance(stamp, (int, float)):
        stamp = None
    return {
        "enabled": raw.get("enabled") is True,
        "status": status,
        "points": int(points) if points else 0,
        "business_date_timestamp": int(stamp) if stamp is not None else None,
    }


def prepare_daily_claim(token, credentials=None):
    """POST /api/web/points/v2/daily-claim/prepare，返回 claim_token 等。"""
    headers = desktop_headers(token, credentials)
    headers["X-Raccoon-Language"] = "zh"
    resp = request("POST", ORIGIN + DAILY_CLAIM_PREPARE_PATH,
                   headers=headers, body={})
    payload = json_of(resp)
    if resp.status_code in (401, 403) or payload.get("code") == 200003:
        raise AuthExpired("登录状态失效，请重新登录（或用 refresh_token 自动续期）")
    code = payload.get("code")
    if code == DAILY_CLAIM_ALREADY:
        return {"already_claimed": True}
    if resp.status_code != 200:
        raise RuntimeError("daily-claim/prepare 返回 HTTP %s" % resp.status_code)
    if isinstance(code, int) and code not in (0, 200):
        raise RuntimeError(payload.get("message") or
                           ("daily-claim/prepare 返回 code=%s" % code))
    data = unwrap_api(payload)
    if not isinstance(data, dict) or not data.get("claim_token"):
        raise RuntimeError("daily-claim/prepare 响应缺少 claim_token")
    return data


def visit_page(token, credentials=None):
    """网页会话访问；每日积分登录延期依赖该接口。"""
    headers = desktop_headers(token, credentials)
    headers["X-Raccoon-Language"] = "zh"
    response = request("GET", ORIGIN + USER_INFO_PATH, headers=headers)
    payload = json_of(response)
    if response.status_code in (401, 403) or payload.get("code") == 200003:
        raise AuthExpired("登录状态失效，请重新登录（或用 refresh_token 自动续期）")
    if response.status_code != 200:
        raise RuntimeError("user_info 返回 HTTP %s" % response.status_code)
    code = payload.get("code")
    if isinstance(code, int) and code not in (0, 200):
        raise RuntimeError(payload.get("message") or payload.get("msg") or
                           ("user_info 返回业务错误 code=%s" % code))
    data = payload.get("data")
    return data if isinstance(data, dict) else {}


def account_balance(token, credentials=None):
    """读取余额；available_points 是签到硬依赖。"""
    response = request("GET", ORIGIN + BALANCE_PATH,
                       headers=desktop_headers(token, credentials), timeout=30)
    payload = json_of(response)
    if response.status_code in (401, 403) or payload.get("code") == 200003:
        raise AuthExpired("登录状态失效，请重新登录（或用 refresh_token 自动续期）")
    if response.status_code != 200:
        raise RuntimeError("余额接口返回 HTTP %s" % response.status_code)
    data = unwrap_api(payload)
    available = data.get("available_points")
    if isinstance(available, bool) or not isinstance(available, (int, float)):
        raise RuntimeError("余额响应缺少数字型 available_points")
    return data


def bill_items(token, credentials=None):
    """拉最近 60 条账单，返回原始流水列表。"""
    response = request("GET", ORIGIN + BILLS_PATH,
                       headers=desktop_headers(token, credentials), timeout=30)
    payload = json_of(response)
    if response.status_code in (401, 403) or payload.get("code") == 200003:
        raise AuthExpired("登录状态失效，请重新登录（或用 refresh_token 自动续期）")
    if response.status_code != 200:
        raise RuntimeError("账单接口返回 HTTP %s" % response.status_code)
    data = unwrap_api(payload)
    items = data.get("items")
    if not isinstance(items, list):
        raise RuntimeError("账单响应缺少列表型 items")
    return items


def parse_iso(value):
    """ISO8601 → 北京时间 aware datetime；坏值返回 None。"""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=BEIJING)
    return parsed.astimezone(BEIJING)


def positive_number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if value > 0 else None


def pick_today_grant(items, now=None):
    """今日 daily_grant，按 CST 日期；同日多条取最大点数。"""
    current = now or datetime.now(BEIJING)
    today = current.astimezone(BEIJING).date()
    best = None
    best_points = None
    for item in items:
        if not isinstance(item, dict) or item.get("biz_type") != DAILY_GRANT:
            continue
        points = positive_number(item.get("points"))
        if points is None:
            continue
        reference = parse_iso(item.get("grant_at")) or parse_iso(item.get("created_at"))
        if reference is None or reference.date() != today:
            continue
        if best is None or points > best_points:
            best, best_points = item, points
    return best


def grant_grace_at(now=None):
    current = (now or datetime.now(BEIJING)).astimezone(BEIJING)
    return current.replace(hour=GRANT_GRACE_HOUR, minute=GRANT_GRACE_MINUTE,
                           second=0, microsecond=0)


def grant_key(item):
    grant = parse_iso(item.get("grant_at")) or parse_iso(item.get("created_at"))
    day = grant.date().isoformat() if grant else ""
    return day, float(item.get("points") or 0)


def expired_grant_keys(items):
    keys = set()
    for item in items:
        if not isinstance(item, dict) or item.get("biz_type") != DAILY_EXPIRE:
            continue
        points = item.get("points")
        if isinstance(points, bool) or not isinstance(points, (int, float)):
            continue
        keys.add(grant_key({**item, "points": abs(points)}))
    return keys


def pick_active_grants(items, now=None):
    """未过期且未被 daily_expire 消费的 daily_grant，按到期升序。"""
    current = (now or datetime.now(BEIJING)).astimezone(BEIJING)
    stamp = current.timestamp()
    expired = expired_grant_keys(items)
    active = []
    for item in items:
        if not isinstance(item, dict) or item.get("biz_type") != DAILY_GRANT:
            continue
        points = positive_number(item.get("points"))
        expire_at = parse_iso(item.get("expire_at"))
        if points is None or expire_at is None or expire_at.timestamp() <= stamp:
            continue
        if grant_key(item) in expired:
            continue
        active.append(item)
    active.sort(key=lambda item: parse_iso(item.get("expire_at")).timestamp())
    return active


def checkin_result(items, started, now=None):
    """账单 → 签到结论；成功、已签、可用旧额度与 01:30 宽限分开表达。"""
    current = (now or datetime.now(BEIJING)).astimezone(BEIJING)
    row = pick_today_grant(items, current)
    if row is not None:
        points = positive_number(row.get("points"))
        created = parse_iso(row.get("created_at"))
        fresh = bool(created and created.timestamp() >= started - DAILY_FRESH_SECONDS)
        expire_at = parse_iso(row.get("expire_at"))
        return {
            "ok": True,
            "credit": points,
            "already_checked_in": not fresh,
            "retry_at": None,
            "seal_until": None,
            "message": "每日积分 +%g" % points,
            "expire_at": expire_at,
        }
    active = pick_active_grants(items, current)
    if active:
        total = sum(positive_number(item.get("points")) for item in active)
        nearest = parse_iso(active[0].get("expire_at"))
        grace = grant_grace_at(current)
        seal_until = int(grace.timestamp()) if current < grace else None
        return {
            "ok": True,
            "credit": total,
            "already_checked_in": True,
            "retry_at": None,
            "seal_until": seal_until,
            "message": "今日额度可用 %g（本次未产生新发放，最早 %s 到期）" % (
                total, nearest.strftime("%Y-%m-%d")),
            "expire_at": nearest,
        }
    grace = grant_grace_at(current)
    retry_at = int(grace.timestamp()) if current < grace else None
    return {
        "ok": False,
        "credit": 0.0,
        "already_checked_in": False,
        "retry_at": retry_at,
        "seal_until": None,
        "message": "上游今日每日积分尚未同步；01:30 后重试" if retry_at
        else "上游今日每日积分尚未发放",
        "expire_at": None,
    }


# ---------- 每日积分领取（阿里云验证码，浏览器流程） ----------


def load_sync_playwright():
    """延迟导入 playwright；未安装时由调用方降级处理。"""
    from playwright.sync_api import sync_playwright
    return sync_playwright


def find_browser_executable():
    """优先使用系统 chromium / google-chrome；找不到时回退 playwright 自带浏览器。"""
    candidates = [
        os.environ.get("RACCOON_BROWSER_PATH", "").strip(),
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
        "/usr/bin/google-chrome",
        "/usr/bin/google-chrome-stable",
        "/snap/bin/chromium",
        shutil.which("chromium") or "",
        shutil.which("google-chrome") or "",
        shutil.which("chromium-browser") or "",
    ]
    for path in candidates:
        if path and os.path.exists(path):
            return path
    return ""


def normalize_browser_ua(user_agent):
    """把 HeadlessChrome 标记替换成 Chrome，避免 UA 暴露无头模式。"""
    ua = str(user_agent or "").replace("HeadlessChrome/", "Chrome/")
    return ua or BROWSER_UA_FALLBACK


def cookie_domain_for(host):
    host = (host or "").strip().lower()
    if not host:
        return ""
    if host.startswith("."):
        return host
    parts = host.split(".")
    if len(parts) >= 3:
        return "." + ".".join(parts[-2:])
    return "." + host


def build_browser_cookies(token, origin=None):
    """注入登录 cookie（主站与 community 共用主域，domain=.主域 即可覆盖）。"""
    token = strip_bearer(token)
    host = urlparse(origin or ORIGIN).hostname or ""
    domain = cookie_domain_for(host)
    cookies = []
    for name in ("raccoon_token", "xhx_token"):
        cookie = {"name": name, "value": token, "path": "/",
                  "secure": True, "sameSite": "Lax"}
        if domain:
            cookie["domain"] = domain
        cookies.append(cookie)
    return cookies


_SLIDER_RECT_JS = """() => {
  const s = document.getElementById('aliyunCaptcha-sliding-slider');
  const w = document.getElementById('aliyunCaptcha-sliding-wrapper');
  if (!s || !w) return null;
  const sr = s.getBoundingClientRect();
  const wr = w.getBoundingClientRect();
  if (sr.width <= 0 || sr.height <= 0 || wr.width <= 0) return null;
  if (getComputedStyle(s).display === 'none') return null;
  return {sx: sr.x, sy: sr.y, sw: sr.width, sh: sr.height,
          wx: wr.x, wy: wr.y, ww: wr.width, wh: wr.height};
}"""

_POPUP_TEXT_JS = """() => String((document.getElementById('aliyunCaptcha-window-popup') || {}).innerText || '')"""


def slider_rect(page):
    try:
        return page.evaluate(_SLIDER_RECT_JS)
    except Exception:
        return None


def popup_text(page):
    try:
        return page.evaluate(_POPUP_TEXT_JS) or ""
    except Exception:
        return ""


def page_dom_snippet(page, limit=600):
    try:
        text = page.evaluate("() => (document.body && document.body.innerText) || ''")
        return " ".join(str(text or "").split())[:limit]
    except Exception:
        return ""


def warm_up_mouse(page):
    """验证码出现前先做几次随机鼠标移动，避免轨迹过于机械。"""
    try:
        size = page.viewport_size or {}
        width = size.get("width") or 1366
        height = size.get("height") or 900
        for _ in range(random.randint(3, 5)):
            page.mouse.move(random.uniform(80, max(120, width - 80)),
                            random.uniform(80, max(120, height - 80)),
                            steps=random.randint(6, 14))
            time.sleep(random.uniform(0.06, 0.18))
    except Exception:
        pass


def drag_captcha_slider(page, rect):
    """拟人拖动阿里云滑块到轨道最右端：位移 = 容器宽 - 滑块宽。"""
    sx = rect["sx"] + rect["sw"] * random.uniform(0.48, 0.58)
    sy = rect["sy"] + rect["sh"] * random.uniform(0.48, 0.58)
    total = (rect["wx"] + rect["ww"] - rect["sw"]) - rect["sx"]
    page.mouse.move(sx, sy)
    time.sleep(random.uniform(0.14, 0.24))
    page.mouse.down()
    time.sleep(random.uniform(0.07, 0.12))
    steps = random.randint(52, 68)
    duration = random.uniform(0.90, 1.25)
    for index in range(1, steps + 1):
        ratio = index / steps
        eased = 0.5 - 0.5 * math.cos(math.pi * ratio)
        x = sx + total * eased + random.uniform(-0.8, 0.8)
        y = sy + math.sin(ratio * math.pi * 3) * 1.1 + random.uniform(-0.7, 0.7)
        page.mouse.move(x, y)
        time.sleep(max(0.001, duration / steps * random.uniform(0.55, 1.55)))
    for _ in range(random.randint(2, 4)):
        page.mouse.move(sx + total + random.uniform(-0.3, 0.3),
                        sy + random.uniform(-0.3, 0.3))
        time.sleep(random.uniform(0.02, 0.05))
    time.sleep(random.uniform(0.15, 0.28))
    page.mouse.up()


def dismiss_blocking_notices(page):
    """点掉「我知道了」等引导遮罩，避免拦截「领取积分」按钮。"""
    clicked = 0
    try:
        buttons = page.get_by_role("button", name="我知道了", exact=True)
        total = min(buttons.count(), 4)
    except Exception:
        return 0
    for index in range(total):
        try:
            button = buttons.nth(index)
            if not button.is_visible():
                continue
            box = button.bounding_box()
            if not box:
                continue
            page.mouse.click(box["x"] + box["width"] / 2,
                             box["y"] + box["height"] / 2)
            page.wait_for_timeout(450)
            clicked += 1
        except Exception:
            continue
    return clicked


def click_claim_button(page, button):
    """用真实鼠标事件点击「领取积分」。"""
    for _ in range(3):
        try:
            target = button.first
            target.scroll_into_view_if_needed(timeout=2000)
            box = target.bounding_box()
            if box and box["width"] > 0 and box["height"] > 0:
                x = box["x"] + box["width"] * random.uniform(0.35, 0.65)
                y = box["y"] + box["height"] * random.uniform(0.35, 0.65)
                page.mouse.move(x - random.uniform(40, 120),
                                y - random.uniform(20, 60),
                                steps=random.randint(4, 8))
                page.wait_for_timeout(random.randint(60, 140))
                page.mouse.move(x, y, steps=random.randint(4, 9))
                page.wait_for_timeout(random.randint(50, 110))
                page.mouse.down()
                page.wait_for_timeout(random.randint(40, 90))
                page.mouse.up()
                return True
        except Exception:
            pass
        page.wait_for_timeout(400)
    return False


def try_click_refresh(page):
    """滑块验证失败后点阿里云刷新按钮换一题。"""
    try:
        refresh = page.locator("#aliyunCaptcha-sliding-refresh")
        if refresh.is_visible():
            box = refresh.bounding_box()
            if box:
                page.mouse.click(box["x"] + box["width"] / 2,
                                 box["y"] + box["height"] / 2)
                return True
    except Exception:
        pass
    return False


def interpret_daily_claim_response(code, data=None, biz_code="", message=""):
    """把 daily-claim 响应码归一成 ok / status / message。"""
    data = data if isinstance(data, dict) else {}
    try:
        code = int(code)
    except Exception:
        code = None
    if code == 0:
        granted = positive_number(data.get("granted_points")) or 0
        if data.get("status") == "claimed" or granted:
            return {"ok": True, "status": "claimed", "granted_points": int(granted),
                    "message": "浏览器领取成功"}
        return {"ok": False, "status": "failed",
                "message": "daily-claim 返回成功但状态异常：%s" % (data.get("status") or "unknown")}
    if code == DAILY_CLAIM_ALREADY:
        return {"ok": True, "status": "already_claimed", "granted_points": 0,
                "message": "今日每日积分已领"}
    if code == DAILY_CLAIM_PROCESSING:
        return {"ok": False, "status": "processing", "granted_points": 0,
                "message": "每日积分领取处理中，请稍后核对"}
    if code == DAILY_CLAIM_CAPTCHA_INVALID:
        return {"ok": False, "status": "captcha_invalid", "granted_points": 0,
                "message": "阿里云滑块验证未通过（1000201），请稍后重试或手动领取"}
    if code == 1000202:
        return {"ok": False, "status": "captcha_unavailable", "granted_points": 0,
                "message": "验证码服务不可用（1000202）"}
    if code in (1000203, 1000207):
        return {"ok": False, "status": "expired", "granted_points": 0,
                "message": "领取凭证无效或已过期（%s）" % code}
    if code == 1000206:
        return {"ok": False, "status": "failed", "granted_points": 0,
                "message": "每日积分领取失败（1000206）"}
    return {"ok": False, "status": "failed", "granted_points": 0,
            "message": "每日积分领取失败：%s %s" % (biz_code or "", message or "")}


def claim_daily_with_browser(token, credentials=None, timeout=None, origin=None):
    """打开官网工作台 → 点「领取积分」→ 拖阿里云滑块 → 页面自己提交 daily-claim。

    返回 dict：ok / status / code / biz_code / message / granted_points / drags / responses。
    """
    timeout = BROWSER_CLAIM_TIMEOUT if timeout is None else timeout
    site = (origin or ORIGIN).rstrip("/")
    token = strip_bearer(token)
    result = {"ok": False, "status": "failed", "code": None, "biz_code": "",
              "message": "", "granted_points": 0, "drags": 0,
              "responses": [], "error": ""}
    try:
        sync_playwright = load_sync_playwright()
    except Exception as error:
        result.update(
            status="unavailable",
            message="未安装 playwright，跳过浏览器领取"
                    "（pip install playwright && playwright install chromium）",
            error=str(error)[:200])
        return result
    try:
        with sync_playwright() as playwright:
            launch_kwargs = {"headless": True, "args": list(BROWSER_LAUNCH_ARGS)}
            executable = find_browser_executable()
            if executable:
                launch_kwargs["executable_path"] = executable
            try:
                browser = playwright.chromium.launch(**launch_kwargs)
            except Exception as error:
                result.update(
                    status="unavailable",
                    message="Chromium 启动失败，跳过浏览器领取：%s" % str(error)[:160],
                    error=str(error)[:300])
                return result
            try:
                return _run_browser_claim(browser, token, site, timeout, result)
            finally:
                try:
                    browser.close()
                except Exception:
                    pass
    except Exception as error:
        result.update(status="failed",
                      message="浏览器领取异常：%s" % str(error)[:200],
                      error=str(error)[:300])
        return result


def _run_browser_claim(browser, token, site, timeout, result):
    probe = browser.new_page()
    try:
        user_agent = normalize_browser_ua(probe.evaluate("navigator.userAgent"))
    except Exception:
        user_agent = BROWSER_UA_FALLBACK
    finally:
        try:
            probe.close()
        except Exception:
            pass
    context = browser.new_context(
        locale="zh-CN", timezone_id="Asia/Shanghai",
        viewport={"width": 1366, "height": 900}, user_agent=user_agent)
    context.add_init_script(
        "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});")
    context.add_cookies(build_browser_cookies(token, site))
    page = context.new_page()
    page.set_default_timeout(10000)
    responses = result["responses"]

    def on_response(response):
        try:
            path = response.url.split("?", 1)[0]
        except Exception:
            return
        if not path.endswith(DAILY_CLAIM_PATH):
            return
        entry = {"status": response.status, "code": None, "biz_code": "", "message": ""}
        try:
            payload = response.json()
        except Exception:
            payload = {}
        if isinstance(payload, dict):
            entry["code"] = payload.get("code")
            entry["biz_code"] = payload.get("biz_code") or ""
            entry["message"] = payload.get("message") or payload.get("details") or ""
            data = payload.get("data")
            if isinstance(data, dict):
                entry["data"] = {
                    "status": data.get("status"),
                    "granted_points": data.get("granted_points"),
                    "available_points": data.get("available_points"),
                    "points": data.get("points"),
                }
        responses.append(entry)

    page.on("response", on_response)
    try:
        page.goto(site + BROWSER_CLAIM_PATH, wait_until="domcontentloaded", timeout=45000)
    except Exception as error:
        result.update(status="failed",
                      message="打开官网工作台失败：%s" % str(error)[:160],
                      error=str(error)[:300])
        return result
    page.wait_for_timeout(2500)
    if "/login" in page.url:
        result.update(status="auth_expired",
                      message="浏览器被重定向到登录页，登录态可能失效")
        return result
    try:
        page.bring_to_front()
    except Exception:
        pass
    dismiss_blocking_notices(page)
    button = page.get_by_text("领取积分", exact=True)
    found = False
    for _ in range(40):
        try:
            if button.count() > 0:
                found = True
                break
        except Exception:
            pass
        page.wait_for_timeout(300)
    if not found:
        result["dom"] = page_dom_snippet(page)
        result.update(status="no_button",
                      message="官网工作台未找到「领取积分」按钮（可能今日已领或页面改版）")
        return result
    warm_up_mouse(page)
    if not click_claim_button(page, button):
        result["dom"] = page_dom_snippet(page)
        result.update(status="failed", message="点击「领取积分」按钮失败")
        return result

    deadline = time.time() + max(5, timeout)
    drags = 0
    refresh_used = 0
    captcha_retry = 0
    retry_after_count = None
    retry_started_at = None
    last_drag_at = 0.0

    def claim_entries():
        return [entry for entry in responses if entry.get("code") is not None]

    def settled():
        entries = claim_entries()
        if not entries:
            return False
        return entries[-1].get("code") in (0, DAILY_CLAIM_ALREADY, DAILY_CLAIM_PROCESSING)

    while time.time() < deadline:
        page.wait_for_timeout(300)
        if settled():
            break
        entries = claim_entries()
        if entries:
            code = entries[-1].get("code")
            if code == DAILY_CLAIM_CAPTCHA_INVALID:
                if captcha_retry < 1:
                    captcha_retry += 1
                    retry_after_count = len(entries)
                    retry_started_at = time.time()
                    waited = 0
                    while (time.time() < deadline and waited < 12000
                           and not slider_rect(page)):
                        page.wait_for_timeout(400)
                        waited += 400
                    if not slider_rect(page):
                        try_click_refresh(page)
                    last_drag_at = 0.0
                    continue
                if (len(entries) > (retry_after_count or 0)
                        or (retry_started_at and time.time() - retry_started_at > 15)):
                    break
            if code in (1000202, 1000203, 1000206, 1000207):
                break
        rect = slider_rect(page)
        if rect and time.time() - last_drag_at > 2.5 and drags < 3:
            page.wait_for_timeout(600)
            rect = slider_rect(page) or rect
            drag_captcha_slider(page, rect)
            drags += 1
            last_drag_at = time.time()
            for _ in range(20):
                page.wait_for_timeout(450)
                if claim_entries():
                    break
                if "验证失败" in popup_text(page):
                    break
            if claim_entries():
                continue
            if "验证失败" in popup_text(page):
                if refresh_used < 2 and try_click_refresh(page):
                    refresh_used += 1
                    page.wait_for_timeout(800)
                else:
                    page.wait_for_timeout(600)

    result["drags"] = drags
    entries = claim_entries()
    if not entries:
        result["dom"] = page_dom_snippet(page)
        result.update(
            status="timeout",
            message="浏览器领取超时（%ss）：未收到 daily-claim 响应，请稍后重试或手动领取" % timeout)
        return result
    last = entries[-1]
    data = last.get("data") if isinstance(last.get("data"), dict) else {}
    outcome = interpret_daily_claim_response(
        last.get("code"), data, last.get("biz_code") or "", last.get("message") or "")
    result.update(outcome)
    result["code"] = last.get("code")
    result["biz_code"] = last.get("biz_code") or ""
    return result


def handle_daily_point_claim(account, daily_claim):
    """按 setting_info.daily_point_claim 处理今日领取；返回 (ok, message, result) 或 None。"""
    if not isinstance(daily_claim, dict) or daily_claim.get("enabled") is not True:
        return None
    status = str(daily_claim.get("status") or "").strip().lower()
    points = daily_claim.get("points") or 0
    if status == "claimed":
        message = "今日每日积分已领" + (("（%d 积分）" % points) if points else "")
        return True, message, {"ok": True, "status": "already_claimed",
                               "granted_points": 0, "message": message}
    if status != "claimable":
        if not status:
            return None
        return False, "每日积分当前状态：%s" % status, {
            "ok": False, "status": status, "granted_points": 0,
            "message": "每日积分当前状态：%s" % status}
    if not BROWSER_CLAIM:
        message = "今日每日积分待领取（需浏览器过验证码；已用 --no-browser-claim 跳过）"
        return False, message, {"ok": False, "status": "skipped",
                                "granted_points": 0, "message": message}
    result = claim_daily_with_browser(account["token"], account)
    message = result.get("message") or ""
    if result.get("status") == "unavailable":
        log("   ℹ️ 浏览器领取不可用：%s" % message)
    return bool(result.get("ok")), message, result


def verify_daily_claim(token, credentials=None, now=None):
    """领取后回读 setting_info / 余额 / 账单核对。"""
    settings = trigger_daily(token, credentials)
    claim = settings.get("daily_point_claim") or {}
    items = bill_items(token, credentials)
    balance = account_balance(token, credentials)
    today_grant = pick_today_grant(items, now)
    active = pick_active_grants(items, now)
    return {
        "claim": claim,
        "balance": balance.get("available_points"),
        "today_grant": today_grant,
        "active_grants": len(active),
        "claimed": claim.get("status") == "claimed" or today_grant is not None,
    }


def fetch_task_center(token, credentials=None):
    """积分任务页（/events/tasks）：新人任务 / 受邀专属任务 / 邀请信息。"""
    response = request("GET", ORIGIN + TASKS_PATH, headers=desktop_headers(token, credentials),
                       timeout=20, retries=2)
    payload = json_of(response)
    if response.status_code in (401, 403) or payload.get("code") == 200003:
        raise AuthExpired("登录状态失效，请重新登录（或用 refresh_token 自动续期）")
    if response.status_code != 200:
        raise RuntimeError("tasks 返回 HTTP %s" % response.status_code)
    data = unwrap_api(payload)
    if not isinstance(data, dict):
        raise RuntimeError("tasks 响应缺少 data 对象")
    return data


def summarize_task_center(data):
    states = []
    for key in ("new_user_task_states", "invitee_task_states"):
        value = data.get(key)
        if isinstance(value, list):
            states.extend(item for item in value if isinstance(item, dict))
    done = [item for item in states if str(item.get("status")) == "completed"]
    pending = [
        item for item in states
        if str(item.get("status")) not in ("completed", "expired", "not_eligible", "risk_revoked")
    ]
    invite = data.get("invite") if isinstance(data.get("invite"), dict) else {}
    parts = ["积分任务 %d/%d" % (len(done), len(states))]
    if pending:
        parts.append("待完成：" + "、".join(str(item.get("key") or "?") for item in pending))
    if invite.get("invite_code"):
        parts.append("邀请码 %s" % invite.get("invite_code"))
    return "；".join(parts), pending


def send_active_chat(token, credentials=None, model=None):
    """发一条最小对话，用于 7 日活跃任务（有效使用；登录/刷新/访问不算）。"""
    headers = desktop_headers(token, credentials)
    headers["Content-Type"] = "application/json"
    body = {
        "model": model or ACTIVE_CHAT_MODEL,
        "messages": [{"role": "user", "content": "只回复 OK"}],
        "stream": False,
        "max_tokens": 16,
    }
    response = request("POST", ORIGIN + CHAT_PATH, headers=headers, body=body, timeout=60, retries=1)
    return response.status_code == 200


def community_request(method, path, token, body=None, timeout=20):
    headers = {
        "Authorization": "Bearer %s" % strip_bearer(token),
        "Accept": "application/json",
    }
    return request(method, COMMUNITY_ORIGIN + path, headers=headers, body=body, timeout=timeout, retries=2)


def run_winter_event(token):
    """21 天打卡挑战（community 2026-winter）：同意规则 → 读日历 → 补签 → 领里程碑奖励。"""
    summary = {
        "consent": None,
        "checked_days": 0,
        "makeup": [],
        "rewards_claimed": [],
        "lottery": [],
        "draw_count": 0,
        "nut_balance": 0,
        "total_checkin_days": 0,
        "errors": [],
    }
    consent_resp = community_request("GET", WINTER_CONSENT_PATH, token)
    consent_payload = json_of(consent_resp)
    consent_data = consent_payload.get("data") if isinstance(consent_payload.get("data"), dict) else {}
    accepted = consent_data.get("accepted")
    if accepted is False:
        accept_resp = community_request("POST", WINTER_CONSENT_PATH, token, body={"accepted": True})
        accept_payload = json_of(accept_resp)
        accept_data = accept_payload.get("data") if isinstance(accept_payload.get("data"), dict) else {}
        accepted = accept_data.get("accepted") is True
    summary["consent"] = accepted

    calendar_resp = community_request("GET", WINTER_CALENDAR_PATH, token)
    calendar_payload = json_of(calendar_resp)
    calendar_data = calendar_payload.get("data") if isinstance(calendar_payload.get("data"), dict) else {}
    cycles = calendar_data.get("cycles") if isinstance(calendar_data.get("cycles"), list) else []
    today = beijing_today()
    checked_days = 0
    current_cycle = None
    for cycle in cycles:
        if not isinstance(cycle, dict):
            continue
        for day in cycle.get("days") or []:
            if isinstance(day, dict) and str(day.get("status") or "").startswith("checked"):
                checked_days += 1
        if str(cycle.get("cycle_start") or "") <= today <= str(cycle.get("cycle_end") or ""):
            current_cycle = cycle
    summary["checked_days"] = checked_days

    if current_cycle:
        used = int(current_cycle.get("makeup_used") or 0)
        limit = min(2, int(current_cycle.get("makeup_limit") or 0))
        missed = [
            day.get("date") for day in (current_cycle.get("days") or [])
            if isinstance(day, dict) and day.get("status") == "missed" and day.get("date")
        ]
        for date in missed:
            if used >= limit:
                break
            resp = community_request("POST", WINTER_MAKEUP_PATH, token, body={"target_date": date})
            payload = json_of(resp)
            biz = str(payload.get("biz_code") or payload.get("code") or "")
            data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
            result = str(data.get("result") or "").upper()
            if resp.status_code == 200 and (biz in ("success", "0", "") or payload.get("code") == 0) and result not in ("FAILED",):
                summary["makeup"].append(str(date))
                used += 1
            else:
                message = str(payload.get("message") or biz or ("HTTP %s" % resp.status_code))
                summary["errors"].append("补签 %s 失败：%s" % (date, message))
                if "quota" in message.lower() or "makeup_quota_empty" in message:
                    break

    rewards_resp = community_request("GET", WINTER_REWARDS_PATH, token)
    rewards_payload = json_of(rewards_resp)
    rewards = rewards_payload.get("data") if isinstance(rewards_payload.get("data"), list) else []
    for reward in rewards:
        if not isinstance(reward, dict):
            continue
        if reward.get("available") is not True or reward.get("claimed") is True:
            continue
        reward_id = reward.get("id")
        if reward_id is None:
            continue
        claim_resp = community_request("POST", WINTER_REWARD_CLAIM_PATH % reward_id, token)
        claim_payload = json_of(claim_resp)
        biz = str(claim_payload.get("biz_code") or claim_payload.get("code") or "")
        if claim_resp.status_code == 200 and (biz in ("success", "0", "") or claim_payload.get("code") == 0):
            summary["rewards_claimed"].append(str(reward.get("prize_name") or reward_id))
        else:
            summary["errors"].append(
                "领奖 %s 失败：%s"
                % (reward.get("prize_name") or reward_id, claim_payload.get("message") or biz or claim_resp.status_code)
            )

    # 每周转盘抽奖 + 资产状态（draw_count / nut_balance / total_checkin_days）
    try:
        assets_resp = community_request("GET", WINTER_ASSETS_PATH, token)
        assets_payload = json_of(assets_resp)
        ad = assets_payload.get("data") if isinstance(assets_payload.get("data"), dict) else {}
        summary["draw_count"] = int(ad.get("draw_count") or 0)
        summary["nut_balance"] = int(ad.get("nut_balance") or 0)
        summary["total_checkin_days"] = int(ad.get("total_checkin_days") or 0)
        draws = min(summary["draw_count"], 10)
        for _ in range(draws):
            draw_resp = community_request(
                "POST", WINTER_LOTTERY_DRAW_PATH, token, body={"request_id": str(uuid.uuid4())}
            )
            draw_payload = json_of(draw_resp)
            biz = str(draw_payload.get("biz_code") or draw_payload.get("code") or "")
            if draw_resp.status_code == 200 and (biz in ("success", "0", "") or draw_payload.get("code") == 0):
                dd = draw_payload.get("data") if isinstance(draw_payload.get("data"), dict) else {}
                prize = str(dd.get("prize_name") or dd.get("prize") or dd.get("name") or "").strip()
                summary["lottery"].append(prize or "抽奖成功")
            else:
                summary["errors"].append("抽奖失败：%s" % (draw_payload.get("message") or biz or draw_resp.status_code))
                break
    except Exception:
        pass
    return summary


def do_checkin(account):
    started = time.time()
    daily_claim = None
    if not QUERY_ONLY:
        try:
            call_with_auth(account, lambda acc: visit_page(acc["token"], acc))
        except AuthExpired:
            raise
        except Exception as error:
            log("   ⚠️ 页面访问失败，继续核对每日积分: %s" % error)
        call_with_auth(account, lambda acc: account_balance(acc["token"], acc))
        try:
            settings = call_with_auth(account, lambda acc: trigger_daily(acc["token"], acc))
            daily_claim = settings.get("daily_point_claim")
        except AuthExpired:
            raise
        except Exception as error:
            log("   ⚠️ 每日积分领取状态读取失败，继续按账单核对: %s" % error)

    daily_ok = False
    daily_message = ""
    daily_result = None
    if not QUERY_ONLY and daily_claim is not None:
        try:
            handled = handle_daily_point_claim(account, daily_claim)
        except AuthExpired:
            raise
        except Exception as error:
            handled = (False, "每日积分浏览器领取异常：%s" % error, None)
        if handled is not None:
            daily_ok, daily_message, daily_result = handled
            log("   ℹ️ %s" % daily_message)
            if (str(daily_claim.get("status") or "").lower() == "claimable"
                    and daily_result
                    and daily_result.get("status") in (
                        "claimed", "already_claimed", "processing")):
                try:
                    verified = verify_daily_claim(account["token"], account)
                    daily_result["verify"] = verified
                    if verified.get("claimed"):
                        daily_ok = True
                    log("   🔎 领取回读：status=%s daily_grant=%s 余额=%s" % (
                        verified.get("claim", {}).get("status"),
                        "有" if verified.get("today_grant") else "无",
                        verified.get("balance")))
                except Exception as error:
                    log("   ⚠️ 领取后回读核对失败: %s" % error)

    items = call_with_auth(account, lambda acc: bill_items(acc["token"], acc))
    decision = checkin_result(items, started)
    parts = [decision["message"]]
    if daily_ok and not decision["ok"]:
        points = int((daily_result or {}).get("granted_points") or
                     (daily_claim or {}).get("points") or 0)
        if (daily_result or {}).get("status") == "claimed":
            parts = [("每日积分 +%d（浏览器领取成功）" % points) if points
                     else "每日积分领取成功"]
        elif daily_message:
            parts = [daily_message]
        else:
            parts = ["每日积分已领取"]
    elif daily_message:
        parts.append(daily_message)

    if not QUERY_ONLY and ONBOARDING:
        try:
            parts.extend(claim_onboarding(account))
        except Exception as error:
            parts.append("新手奖励领取异常：%s" % error)

    if not QUERY_ONLY and TASK_CENTER:
        try:
            data = call_with_auth(account, lambda acc: fetch_task_center(acc["token"], acc))
            text, pending = summarize_task_center(data)
            parts.append(text)
            if ACTIVE_CHAT and any(str(item.get("key")) == "active_7d" for item in pending):
                try:
                    sent = call_with_auth(account, lambda acc: send_active_chat(acc["token"], acc))
                    if sent:
                        refreshed = call_with_auth(account, lambda acc: fetch_task_center(acc["token"], acc))
                        text2, _ = summarize_task_center(refreshed)
                        parts.append("活跃对话已发送；" + text2)
                except Exception as error:
                    parts.append("活跃对话失败：%s" % error)
        except Exception as error:
            parts.append("任务中心异常：%s" % error)

    if not QUERY_ONLY and WINTER_EVENT:
        try:
            winter = run_winter_event(account["token"])
            bits = []
            if winter.get("checked_days"):
                bits.append("已打卡 %d 天" % winter["checked_days"])
            if winter.get("makeup"):
                bits.append("补签 " + "、".join(winter["makeup"]))
            if winter.get("rewards_claimed"):
                bits.append("打卡奖励 " + "、".join(winter["rewards_claimed"]))
            if winter.get("lottery"):
                bits.append("转盘抽奖 " + "、".join(winter["lottery"]))
            elif winter.get("draw_count"):
                bits.append("待抽奖 %d 次" % winter["draw_count"])
            if winter.get("errors"):
                bits.append("；".join(winter["errors"][:2]))
            parts.append("21天打卡：" + ("；".join(bits) if bits else "暂无进度"))
        except Exception as error:
            parts.append("21天打卡异常：%s" % error)
    return decision["ok"] or daily_ok, "；".join(parts)


# ---------- 推送 ----------

def post_json(url, payload, timeout=20):
    session = requests.Session()
    session.trust_env = False
    return session.post(url, json=payload, timeout=timeout, verify=False)


def _env(name):
    return os.environ.get(name, "").strip()


def notify_pushplus(title, content):
    token = _env("PUSHPLUS_TOKEN")
    if not token:
        return False
    try:
        text = (content[:18000] + "\n...(已截断)") if len(content) > 18000 else content
        answer = post_json("https://www.pushplus.plus/send",
                           {"token": token, "title": title, "content": text, "template": "txt"})
        return str(json_of(answer).get("code")) == "200"
    except Exception:
        return False


def notify_bark(title, content):
    endpoint = _env("BARK_URL").rstrip("/")
    if not endpoint:
        return False
    try:
        answer = post_json(endpoint, {"title": title, "body": content, "group": "小浣熊"})
        return json_of(answer).get("code") == 200
    except Exception:
        return False


def notify_wecom(title, content):
    hook = _env("WECOM_WEBHOOK")
    if not hook:
        return False
    if not hook.startswith("http"):
        hook = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=" + hook
    try:
        answer = post_json(hook, {"msgtype": "text",
                                  "text": {"content": ("%s\n%s" % (title, content))[:2000]}})
        return json_of(answer).get("errcode") == 0
    except Exception:
        return False


def notify_dingtalk(title, content):
    hook = _env("DINGTALK_WEBHOOK")
    if not hook:
        return False
    try:
        secret = _env("DINGTALK_SECRET")
        if secret:
            stamp = str(int(time.time() * 1000))
            digest = hmac.new(secret.encode(), ("%s\n%s" % (stamp, secret)).encode(),
                              hashlib.sha256).digest()
            hook += ("&" if "?" in hook else "?") + "timestamp=%s&sign=%s" % (
                stamp, requests.utils.quote(base64.b64encode(digest)))
        answer = post_json(hook, {"msgtype": "text",
                                  "text": {"content": "%s\n%s" % (title, content)}})
        return json_of(answer).get("errcode") == 0
    except Exception:
        return False


def notify_ql(title, content):
    try:
        from notify import send as panel_send
        panel_send(title, content)
        return True
    except Exception:
        pass
    endpoint = _env("QL_URL").rstrip("/")
    token = _env("QL_TOKEN")
    if not endpoint or not token:
        return False
    try:
        session = requests.Session()
        session.trust_env = False
        answer = session.post(endpoint + "/api/system/notify?token=" + token,
                              json={"title": title, "content": content}, timeout=15, verify=False)
        return str(json_of(answer).get("code")) in ("0", "200")
    except Exception:
        return False


def notify_all(title, content):
    handlers = (notify_pushplus, notify_bark, notify_wecom, notify_dingtalk, notify_ql)
    if not any(handler(title, content) for handler in handlers):
        log("（未配置推送渠道，本次只记录日志）")


# ---------- 账号解析与主流程 ----------

def parse_accounts(raw):
    accounts = []
    for index, line in enumerate(split_accounts(raw), 1):
        parts = [part.strip() for part in line.split("|")]
        office_identity = ""
        if len(parts) >= 4:
            note, token, refresh, office_identity = parts[:4]
        elif len(parts) == 3:
            note, token, refresh = parts[0], parts[1], parts[2]
        elif len(parts) == 2:
            note, token, refresh = parts[0], parts[1], ""
        else:
            note, token, refresh = "账号%d" % index, parts[0], ""
        token = strip_bearer(token)
        if token:
            account = {"note": note or ("账号%d" % index), "token": token,
                       "refresh": strip_bearer(refresh),
                       "office_identity": office_identity}
            account["_key"] = account_store_key(account, index)
            accounts.append(account)
    return accounts


def unwrap_api(payload):
    """服务端统一包 {code, data}：code 非 0 抛错，data 非空取 data。"""
    if not isinstance(payload, dict):
        return {}
    code = payload.get("code")
    if isinstance(code, int) and code != 0:
        message = payload.get("message") or payload.get("msg") or ("返回异常 code=%s" % code)
        raise RuntimeError(str(message))
    data = payload.get("data")
    if isinstance(data, dict):
        return data
    return payload


def beijing_today():
    """北京时间（UTC+8）的今天；上游自然日以北京零点切分。"""
    return datetime.now(BEIJING).strftime("%Y-%m-%d")


def state_file_path():
    override = os.environ.get("RACCOON_STATE_FILE", "").strip()
    if override:
        return override
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "raccoon_onboarding.json")


def account_state_key(token):
    """用 token 的哈希做台账键，文件里不落 token 明文。"""
    return hashlib.sha256(strip_bearer(token).encode("utf-8")).hexdigest()[:16]


class AuthExpired(RuntimeError):
    """登录态失效（HTTP 401 / 业务码 200003），可用 refresh_token 尝试续期。"""


def token_store_path():
    override = os.environ.get("RACCOON_TOKEN_FILE", "").strip()
    if override:
        return override
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), TOKEN_STORE_NAME)


def load_token_store():
    try:
        with open(token_store_path(), "r", encoding="utf-8") as handle:
            data = json.load(handle)
        if isinstance(data, dict) and isinstance(data.get("accounts"), dict):
            return data
    except Exception:
        pass
    return {"version": 1, "accounts": {}}


def save_token_store(state):
    path = token_store_path()
    try:
        folder = os.path.dirname(os.path.abspath(path))
        if folder and not os.path.isdir(folder):
            os.makedirs(folder)
        temp = path + ".tmp"
        with open(temp, "w", encoding="utf-8") as handle:
            json.dump(state, handle, ensure_ascii=False, indent=2, sort_keys=True)
        os.replace(temp, path)
        return True
    except Exception as error:
        log("   ⚠️ 续期缓存写入失败: %s" % error)
        return False


def jwt_exp(token):
    """JWT 的 exp（秒）；读不到返回 0。"""
    try:
        parts = strip_bearer(token).split(".")
        pad = parts[1] + "=" * (-len(parts[1]) % 4)
        payload = json.loads(base64.urlsafe_b64decode(pad))
        exp = payload.get("exp")
        if isinstance(exp, (int, float)):
            return float(exp)
        if isinstance(exp, str) and exp.strip():
            return float(exp.strip())
    except Exception:
        pass
    return 0.0


def account_store_key(account, index):
    """续期缓存的稳定键：备注 + 序号（token 每次续期都会变，不能拿它当键）。"""
    raw = "%s#%d" % (account.get("note") or "", index or 0)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def refresh_candidates(account):
    """可尝试的 refresh_token：本地缓存（最新一份）在前，环境变量里的在后。"""
    out = []
    entry = load_token_store()["accounts"].get(account.get("_key") or "")
    if isinstance(entry, dict) and entry.get("refresh"):
        out.append(str(entry["refresh"]).strip())
    if account.get("refresh"):
        out.append(str(account["refresh"]).strip())
    seen = set()
    result = []
    for item in out:
        if item and item not in seen:
            seen.add(item)
            result.append(item)
    return result


def refresh_account(account):
    """用 refresh_token 换新 access；refresh 轮换时一并落盘。"""
    candidates = refresh_candidates(account)
    if not candidates:
        raise AuthExpired("没有 refresh_token，无法自动续期；请用 raccoon_login.py 重新登录")
    last_error = None
    for refresh in candidates:
        response = request("POST", ORIGIN + REFRESH_PATH,
                           headers={"Content-Type": "application/json", "Accept": "application/json"},
                           body={"refresh_token": refresh}, timeout=20, retries=2)
        payload = json_of(response)
        code = payload.get("code")
        if response.status_code in (401, 403) or code == 200003:
            last_error = AuthExpired("refresh_token 已失效，请用 raccoon_login.py 重新登录")
            continue
        if response.status_code != 200 or code not in (0, None):
            message = first_text(payload.get("message"), payload.get("details"), payload.get("msg")) \
                or ("HTTP %s" % response.status_code)
            raise RuntimeError("续期失败：%s" % message)
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        access = first_text(data.get("access_token"))
        if not access:
            raise RuntimeError("续期响应缺少 access_token")
        new_refresh = first_text(data.get("refresh_token")) or refresh
        account["token"] = access
        account["refresh"] = new_refresh
        state = load_token_store()
        state["accounts"][account.get("_key") or account_state_key(access)] = {
            "access": access,
            "refresh": new_refresh,
            "updated": int(time.time() * 1000),
        }
        save_token_store(state)
        log("   🔄 登录态已续期（access 2~3 小时有效，refresh 已滚动保存）")
        return True
    raise last_error or RuntimeError("续期失败")


def ensure_token_fresh(account):
    """临期（5 分钟内）主动续期；已过期且无 RT 时直接报失效。"""
    exp = jwt_exp(account.get("token") or "")
    if not exp:
        return
    if exp - time.time() > REFRESH_LEAD_SECONDS:
        return
    if account.get("refresh") or load_token_store()["accounts"].get(account.get("_key") or ""):
        refresh_account(account)
    elif exp <= time.time():
        raise AuthExpired("access_token 已过期（约 2~3 小时有效），请用 raccoon_login.py 重新登录")


def call_with_auth(account, fn):
    """先做临期续期；遇到 401/200003 时用 refresh_token 续期并重试一次。"""
    ensure_token_fresh(account)
    try:
        return fn(account)
    except AuthExpired:
        refresh_account(account)
        return fn(account)


def load_onboarding_state():
    try:
        with open(state_file_path(), "r", encoding="utf-8") as handle:
            data = json.load(handle)
        if isinstance(data, dict) and isinstance(data.get("accounts"), dict):
            return data
    except Exception:
        pass
    return {"version": 1, "accounts": {}}


def save_onboarding_state(state):
    path = state_file_path()
    try:
        folder = os.path.dirname(os.path.abspath(path))
        if folder and not os.path.isdir(folder):
            os.makedirs(folder)
        temp = path + ".tmp"
        with open(temp, "w", encoding="utf-8") as handle:
            json.dump(state, handle, ensure_ascii=False, indent=2, sort_keys=True)
        os.replace(temp, path)
        return True
    except Exception as error:
        log("   ⚠️ 新手奖励台账写入失败: %s" % error)
        return False


def mobile_headers(token, credentials=None):
    headers = {
        "Authorization": "Bearer %s" % strip_bearer(token),
        "X-Client-Platform": "app-android",
        "X-Client-Version": "v1.0.3",
        "Accept": "application/json",
    }
    org_code = credential_org_code(credentials)
    if org_code:
        headers["X-Org-Code"] = org_code
    return headers


def grant_login_points(token, mobile=False, credentials=None):
    """打一次首登奖励端点（幂等）；两端只差客户端身份头与路径。"""
    headers = (mobile_headers(token, credentials) if mobile
               else desktop_headers(token, credentials))
    path = MOBILE_GRANT_PATH if mobile else GRANT_PATH
    response = request("POST", ORIGIN + path, headers=headers, body={}, timeout=20, retries=1)
    payload = json_of(response)
    if response.status_code in (401, 403) or payload.get("code") == 200003:
        raise AuthExpired("登录状态失效，请重新登录（或用 refresh_token 自动续期）")
    if response.status_code != 200:
        raise RuntimeError("登录奖励接口返回 HTTP %s" % response.status_code)
    return unwrap_api(payload)


def claim_onboarding(account):
    """领取两条一次性登录奖励；台账里结算过的不发请求也不提示。"""
    state = load_onboarding_state()
    key = account_state_key(account["token"])
    ledger = state["accounts"].get(key)
    if not isinstance(ledger, dict):
        ledger = {}
    messages = []
    changed = False
    for task in ONBOARDING_TASKS:
        if ledger.get(task["key"]):
            continue
        try:
            data = call_with_auth(
                account,
                lambda acc, m=task["mobile"]: grant_login_points(
                    acc["token"], mobile=m, credentials=acc),
            )
        except Exception as error:
            messages.append("%s领取失败（%s）" % (task["title"], error))
            continue
        granted = data.get("granted") is True
        ledger[task["key"]] = int(time.time() * 1000)
        changed = True
        if granted:
            points = 0
            popup = data.get("popup")
            if isinstance(popup, dict):
                try:
                    points = int(popup.get("points") or 0)
                except Exception:
                    points = 0
            if points <= 0:
                points = ONBOARDING_NOMINAL_POINTS
            messages.append("%s +%d" % (task["title"], points))
        else:
            log("   ℹ️ %s此前已发放，跳过重复领取" % task["title"])
    if changed:
        state["accounts"][key] = ledger
        save_onboarding_state(state)
    return messages


def main():
    global ONLY, QUERY_ONLY, NO_NOTIFY, ONBOARDING, TASK_CENTER, WINTER_EVENT, ACTIVE_CHAT, BROWSER_CLAIM
    args = sys.argv[1:]
    if "--query" in args:
        QUERY_ONLY = True
    if "--no-notify" in args:
        NO_NOTIFY = True
    if "--skip-onboarding" in args:
        ONBOARDING = False
    if "--skip-tasks" in args:
        TASK_CENTER = False
    if "--skip-winter" in args:
        WINTER_EVENT = False
    if "--active-chat" in args:
        ACTIVE_CHAT = True
    if "--no-browser-claim" in args:
        BROWSER_CLAIM = False
    if "--only" in args:
        try:
            ONLY = int(args[args.index("--only") + 1])
        except Exception:
            ONLY = None

    accounts = parse_accounts(os.environ.get("RACCOON_TOKENS", ""))
    if not accounts:
        log("❌ 未配置 RACCOON_TOKENS（每条: token / 备注|token / 备注|token|refresh_token）")
        return

    log("╔════════════════════════════════════╗")
    log("║ 🐻 小浣熊 每日签到                 ║")
    log("╚════════════════════════════════════╝")
    log("👥 账号数: %d  站点: %s" % (len(accounts), ORIGIN))
    with_rt = sum(1 for account in accounts if account.get("refresh"))
    if with_rt:
        log("🔁 refresh_token 自动续期: %d/%d 个账号已启用" % (with_rt, len(accounts)))
    else:
        log("ℹ️ 未带 refresh_token：access 约 2~3 小时有效，过期后需用 raccoon_login.py 重新登录")

    report = []
    for index, account in enumerate(accounts, 1):
        if ONLY and index != ONLY:
            continue
        log("👤 [%d] %s  token=%s  身份=%s" % (
            index, account["note"], mask(account["token"]),
            account_identity_label(account)))
        try:
            success, message = do_checkin(account)
            log("   %s %s" % ("✅" if success else "ℹ️", message))
            report.append("账号%d %s: %s %s" % (index, account["note"], "✅" if success else "ℹ️", message))
        except Exception as error:
            log("   ❌ 异常: %s" % error)
            report.append("账号%d %s: ❌ %s" % (index, account["note"], error))
        time.sleep(1.5)

    summary = "🐻 小浣熊签到报告\n" + "\n".join(report) + "\n🕐 " + time.strftime("%Y-%m-%d %H:%M")
    log(summary)
    if not NO_NOTIFY:
        notify_all("🐻 小浣熊签到报告", summary)


if __name__ == "__main__":
    main()
