import fcntl
import hashlib
import json
import os
import re
import tempfile
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path


class Error(Exception):
    """Only fixed, public messages may be returned to clients."""


def check(condition, message):
    if not condition:
        raise Error(message)


def valid_name(name):
    check(isinstance(name, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", name),
          "档案名须为 1–64 位字母、数字、下划线或短横线")


def private_dir(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    check(not path.is_symlink() and path.stat().st_uid == os.getuid(),
          "数据目录须为本人拥有的普通目录")
    if path.stat().st_mode & 0o777 != 0o700:
        path.chmod(0o700)


@contextmanager
def locked(home):
    private_dir(home)
    with os.fdopen(os.open(home / "switch.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
                           0o600), "r+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        private_dir(home / "profiles")
        yield


def read(path):
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as f:
            data = json.load(f)
            check(isinstance(data, dict), "JSON 文件须为对象")
            return data
    except FileNotFoundError:
        return None
    except (ValueError, RecursionError):
        raise Error("JSON 文件内容无效") from None


def atomic(path, value):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".pending-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            os.fchmod(fd, 0o600)
            json.dump(value, f, allow_nan=False)
            f.flush()
            os.fsync(fd)
        os.replace(tmp, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(tmp).unlink(missing_ok=True)


def identity(auth):
    tokens = auth.get("tokens") if isinstance(auth, dict) else None
    aid = tokens.get("account_id") if isinstance(tokens, dict) else None
    return aid if isinstance(aid, str) and aid.strip() else None


def key(aid):
    return hashlib.sha256(aid.encode()).hexdigest()[:12]


def validate_import(doc, issuer):
    msg = "需要完整的 ChatGPT auth.json"
    check(isinstance(doc, dict) and doc.get("auth_mode") == "chatgpt" and identity(doc), msg)
    json.dumps(doc, ensure_ascii=False, allow_nan=False).encode("utf-8")
    tokens = doc["tokens"]
    for field in ("account_id", "access_token", "refresh_token", "id_token"):
        value = tokens.get(field)
        check(isinstance(value, str) and value.strip() and not any(c.isspace() for c in value), msg)
    check(doc.get("OPENAI_API_KEY") is None or isinstance(doc["OPENAI_API_KEY"], str), msg)
    check("login_owner_id" not in tokens or isinstance(tokens["login_owner_id"], str), msg)
    if "oauth_provenance" in tokens:
        origin = tokens["oauth_provenance"]
        check(isinstance(origin, dict) and all(isinstance(origin.get(k), str) and origin[k].strip()
                                              for k in ("issuer", "client_id")), msg)
        check(origin["issuer"] == issuer, "导入档案的 OAuth issuer 与可信配置不匹配")
    if doc.get("last_refresh") is not None:
        try:
            datetime.fromisoformat(doc["last_refresh"])
        except (ValueError, TypeError):
            raise Error(msg) from None
