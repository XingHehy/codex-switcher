import http.client
import json
import urllib.error
import urllib.request
from datetime import UTC, datetime
from urllib.parse import urlencode, urlsplit

from .storage import Error, check

ISSUER = "https://auth.openai.com"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def refresh(auth, issuer, encoding):
    tokens = auth["tokens"]
    provenance = tokens.get("oauth_provenance") or {}
    check(isinstance(provenance, dict) and provenance.get("issuer", issuer) == issuer,
          "OAuth issuer 与可信配置不匹配")
    url = urlsplit(issuer)
    local = url.scheme == "http" and url.hostname == "127.0.0.1"
    check((url.scheme == "https" or local) and url.hostname and not url.username
          and not url.query and not url.fragment, "OAuth 地址无效")
    data = dict(grant_type="refresh_token", client_id=provenance.get("client_id"),
                refresh_token=tokens.get("refresh_token"))
    check(all(isinstance(v, str) and v.strip() for v in data.values()),
          "缺少 client_id 或 refresh_token")
    if encoding == "json":
        body, mime = json.dumps(data).encode("utf-8"), "application/json"
    else:
        body, mime = urlencode(data).encode("utf-8"), "application/x-www-form-urlencoded"
    endpoint = issuer.rstrip("/") + "/oauth/token"
    request = urllib.request.Request(endpoint, data=body, headers={"Content-Type": mime},
                                     method="POST")
    # Respect system/env proxies for remote issuers; bypass proxies for local test servers.
    # Never follow redirects or retry a rotating grant.
    handlers = [_NoRedirect(), urllib.request.ProxyHandler({})] if local else [_NoRedirect()]
    opener = urllib.request.build_opener(*handlers)
    try:
        with opener.open(request, timeout=15) as response:
            check(response.status == 200, "OAuth 刷新被拒绝，请核对登录状态")
            result = json.loads(response.read(1024 * 1024))
    except urllib.error.HTTPError as exc:
        exc.close()
        raise Error("OAuth 刷新被拒绝，请核对登录状态") from None
    except (ValueError, OSError, http.client.HTTPException, urllib.error.URLError):
        raise Error("OAuth 请求或响应异常，请检查登录状态") from None
    check(isinstance(result, dict) and result.get("access_token"), "OAuth 响应无效")
    for field in ("access_token", "refresh_token", "id_token"):
        value = result.get(field)
        if value is not None:
            check(isinstance(value, str) and value.strip(), "OAuth 凭据无效")
            tokens[field] = value
    auth["last_refresh"] = datetime.now(UTC).isoformat().replace("+00:00", "Z")
