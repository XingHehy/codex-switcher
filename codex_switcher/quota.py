import http.client
import json
import math
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta, timezone
from urllib.parse import urlsplit

from .storage import Error, check

WINDOWS = ("5h", "7d")
USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
_WINDOW_SECONDS = {18000: "5h", 604800: "7d"}
TZ_CN = timezone(timedelta(hours=8))


class UnauthorizedError(Error):
    """Raised when the live usage endpoint rejects credentials with HTTP 401."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def timestamp(value):
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value).timestamp()
        except (ValueError, OverflowError, OSError):
            try:
                value = float(value)
            except ValueError:
                return None
    if type(value) in (int, float) and 0 <= value < 1e15 and math.isfinite(value):
        return value / 1000 if value >= 1e11 else value


def parse(payload):
    check(isinstance(payload, dict) and isinstance(payload.get("providers"), dict),
          "额度文件缺失或无效")
    gpt = payload["providers"].get("gpt")
    check(isinstance(gpt, dict) and gpt.get("ok") is True
          and isinstance(gpt.get("windows"), list), "GPT 额度不可用")
    windows = {}
    for item in gpt["windows"]:
        if not isinstance(item, dict) or item.get("name") not in WINDOWS:
            continue
        pct = item.get("remaining_pct")
        if pct is None and type(item.get("used_pct")) in (float, int):
            pct = 100 - item["used_pct"]
        check(type(pct) in (int, float) and 0 <= pct <= 100, "额度比例无效")
        windows[item["name"]] = dict(remaining_pct=pct, resets_at=timestamp(item.get("resets_at")))
    check(windows, "无有效额度窗口")
    plan = gpt.get("plan")
    return gpt.get("key"), dict(plan=plan if isinstance(plan, str) else None,
                                fetched_at=timestamp(gpt.get("fetched_at")), windows=windows)


def parse_live(payload, now=None):
    check(isinstance(payload, dict), "额度响应格式无效")
    rl = payload.get("rate_limit")
    check(isinstance(rl, dict), "额度响应缺少 rate_limit")
    now = time.time() if now is None else now
    raw_items = [(slot, rl.get(key)) for slot, key in (("5h", "primary_window"), ("7d", "secondary_window"))
                 if isinstance(rl.get(key), dict)]
    windows = {}
    unmatched = []
    for fallback, item in raw_items:
        name = _WINDOW_SECONDS.get(item.get("limit_window_seconds"))
        if name and name not in windows:
            windows[name] = item
        else:
            unmatched.append((fallback, item))
    for fallback, item in unmatched:
        if fallback not in windows:
            windows[fallback] = item
    parsed = {}
    for name, item in windows.items():
        used = item.get("used_percent")
        check(type(used) in (int, float) and math.isfinite(used), "额度比例无效")
        remaining = round(max(0.0, min(100.0, 100.0 - used)), 2)
        resets_at = timestamp(item.get("reset_at"))
        if resets_at is None:
            after = item.get("reset_after_seconds")
            if type(after) in (int, float) and math.isfinite(after) and after >= 0:
                resets_at = now + after
        parsed[name] = dict(remaining_pct=remaining, resets_at=resets_at)
    limit_reached = bool(rl.get("limit_reached") or rl.get("allowed") is False)
    check(parsed or limit_reached, "无有效额度窗口")
    plan = payload.get("plan_type")
    return dict(plan=plan if isinstance(plan, str) else None,
                fetched_at=now, windows=parsed, limit_reached=limit_reached)


def fetch_live(auth, usage_url=USAGE_URL, timeout=15):
    url = urlsplit(usage_url)
    local = url.scheme == "http" and url.hostname == "127.0.0.1"
    check((url.scheme == "https" or local) and url.hostname and not url.username
          and not url.query and not url.fragment, "额度接口地址无效")
    tokens = auth.get("tokens") if isinstance(auth, dict) else None
    access_token = tokens.get("access_token") if isinstance(tokens, dict) else None
    account_id = tokens.get("account_id") if isinstance(tokens, dict) else None
    check(isinstance(access_token, str) and access_token.strip()
          and isinstance(account_id, str) and account_id.strip(), "缺少访问凭据")
    headers = {
        "Authorization": "Bearer " + access_token,
        "ChatGPT-Account-Id": account_id,
        "Accept": "application/json",
        "User-Agent": "codex-cli",
        "Connection": "close",
    }
    request = urllib.request.Request(usage_url, headers=headers, method="GET")
    handlers = [_NoRedirect(), urllib.request.ProxyHandler({})] if local else [_NoRedirect()]
    opener = urllib.request.build_opener(*handlers)
    payload = None
    for attempt in range(2):
        try:
            with opener.open(request, timeout=timeout) as response:
                check(response.status == 200, "额度接口返回异常")
                payload = json.loads(response.read(1024 * 1024))
            break
        except urllib.error.HTTPError as exc:
            code = exc.code
            exc.close()
            if code == 401:
                raise UnauthorizedError("额度接口鉴权失败，请检查登录状态") from None
            raise Error(f"额度接口返回异常 (HTTP {code})") from None
        except (OSError, http.client.HTTPException, urllib.error.URLError):
            if attempt == 0:
                time.sleep(0.4)
                continue
            raise Error("额度接口请求失败，请检查网络连接") from None
        except ValueError:
            raise Error("额度响应格式无效") from None
    return parse_live(payload)


def blocked(windows, thresholds, now, limit_reached=False):
    hits = [name for name, w in windows.items()
            if name in thresholds and w["remaining_pct"] <= thresholds[name]
            and (w["resets_at"] is None or now < w["resets_at"])]
    if limit_reached and not hits:
        if not windows or any(w["resets_at"] is None or now < w["resets_at"] for w in windows.values()):
            hits.append("limit_reached")
    return hits


def available_at(windows, thresholds, now, limit_reached=False):
    """Return the timestamp when a blocked account becomes available, or None if available/unknown."""
    hit_windows = [w for name, w in windows.items()
                   if name in thresholds and w["remaining_pct"] <= thresholds[name]
                   and (w["resets_at"] is None or now < w["resets_at"])]
    if hit_windows:
        if any(w["resets_at"] is None for w in hit_windows):
            return None
        return max(w["resets_at"] for w in hit_windows)
    if limit_reached:
        future = [w for w in windows.values() if w["resets_at"] is not None and now < w["resets_at"]]
        if not future:
            return None
        min_pct = min(w["remaining_pct"] for w in future)
        bottleneck = [w["resets_at"] for w in future if w["remaining_pct"] == min_pct]
        return max(bottleneck)
    return None


def iso_time(ts):
    if ts is None:
        return None
    if isinstance(ts, str):
        ts = timestamp(ts)
        if ts is None:
            return None
    return datetime.fromtimestamp(ts, TZ_CN).strftime("%Y-%m-%d %H:%M:%S+08:00")


def human_duration(seconds):
    if seconds is None:
        return "未知时间"
    secs = max(0, int(math.ceil(seconds)))
    days, rem = divmod(secs, 86400)
    hours, rem = divmod(rem, 3600)
    mins = math.ceil(rem / 60) if rem else 0
    if mins == 60:
        hours += 1
        mins = 0
    if days > 0:
        return f"{days}天{hours}小时" if hours else f"{days}天"
    if hours > 0:
        return f"{hours}小时{mins}分钟" if mins else f"{hours}小时"
    return f"{max(1, mins)}分钟" if secs > 0 else "即将"
