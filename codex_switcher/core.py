import copy
import fcntl
import os
import sys
import threading
import time

from . import claims, fingerprint, oauth, quota, warmup
from .policy import Policy
from .storage import Error, atomic, check, identity, key, locked, read, valid_name, validate_import


class Store:
    """A fresh snapshot for one command, including the whole OAuth exchange."""

    def __init__(self, config):
        self.c = config
        self.directory = config.home / "profiles"
        self.state_path = config.home / "state.json"
        self.thresholds = {"5h": config.threshold_5h, "7d": config.threshold_7d}
        self.usage_url = getattr(config, "usage_url", quota.USAGE_URL)
        self.quota_ttl = getattr(config, "quota_ttl", 60)
        self.live_enabled = bool(self.usage_url)

    def run(self, command, **params):
        if command in ("warmup", "fingerprint"):
            return self._tasks(command, **params)
        with locked(self.c.home):
            self.now = time.time()
            self.state = read(self.state_path) or {}
            self.profiles = {}
            self.auth = None if command == "archive_login" else read(self.c.auth)
            for path in sorted(self.directory.glob("*.json")):
                valid_name(path.stem)
                check(not path.is_symlink(), "档案不能是符号链接")
                if path.stat().st_mode & 0o777 != 0o600:
                    path.chmod(0o600)
                doc = read(path)
                aid = identity(doc)
                check(aid and not self.lookup(aid), "档案身份缺失或重复")
                self.profiles[path.stem] = doc
            self.active = self.lookup(identity(self.auth))
            previous = self.state.get("profiles", {})
            self.meta = self.state["profiles"] = {}
            for name, doc in self.profiles.items():
                old = previous.get(name, {})
                self.describe(name, doc, old if old.get("account_id") == identity(doc) else {})
            result = getattr(self, command)(**params)
            if command not in ("status", "list", "_reserve") and not params.get("dry_run"):
                atomic(self.state_path, self.state)
            return result

    def lookup(self, aid):
        return next((n for n, doc in self.profiles.items() if identity(doc) == aid), None)

    def describe(self, name, doc, meta):
        aid = identity(doc)
        info = claims.parse_claims(doc["tokens"].get("id_token"))
        meta.update(plan_type=info["plan_type"], masked_email=claims.masked(info["email"]))
        refreshed = doc.get("last_refresh")
        meta.update(account_id=aid, account_key=key(aid),
                    last_refresh=refreshed if quota.timestamp(refreshed) is not None else None)
        meta.setdefault("enabled", True)
        # Earlier releases persisted an intermediate result even on abrupt exit.
        if meta.get("last_warmup_status") == "running":
            meta.update(last_warmup_status=None, last_warmup_at=None, last_warmup_reason=None)
        meta.setdefault("warmup_enabled", True)
        meta.setdefault("fingerprint_enabled", False)
        meta.setdefault("fingerprint_history", [])
        meta.setdefault("note", "")
        meta.setdefault("priority", 100)
        meta.setdefault("windows", {})
        meta.setdefault("plan", None)
        meta.setdefault("last_switch", None)
        meta.setdefault("limit_reached", False)
        meta.setdefault("quota_error", None)
        self.meta[name] = meta

    def put(self, name, doc):
        atomic(self.directory / (name + ".json"), doc)
        self.profiles[name] = doc
        self.describe(name, doc, self.meta.get(name, {}))

    def summary(self, name):
        meta = self.meta[name]
        cooldown = self._policy.blocked(name)
        windows = {
            k: dict(remaining_pct=w["remaining_pct"], resets_at=quota.iso_time(w.get("resets_at")))
            for k, w in meta["windows"].items()
        }
        return dict(warmup_running=self._running("warmup", meta),
                    fingerprint_running=self._running("fingerprint", meta),
                    name=name, active=name == self.active, cooldown=cooldown, windows=windows,
                    fingerprint_enabled=meta["fingerprint_enabled"],
                    fingerprint_history=meta["fingerprint_history"],
                    **{"last_fingerprint_" + k: meta.get("last_fingerprint_" + k) for k in fingerprint.FIELDS},
                    **{k: meta.get(k) for k in ("account_key", "plan", "plan_type", "masked_email",
                                                "enabled", "note", "priority", "warmup_enabled",
                                                "last_warmup_at", "last_warmup_status",
                                                "last_warmup_reason", "last_warmup_slot",
                                                "fetched_at", "last_refresh", "last_switch",
                                                "limit_reached", "quota_error")})

    @property
    def _policy(self):
        return Policy(self.meta, self.active, self.thresholds, self.now, self.live_enabled,
                      getattr(self.c, "priority", []))

    def observe_quota(self):
        if not self.live_enabled:
            self._observe_file()

    def _observe_file(self):
        try:
            account, observation = quota.parse(read(self.c.quota))
        except (Error, OSError):
            return None, "quota_unavailable"
        names = [n for n, meta in self.meta.items() if meta["account_key"] == account]
        if len(names) != 1:
            return None, "unknown_or_ambiguous_key"
        name = names[0]
        meta = self.meta[name]
        fetched = observation["fetched_at"]
        if meta.get("fetched_at") and (not fetched or fetched < meta["fetched_at"]):
            return None, "older_observation"
        meta["windows"].update(observation["windows"])
        meta["fetched_at"] = fetched
        if observation["plan"] is not None:
            meta["plan"] = observation["plan"]
        if name != self.active:
            return None, "inactive_key"
        return observation["windows"], None

    def list(self):
        self.observe_quota()
        return [self.summary(n) for n in sorted(self.meta)]

    def status(self):
        self.observe_quota()
        return dict(profiles=[self.summary(n) for n in sorted(self.meta)],
                    next_warmup_at=warmup.next_at(self.state, self.now) if self.live_enabled else None,
                    active=self.summary(self.active) if self.active else None,
                    last_switch=self.state.get("last_switch"), daemon=self.state.get("daemon"),
                    **self._settings(), **self._policy.status_fields())

    def _settings(self):
        default_mins = int(round(getattr(self.c, "refresh_interval", 1800) / 60))
        return dict(**{k: self.state.get(k, v) for k, v in fingerprint.DEFAULTS.items()},
                    next_fingerprint_at=quota.iso_time(self.state.get("next_fingerprint_at")),
                    warmup_enabled=self.state.get("warmup_enabled", True),
                    warmup_times=self.state.get("warmup_times", list(warmup.DEFAULT_TIMES)),
                    auto_switch=bool(self.state.get("auto_switch", False)),
                    refresh_minutes=self.state.get("refresh_minutes", default_mins))

    def settings(self, auto_switch=None, refresh_minutes=None, warmup_enabled=None, warmup_times=None,
                 **changes):
        check(changes.keys() <= fingerprint.DEFAULTS.keys(), "设置无效")
        if changes:
            fingerprint.configure(self.state, changes, self.now)
        parts = []
        if warmup_enabled is not None:
            check(type(warmup_enabled) is bool, "定时预热开关须为布尔值")
            self.state["warmup_enabled"] = warmup_enabled
        if warmup_times is not None:
            self.state["warmup_times"] = warmup.normalize(warmup_times)
        if auto_switch is not None:
            check(type(auto_switch) is bool, "自动切号开关须为布尔值")
            self.state["auto_switch"] = auto_switch
            parts.append("已开启后台自动切号（巡检耗尽时自动切换）" if auto_switch
                         else "已关闭后台自动切号（仅刷新额度，不自动切换）")
        if refresh_minutes is not None:
            check(type(refresh_minutes) is int and 0 <= refresh_minutes <= 1440,
                  "刷新间隔须为 0 至 1440 的整数分钟")
            self.state["refresh_minutes"] = refresh_minutes
            parts.append("已关闭后台定时刷新" if refresh_minutes == 0
                         else f"已设置后台每 {refresh_minutes} 分钟刷新一次额度")
        return dict(**self._settings(), message="；".join(parts) if parts else "设置已更新")

    def background_tick(self):
        if self.state.get("auto_switch"):
            return self.monitor(dry_run=False)
        return self.probe(force=True)

    def archive(self, doc, name):
        aid = identity(doc)
        check(aid, "当前登录缺少 account_id")
        if name not in (None, ""):
            valid_name(name)
        existing = self.lookup(aid)

        def taken(alias):
            return (self.directory / (alias + ".json")).exists()

        if existing:
            name = existing
        elif not name:
            info = claims.parse_claims(doc["tokens"].get("id_token"))
            name = claims.auto_name(info, key(aid), taken)
        else:
            check(not taken(name), "该名称已被占用")
        self.put(name, doc)
        if aid == identity(self.auth):
            self.active = name
        return self.summary(name)

    def save(self, name=None):
        return self.archive(self.auth, name)

    def import_profile(self, auth, name=None):
        validate_import(auth, self.c.issuer)
        check(not self.lookup(identity(auth)), "该身份已归档")
        if identity(auth) == identity(self.auth):
            check(auth == self.auth, "该身份正在使用，请从当前登录保存")
        return self.archive(auth, name)

    def archive_login(self, name, auth, note, priority):
        validate_import(auth, self.c.issuer)
        existing = self.lookup(identity(auth))
        result = self.archive(auth, name)
        if not existing:
            result = self.edit(result["name"], note=note, priority=priority)
        return result

    def edit(self, name, rename=None, note=None, priority=None, enabled=None, warmup_enabled=None,
             fingerprint_enabled=None):
        check(name in self.meta, "档案不存在")
        changes = {}
        if fingerprint_enabled is not None:
            check(type(fingerprint_enabled) is bool, "账号测降智开关须为布尔值")
            changes["fingerprint_enabled"] = fingerprint_enabled
        if warmup_enabled is not None:
            check(type(warmup_enabled) is bool, "账号预热开关须为布尔值")
            changes["warmup_enabled"] = warmup_enabled
        if note is not None:
            check(isinstance(note, str) and len(note) <= 500, "备注最多 500 字")
            note.encode("utf-8")
            changes["note"] = note
        if priority is not None:
            check(type(priority) is int and 0 <= priority <= 9999, "优先级须为 0 至 9999 的整数")
            changes["priority"] = priority
        if enabled is not None:
            check(type(enabled) is bool, "启用状态须为布尔值")
            changes["enabled"] = enabled
        if rename is not None and rename != name:
            valid_name(rename)
            target = self.directory / (rename + ".json")
            check(not target.exists(), "该名称已被占用")
            (self.directory / (name + ".json")).rename(target)
            self.meta[rename] = self.meta.pop(name)
            if self.active == name:
                self.active = rename
            name = rename
        self.meta[name].update(changes)
        return self.summary(name)

    def remove(self, name):
        check(name in self.meta, "档案不存在")
        (self.directory / (name + ".json")).unlink()
        del self.meta[name]
        return dict(removed=name)

    def sync(self):
        check(self.active, "当前登录尚未归档，请先 save")
        if self.profiles[self.active] != self.auth:
            self.put(self.active, self.auth)
        return dict(synced=self.active)

    def _is_fresh(self, name):
        meta = self.meta[name]
        fetched = meta.get("fetched_at")
        return (fetched is not None and (self.now - fetched) <= self.quota_ttl
                and not meta.get("quota_error")
                and bool(meta.get("windows") or meta.get("limit_reached")))

    def _fetch_with_retry(self, name, persist_profile):
        active = name == self.active
        doc = self.auth if active else self.profiles[name]
        try:
            return quota.fetch_live(doc, self.usage_url)
        except quota.UnauthorizedError:
            if active:
                # Only Codex rotates the active credential. Retry if it changed meanwhile.
                try:
                    latest = read(self.c.auth)
                except (Error, OSError):
                    latest = None
                if identity(latest) != identity(doc):
                    raise
                token = latest["tokens"].get("access_token")
                if not token or token == doc["tokens"].get("access_token"):
                    raise
                self.auth = latest
            else:
                latest = copy.deepcopy(doc)
                oauth.refresh(latest, self.c.issuer, self.c.encoding)
            if persist_profile:
                self.put(name, latest)
            return quota.fetch_live(latest, self.usage_url)

    def _probe_one(self, name, persist_profile=True):
        try:
            result = self._fetch_with_retry(name, persist_profile)
        except Error as exc:
            self.meta[name]["quota_error"] = str(exc)
            return False
        meta = self.meta[name]
        meta["windows"] = result["windows"]
        meta["fetched_at"] = result["fetched_at"]
        if result["plan"] is not None:
            meta["plan"] = result["plan"]
        meta["limit_reached"] = result["limit_reached"]
        meta["quota_error"] = None
        return True

    def probe(self, name=None, force=True):
        check(self.live_enabled, "未配置实时额度接口地址")
        if name is not None:
            check(name in self.meta, "档案不存在")
            if force or not self._is_fresh(name):
                self._probe_one(name)
            return self.summary(name)
        for n in sorted(self.meta):
            if self.meta[n]["enabled"] and (force or not self._is_fresh(n)):
                self._probe_one(n)
        return [self.summary(n) for n in sorted(self.meta)]

    def _task_lock(self, command, profile, create):
        # The kernel releases the reservation on exit, including after a crash.
        # Never unlink lock files: another process could still hold the old inode.
        path = self.c.home / f"{command}-{profile['account_key']}.lock"
        flags = os.O_RDWR | os.O_NOFOLLOW | (os.O_CREAT if create else 0)
        lock = os.fdopen(os.open(path, flags, 0o600), "r+")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            lock.close()
            return None
        return lock

    def _running(self, command, meta):
        try:
            lock = self._task_lock(command, meta, False)
        except FileNotFoundError:
            return False
        if lock is None:
            return True
        lock.close()
        return False

    def _reserve(self, task, name, force, options, pending):
        # Serialize admission with status probes under the existing store lock.
        check(type(force) is bool, "强制参数须为布尔值")
        if task == "warmup":
            check(self.live_enabled, "未配置实时额度接口地址")
        else:
            settings = self._settings()
            for field in ("model", "effort"):
                if options.get(field) is None:
                    options[field] = settings["fingerprint_" + field]
            fingerprint.validate(options["model"], options["effort"])
            options["batch"] = name is None
        if name is not None:
            valid_name(name)
            check(name in self.meta, "档案不存在")
        duplicates = []
        for alias in ([name] if name is not None else sorted(self.meta)):
            meta = self.meta[alias]
            if name is None and (not meta[task + "_enabled"] or
                                 not (meta["enabled"] or task == "fingerprint" and force)):
                continue
            lock = self._task_lock(task, meta, True)
            if lock is None:
                duplicates.append(alias)
            else:
                pending[alias] = (dict(name=alias, account_key=meta["account_key"]), lock)
        return duplicates

    def _tasks(self, command, name=None, force=False, background=False, stop=None, **options):
        pending = {}
        try:
            duplicates = self.run("_reserve", task=command, name=name, force=force,
                                  options=options, pending=pending)
            if not background:
                fields = (dict(slot=options.get("slot")) if command == "warmup" else
                          dict(target_model=options["model"], candidates=[]))
                results = [dict(name=n, at=self.now, status="skipped", reason="in_progress", **fields)
                           for n in duplicates]
                results.extend(self._execute_tasks(command, pending, stop, force, options))
                return sorted(results, key=lambda r: r["name"])
            targets = list(pending)
            if targets:
                threading.Thread(target=Store(self.c)._background_tasks, daemon=True,
                                 args=(command, pending, stop, force, options)).start()
                pending = {}  # Worker owns the reservations now.
            return {"started": bool(targets), "async": True, "targets": targets, "already_running": duplicates}
        finally:
            for _, lock in pending.values():
                lock.close()

    def _background_tasks(self, command, pending, stop, force, options):
        try:
            self._execute_tasks(command, pending, stop, force, options)
        except Exception:
            print("后台任务执行失败", file=sys.stderr)
        finally:
            for _, lock in pending.values():
                lock.close()

    def _execute_tasks(self, command, pending, stop, force, options):
        results = []
        for name in list(pending):
            if stop and stop.is_set():
                break
            profile, lock = pending.pop(name)
            with lock:
                results.append(getattr(self, command)(profile, force, **options))
        return results

    def fingerprint(self, profile, force, batch, model, effort, scheduled=False, executor=None):
        result, doc = self.run("_prepare_fingerprint", profile=profile, batch=batch, model=model,
                               force=force, scheduled=scheduled)
        if doc:
            result.update(fingerprint.detect(doc, model, effort, executor))
            self.run("_finish_fingerprint", aid=identity(doc), result=result, scheduled=scheduled)
        return result

    def _prepare_fingerprint(self, profile, batch, model, force, scheduled):
        name = profile["name"]
        meta = self.meta.get(name)
        result = dict(name=name, at=self.now, status="skipped", reason="disabled",
                      target_model=model, candidates=[])
        if not meta or meta["account_key"] != profile["account_key"]:
            return result, None
        if ((batch and not meta["fingerprint_enabled"])
                or (scheduled and not self.state.get("next_fingerprint_at"))):
            return result, None
        if meta["enabled"] or force:
            self.observe_quota()
            if not force and self.live_enabled and not self._is_fresh(name) and not self._probe_one(name):
                result.update(status="failed", reason="quota_unavailable")
            elif not force and quota.blocked(meta["windows"], {"5h": 0, "7d": 0}, self.now, meta["limit_reached"]):
                result.update(reason="quota_exhausted")
            else:
                meta["fingerprint_started"] = self.now
                return result, self.auth if name == self.active else self.profiles[name]
        self._record_fingerprint(meta, result)
        return result, None

    def _record_fingerprint(self, meta, result):
        record = {k: result[k] for k in ("at", "status", "target_model", "reason", "candidates")}
        history = [record, *meta["fingerprint_history"]]
        meta["fingerprint_history"] = sorted(history, key=lambda r: r["at"], reverse=True)[:3]
        meta.update({"last_fingerprint_" + k: result.get(k) for k in fingerprint.FIELDS})

    def _finish_fingerprint(self, aid, result, scheduled):
        name = self.lookup(aid)
        if not name or self.meta[name].get("fingerprint_started") != result["at"]:
            return
        meta = self.meta[name]
        del meta["fingerprint_started"]
        result.update(name=name, at=self.now)
        if (result["status"] == "degraded" and self.state.get("fingerprint_auto_disable", True)
                and (not scheduled or meta["fingerprint_enabled"] and self.state.get("next_fingerprint_at"))):
            meta["enabled"] = False
            result["disabled"] = True
            if name == self.active:
                try:
                    # Bypass the active quota guard, never select an exhausted fallback.
                    result["switch"] = self.switch(auto=True, force=True, available_only=True)
                    if result["switch"]["action"] == "stay":
                        result["reason"] += ":no_available_profile"
                except (Error, OSError):
                    result["reason"] += ":switch_failed"
        self._record_fingerprint(meta, result)

    def warmup(self, profile, force, slot=None, executor=None):
        result, doc = self.run("_prepare_warmup", profile=profile, force=force, slot=slot)
        if doc:
            status, reason = warmup.invoke(executor or warmup.execute, doc)
            result.update(status=status, reason=reason)
            self.run("_finish_warmup", aid=identity(doc), result=result)
        return result

    def _prepare_warmup(self, profile, force, slot):
        name = profile["name"]
        meta = self.meta.get(name)
        result = dict(name=name, slot=slot, at=self.now, status="skipped", reason="disabled")
        if not meta or meta["account_key"] != profile["account_key"]:
            return result, None
        doc = None
        if meta["enabled"] and meta["warmup_enabled"] and (not slot or self.state.get("warmup_enabled", True)):
            if not self._probe_one(name):
                result.update(status="failed", reason="quota_unavailable")
            else:
                result["reason"] = warmup.skip_reason(meta, time.time(), force)
                if not result["reason"]:
                    result.update(at=time.time())
                    doc = self.auth if name == self.active else self.profiles[name]
        if not doc:
            self._finish_warmup(meta["account_id"], result)
        return result, doc

    def _finish_warmup(self, aid, result):
        name = self.lookup(aid)
        if name:
            self.meta[name].update(last_warmup_at=result["at"], last_warmup_slot=result["slot"],
                                   last_warmup_status=result["status"], last_warmup_reason=result["reason"])

    def _ensure_candidates_fresh(self, persist_profile=True):
        if not self.live_enabled:
            return
        for n in sorted(self.meta):
            if n != self.active and self.meta[n]["enabled"] and not self._is_fresh(n):
                self._probe_one(n, persist_profile=persist_profile)

    def candidate(self):
        return self._policy.candidate()

    def _apply(self, decision, allow_untracked=False):
        if decision["action"] == "switch":
            event = self._do_switch(decision.pop("target"), allow_untracked=allow_untracked)
            decision.update(event)
        return decision

    def _do_switch(self, name, allow_untracked=False):
        check(name in self.meta, "档案不存在")
        if self.active:
            self.sync()
        else:
            check(allow_untracked or not self.c.auth.exists(), "未归档登录，请先 save")
        if name == self.active:
            return dict(action="stay", active=name)
        check(read(self.c.auth) == self.auth, "登录状态已变化，请重试")
        atomic(self.c.auth, self.profiles[name])
        event = dict(previous=self.active, active=name, at=self.now)
        self.state["history"] = (self.state.get("history", []) + [event])[-200:]
        self.meta[name]["last_switch"] = self.state["last_switch"] = self.now
        self.active = name
        return dict(action="switch", **event)

    def switch(self, name=None, auto=False, allow_untracked=False, force=False, available_only=False):
        check((name is None) == auto, "请指定档案名或 auto")
        if auto:
            if available_only:
                self._ensure_candidates_fresh()
                target = self.candidate()
                if not target:
                    return dict(action="stay", active=self.active, reason="no_available_profile")
                return self._apply(self._policy.select_available(target, False), allow_untracked)
            if self.live_enabled and self.active and not self._is_fresh(self.active):
                self._probe_one(self.active)
            policy = self._policy
            if (self.active and not force and (self.live_enabled or self.meta[self.active]["windows"])
                    and policy.available(self.active)):
                return dict(action="stay", active=self.active, reason="quota_available",
                            **policy.recovery_fields(False, message=f"当前账号 {self.active} 仍有可用额度，无需切换"))
            if self.live_enabled:
                self._ensure_candidates_fresh()
                return self._apply(policy.select_live(), allow_untracked)
            target = self.candidate()
            check(target, "没有可用备用档案")
            return self._apply(policy.select_available(target, False), allow_untracked)

        check(name in self.meta, "档案不存在")
        if name == self.active:
            if self.active:
                self.sync()
            return dict(action="stay", active=name,
                        **self._policy.recovery_fields(message=f"当前已处于账号 {name}"))
        if not force:
            if self.live_enabled and not self._is_fresh(name):
                self._probe_one(name, persist_profile=True)
            if self._policy.blocked(name):
                ts = self._policy.available_at(name)
                if ts is not None:
                    dur = quota.human_duration(ts - self.now)
                    iso = quota.iso_time(ts)
                    raise Error(f"目标档案 {name} 当前无可用额度（预计约 {dur} 后恢复，{iso}），如需强制切换请加 --force")
                raise Error(f"目标档案 {name} 当前无可用额度，如需强制切换请加 --force")
        event = self._do_switch(name, allow_untracked=allow_untracked)
        return dict(**event, **self._policy.recovery_fields(message=f"已切换至账号 {name}"))

    def refresh(self, name, force=False):
        check(name in self.meta, "档案不存在")
        check(not self.c.auth.exists() or identity(self.auth), "无法确认当前登录身份")
        active = name == self.active
        check(not active or force, "活跃档案请由 Codex 刷新后执行 sync")
        doc = copy.deepcopy(self.auth if active else self.profiles[name])
        oauth.refresh(doc, self.c.issuer, self.c.encoding)
        self.put(name, doc)
        if active:
            check(read(self.c.auth) == self.auth, "已刷新档案，当前登录发生变化，未覆盖")
            atomic(self.c.auth, doc)
        return self.summary(name)

    def monitor(self, dry_run=False):
        if self.active and not dry_run:
            self.sync()
        decision = self.decide(dry_run)
        self.state["daemon"] = dict(checked_at=self.now, dry_run=dry_run, **decision)
        return self.state["daemon"]

    def decide(self, dry_run):
        if self.live_enabled:
            return self._decide_live(dry_run)
        return self._decide_file(dry_run)

    def _decide_live(self, dry_run):
        if not self.active:
            return dict(action="stay", reason="quota_unavailable",
                        **self._policy.recovery_fields(message="当前无已归档活跃账号"))
        if not self._probe_one(self.active, persist_profile=not dry_run):
            return dict(action="stay", reason="quota_unavailable",
                        **self._policy.recovery_fields(message=f"当前账号 {self.active} 额度探测失败"))
        hits = self._policy.blocked(self.active)
        if not hits:
            msg = f"当前账号 {self.active} 仍有可用额度，无需切换"
            return dict(action="stay", reason="quota_available",
                        **self._policy.recovery_fields(False, message=msg))
        if self.now - self.state.get("last_switch", 0) < self.c.min_interval:
            return dict(action="stay", reason="min_interval",
                        **self._policy.recovery_fields(message="尚在最小切换间隔内，暂不切换"))
        self._ensure_candidates_fresh(persist_profile=not dry_run)
        decision = self._policy.select_live(dry_run, monitoring=True)
        return dict(**self._apply(decision), triggered=hits)

    def _decide_file(self, dry_run):
        def stay(reason, msg):
            return dict(action="stay", reason=reason, **self._policy.recovery_fields(message=msg))

        windows, reason = self._observe_file()
        if reason:
            messages = {"quota_unavailable": "暂无有效额度", "unknown_or_ambiguous_key": "额度未匹配档案",
                        "older_observation": "忽略旧额度", "inactive_key": "额度属于其他空间"}
            return stay(reason, messages[reason])
        hits = quota.blocked(windows, self.thresholds, self.now)
        if not hits:
            return stay("quota_available", f"当前账号 {self.active} 仍有可用额度，无需切换")
        if self.now - self.state.get("last_switch", 0) < self.c.min_interval:
            return stay("min_interval", "尚在最小切换间隔内")
        target = self.candidate()
        if not target:
            return stay("no_available_profile", "没有可用备用档案")
        return dict(**self._apply(self._policy.select_available(target, dry_run)), triggered=hits)
