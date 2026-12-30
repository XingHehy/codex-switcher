"""Opt-in model fingerprinting. Confidence is expressed in percentage points."""
import importlib.util
import json
import math
import os
import re
import signal
import site
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

from . import quota, warmup
from .storage import Error, atomic, check, locked, read

DEFAULTS = dict(fingerprint_enabled=False, fingerprint_interval_minutes=60,
                fingerprint_model="gpt-6.3-astra", fingerprint_effort="medium",
                fingerprint_auto_disable=True)
FIELDS = ("at", "status", "model", "confidence", "reason")
MISSING = "请先安装 lmfpd（pip install lmfpd）"


def validate(model, effort):
    check(isinstance(model, str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,127}", model),
          "模型名无效")
    check(effort in ("none", "minimal", "low", "medium", "high", "xhigh"), "推理档位无效")


def configure(state, changes, now):
    cfg = {k: state.get(k, v) for k, v in DEFAULTS.items()}
    cfg.update(changes)
    validate(cfg["fingerprint_model"], cfg["fingerprint_effort"])
    for key in ("fingerprint_enabled", "fingerprint_auto_disable"):
        check(type(cfg[key]) is bool, "测降智开关须为布尔值")
    minutes = cfg["fingerprint_interval_minutes"]
    check(type(minutes) is int and (minutes == 0 or minutes >= 30), "检测间隔须为 0 或至少 30 分钟的整数")
    try:
        due = now + minutes * 60
        datetime.fromtimestamp(due, quota.TZ_CN)
    except (ValueError, OverflowError, OSError):
        raise Error("检测间隔过大") from None
    if not cfg["fingerprint_enabled"] or not minutes:
        state.pop("next_fingerprint_at", None)
    elif not state.get("next_fingerprint_at") or minutes != state.get("fingerprint_interval_minutes"):
        state["next_fingerprint_at"] = due
    state.update(cfg)


def claim(home):
    with locked(home):
        path = home / "state.json"
        state = read(path) or {}
        now = time.time()
        minutes = state.get("fingerprint_interval_minutes", 60)
        if not state.get("fingerprint_enabled") or not minutes:
            return False
        due = state.get("next_fingerprint_at")
        if due and due > now:
            return False
        state["next_fingerprint_at"] = now + minutes * 60
        atomic(path, state)
        return due is not None


def execute(doc, model, effort):
    from .login import binary

    check(importlib.util.find_spec("lmfpd"), MISSING)
    worker = Path(__file__).with_name("_fingerprint_worker.py")
    cache = Path.home() / ".cache/lmfpd/data.bin"
    cmd = [sys.executable, str(worker), binary(), model, effort, str(cache)]
    with warmup.isolated(doc, "codex-fingerprint-") as (work, env):
        # Preserve user-site packages when HOME changes.
        env["PYTHONUSERBASE"] = site.getuserbase()
        with subprocess.Popen(cmd, cwd=work, env=env, start_new_session=True,
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL) as proc:
            try:
                raw, _ = proc.communicate(timeout=150)
            finally:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            check(proc.returncode != 3, "参考库不包含目标模型")
            check(proc.returncode == 0, "检测失败，请检查 Codex 登录、模型和参考库连接")
            return raw


def leading(raw):
    data = json.loads(raw)
    analysis = data.get("analysis", data)
    check(analysis["decision"] == "scored", "样本不足或无法评分")
    candidates = []
    for rank, row in enumerate(analysis["results"][:3], 1):
        model, score, prob = row["model"], row["score"], row["probability"]
        check(isinstance(model, str) and model.strip() and type(score) in (float, int)
              and math.isfinite(score) and type(prob) in (float, int) and 0 <= prob <= 1,
              "候选模型或置信度无效")
        candidates.append(dict(rank=rank, model=model, score=score, confidence=prob * 100))
    first = candidates[0]
    return dict(model=first["model"], score=first["score"], confidence=first["confidence"],
                candidates=candidates)


def detect(doc, model, effort, executor=None):
    for attempt in (1, 2):
        try:
            result = leading((executor or execute)(doc, model, effort))
        except subprocess.TimeoutExpired:
            reason = "timeout"
        except Error as exc:
            reason = str(exc)
        except (OSError, subprocess.SubprocessError):
            reason = "exec_failed"
        except (ValueError, KeyError, IndexError, TypeError, AttributeError, OverflowError, RecursionError):
            reason = "invalid_result"
        else:
            result["attempts"] = attempt
            if result["model"].casefold() != model.casefold():
                reason = "model_mismatch"
            elif result["confidence"] < 30:
                reason = "low_confidence"
            elif result["confidence"] < 50:
                return dict(result, status="failed", reason="inconclusive")
            else:
                return dict(result, status="ok", reason=None)
            if attempt == 1:
                continue
            return dict(result, status="degraded", reason=reason)
        return dict(status="failed", reason=reason, attempts=attempt)
