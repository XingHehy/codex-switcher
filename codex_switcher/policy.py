"""Read-only selection and recovery decisions for one Store snapshot."""

import math
from dataclasses import dataclass

from . import quota


@dataclass(frozen=True)
class Policy:
    meta: dict
    active: str | None
    thresholds: dict
    now: float
    live: bool
    priority: list[str]

    def blocked(self, name):
        m = self.meta[name]
        return quota.blocked(m["windows"], self.thresholds, self.now,
                             limit_reached=bool(m.get("limit_reached")))

    def available(self, name):
        m = self.meta[name]
        return not self.blocked(name) and (
            not self.live or (not m.get("quota_error") and bool(m["windows"])))

    def available_at(self, name):
        m = self.meta[name]
        return quota.available_at(m["windows"], self.thresholds, self.now,
                                  limit_reached=bool(m.get("limit_reached")))

    def _priority(self, name):
        index = self.priority.index(name) if name in self.priority else len(self.priority)
        return index, self.meta[name]["priority"]

    def candidate(self):
        def rank(name):
            windows = self.meta[name]["windows"]
            if not self.live:
                return not windows, self._priority(name), name
            p5 = windows["5h"]["remaining_pct"] if "5h" in windows else -1
            p7 = windows["7d"]["remaining_pct"] if "7d" in windows else -1
            return self._priority(name), -p5, -p7, name

        choices = (n for n, m in self.meta.items()
                   if n != self.active and m["enabled"] and self.available(n))
        return min(choices, key=rank, default=None)

    def earliest_recovery(self):
        candidates = []
        for name, m in self.meta.items():
            if not m["enabled"] or (self.live and m.get("quota_error")):
                continue
            ts = self.available_at(name)
            if ts is not None:
                candidates.append((ts, name != self.active, self._priority(name), name))
        if not candidates:
            return None, None
        ts, _, _, name = min(candidates)
        return name, ts

    def all_exhausted(self):
        enabled = [n for n, m in self.meta.items() if m["enabled"]]
        if self.live and not any(self.meta[n].get("fetched_at") or self.meta[n].get("quota_error")
                                 for n in enabled):
            return False
        return bool(enabled) and not any(self.available(n) for n in enabled)

    def recovery_fields(self, all_exhausted=None, message=""):
        if all_exhausted is None:
            all_exhausted = self.all_exhausted()
        ts = self.earliest_recovery()[1] if all_exhausted else None
        return self._fields(all_exhausted, ts, message)

    def _fields(self, all_exhausted, next_reset_at, message):
        retry = max(0, math.ceil(next_reset_at - self.now)) if next_reset_at is not None else None
        formatted = quota.iso_time(next_reset_at)
        return dict(all_exhausted=all_exhausted, next_reset_at=formatted, next_reset_iso=formatted,
                    retry_after_seconds=retry, message=message)

    def exhausted_fields(self, description, ts):
        if ts is None:
            msg = "所有已启用账号均已用完且暂无预计恢复时间"
        else:
            dur = quota.human_duration(ts - self.now)
            msg = f"所有已启用账号均已用完，{description}，预计约 {dur} 后恢复（{quota.iso_time(ts)}）"
        return self._fields(True, ts, msg)

    def status_fields(self):
        if self.all_exhausted():
            name, ts = self.earliest_recovery()
            return self.exhausted_fields(f"最快恢复账号为 {name}", ts)
        if not self.active:
            msg = "当前无已归档活跃账号"
        elif self.available(self.active):
            msg = f"当前账号 {self.active} 额度可用"
        else:
            msg = f"当前账号 {self.active} 当前无可用额度，存在可用备用账号"
        return self.recovery_fields(False, message=msg)

    def select_live(self, dry_run=False, monitoring=False):
        """Plan a switch after probing. Only Store may apply the resulting target."""
        target = self.candidate()
        if target:
            return self.select_available(target, dry_run)
        if not monitoring and self.active and self.available(self.active):
            return dict(action="stay", active=self.active, reason="no_available_profile",
                        **self.recovery_fields(False, message=f"没有可用备用档案，保留当前账号 {self.active}"))
        best, ts = self.earliest_recovery()
        if best is None:
            result = dict(action="stay", reason="no_available_profile", **self.exhausted_fields("", ts))
            if not monitoring:
                result["active"] = self.active
            return result
        if best == self.active:
            return dict(action="stay", active=best, reason="all_exhausted",
                        **self.exhausted_fields(f"当前账号 {best} 为最快恢复账号", ts))
        verb = "预计切换" if dry_run else "已自动切换"
        return dict(action="would_switch" if dry_run else "switch", target=best,
                    reason="all_exhausted_earliest_reset",
                    **self.exhausted_fields(f"{verb}至最快恢复账号 {best}", ts))

    def select_available(self, target, dry_run):
        verb = "预计切换" if dry_run else "已切换"
        return dict(action="would_switch" if dry_run else "switch", target=target,
                    **self.recovery_fields(False, message=f"{verb}至可用账号 {target}"))
