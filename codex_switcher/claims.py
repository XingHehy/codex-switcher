"""Unverified ID-token hints for display only. Never used to match accounts."""
import base64
import json
import re


def text(value):
    if isinstance(value, str) and value.isprintable() and len(value) <= 254:
        return value.strip() or None


def parse_claims(token):
    payload = {}
    if isinstance(token, str) and len(token) <= 262144:
        try:
            _, middle, _ = token.split(".")
            raw = base64.b64decode(middle + "=" * (-len(middle) % 4), altchars=b"-_", validate=True)
            decoded = json.loads(raw)
            if isinstance(decoded, dict):
                payload = decoded
        except (ValueError, RecursionError):
            pass
    auth = payload.get("https://api.openai.com/auth")
    if not isinstance(auth, dict):
        auth = {}
    orgs = auth.get("organizations")
    organizations = []
    if isinstance(orgs, list):
        organizations = [dict(title=text(item.get("title")), role=text(item.get("role")))
                         for item in orgs if isinstance(item, dict)]
    plan = text(auth.get("chatgpt_plan_type"))
    email = text(payload.get("email"))
    return dict(email=email if email and re.fullmatch(r"[^@\s]+@[^@\s]+", email) else None,
                name=text(payload.get("name")),
                plan_type=plan.lower() if plan and re.fullmatch(r"[A-Za-z0-9_-]{1,32}", plan) else None,
                chatgpt_account_id=text(auth.get("chatgpt_account_id")), organizations=organizations)


def masked(email):
    return email[0] + "***@" + email.split("@")[1] if email else None


def auto_name(info, account_key, taken):
    plan = info["plan_type"] or "unknown"
    local = (info["email"] or "").partition("@")[0]
    prefix = re.sub("[^A-Za-z0-9_-]+", "-", local).strip("-_").lower()
    base = f"{prefix[:63-len(plan)]}-{plan}" if prefix else f"{plan}-{account_key[:6]}"
    candidate = base
    counter = 0
    while taken(candidate):
        suffix = "-" + account_key[:4] + (f"-{counter}" if counter else "")
        candidate = base[:64-len(suffix)] + suffix
        counter += 1
    return candidate
