"""Sync progress tracking & ETA estimation (v1.3).

Progress is measured in abstract "work units" ~= estimated milliseconds of work.

* Fixed stages (prepare / skills / finalize) use EMA-calibrated durations persisted in
  ``state/perf_stats.json``.
* Per-session work is estimated from the measured duration of the same session on the
  previous run (``last_ms`` stored in the sync fingerprint cache); unseen sessions use
  the running average.
* While a sync runs, the actual throughput (units per second) is blended with the
  historical throughput (Bayesian smoothing) to produce a stable, accurate ETA.

Percent layout (stable, never goes backwards while a sync runs):
    prepare  :  0% ..  5%
    sessions :  5% .. 95%
    skills   : 95% .. 98%
    finalize : 98% .. 99%  (100% only when finish() is called)

The tracker never raises into the sync path: UI/telemetry problems must not break sync.
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Callable, Optional

from .paths import atomic_write_text

DEFAULT_STAGE_MS = {
    "prepare": 260.0,
    "skills": 160.0,
    "finalize": 120.0,
}
DEFAULT_SESSION_MS = 45.0
MIN_SESSION_MS = 2.0
STAGE_ORDER = ("prepare", "sessions", "skills", "finalize")
# Percent band [start, end) per stage; finalize ends at 99 until finish().
STAGE_BANDS = {
    "prepare": (0.0, 5.0),
    "sessions": (5.0, 95.0),
    "skills": (95.0, 98.0),
    "finalize": (98.0, 99.0),
}
STAGE_LABELS = {
    "prepare": "准备：账号与数据库快照",
    "sessions": "同步会话",
    "skills": "同步自定义 Skills",
    "finalize": "校验并生成报告",
}
PRIOR_SECONDS = 0.7  # confidence weight (in seconds) of the historical throughput


def _noop_cb(_snap: dict) -> None:
    pass


class ProgressTracker:
    def __init__(self, base_dir, callback: Optional[Callable[[dict], None]] = None, reason: str = ""):
        self.base_dir = Path(base_dir)
        self.cb = callback or _noop_cb
        self.reason = reason
        self.fp = self.base_dir / "state" / "perf_stats.json"
        self._lock = threading.RLock()
        self.stats = self._load_stats()
        self.t0 = time.time()
        self.done_units = 0.0
        self.total_units = 0.0
        self.stage = "prepare"
        self.phase = "准备同步"
        self.detail = ""
        self.percent = 0
        self.eta_sec: Optional[float] = None
        self._finished = False
        self._ok = True
        self._last_emit = 0.0
        self._sessions_total = 0
        self._sessions_done = 0
        self._session_plan: dict[str, float] = {}
        self._session_actual: dict[str, float] = {}
        self._stage_t0 = time.time()
        self._stage_actual_ms: dict[str, float] = {}
        self._stage_planned: dict[str, float] = {}
        self._stage_done: dict[str, float] = {}
        self._cur_sid = ""
        self._cur_plan = 0.0
        self._cur_t0 = 0.0

    # ------------------------------------------------------------------ stats
    def _load_stats(self) -> dict:
        stats = {
            "version": 1,
            "rate_factor": 1.0,
            "stage_ms": dict(DEFAULT_STAGE_MS),
            "session_ms_avg": DEFAULT_SESSION_MS,
            "runs": 0,
        }
        try:
            if self.fp.is_file():
                data = json.loads(self.fp.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    if isinstance(data.get("rate_factor"), (int, float)) and data["rate_factor"] > 0:
                        stats["rate_factor"] = float(data["rate_factor"])
                    if isinstance(data.get("stage_ms"), dict):
                        for k in DEFAULT_STAGE_MS:
                            v = data["stage_ms"].get(k)
                            if isinstance(v, (int, float)) and v > 0:
                                stats["stage_ms"][k] = float(v)
                    if isinstance(data.get("session_ms_avg"), (int, float)) and data["session_ms_avg"] > 0:
                        stats["session_ms_avg"] = float(data["session_ms_avg"])
                    if isinstance(data.get("runs"), int):
                        stats["runs"] = data["runs"]
        except Exception:
            pass
        return stats

    def _save_stats(self) -> None:
        try:
            self.stats["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            atomic_write_text(str(self.fp), json.dumps(self.stats, ensure_ascii=False, indent=2))
        except Exception:
            pass

    def stage_units(self, stage: str) -> float:
        return float(self.stats["stage_ms"].get(stage, DEFAULT_STAGE_MS.get(stage, 100.0)))

    def _prior_rate(self) -> float:
        """Historical throughput in units/second."""
        return 1000.0 / max(0.15, float(self.stats.get("rate_factor", 1.0)))

    def _prior_eta(self, remaining_units: float) -> float:
        return max(0.0, remaining_units) / max(0.05, self._prior_rate())

    # ------------------------------------------------------------------ plan
    def begin(self, phase: str = "准备同步", detail: str = "") -> None:
        """Initialise total work estimate (fixed stages); sessions are added later."""
        with self._lock:
            self.phase = phase
            self.detail = detail
            self._stage_planned = {s: self.stage_units(s) for s in DEFAULT_STAGE_MS}
            self._stage_planned["sessions"] = 0.0
            self._stage_done = {s: 0.0 for s in DEFAULT_STAGE_MS}
            self._stage_done["sessions"] = 0.0
            self.total_units = sum(self._stage_planned.values())
            self.stage = "prepare"
            self._stage_t0 = time.time()
            self._emit(force=True)

    def _close_stage_timer(self) -> None:
        """Accumulate the current stage's elapsed time once (idempotent)."""
        now = time.time()
        if self.stage and self._stage_t0:
            self._stage_actual_ms[self.stage] = self._stage_actual_ms.get(self.stage, 0.0) + max(
                0.0, (now - self._stage_t0) * 1000.0
            )
            self._stage_t0 = now

    def begin_stage(self, stage: str, detail: str = "") -> None:
        with self._lock:
            self._close_stage_timer()
            self.stage = stage
            self.phase = STAGE_LABELS.get(stage, stage)
            self.detail = detail
            self._emit(force=True)

    def add_session_plan(self, plan: dict[str, float], total_count: Optional[int] = None) -> None:
        """Register per-session work estimates (ms units) for a sync scope."""
        with self._lock:
            added = 0.0
            for sid, ms in plan.items():
                est = max(MIN_SESSION_MS, float(ms))
                self._session_plan[sid] = est
                added += est
            self.total_units += added
            self._stage_planned["sessions"] = self._stage_planned.get("sessions", 0.0) + added
            if total_count is not None:
                self._sessions_total += int(total_count)
            else:
                self._sessions_total += len(plan)
            self._emit(force=True)

    def advance(self, units: float, detail: Optional[str] = None) -> None:
        with self._lock:
            u = max(0.0, float(units))
            self.done_units += u
            self._stage_done[self.stage] = self._stage_done.get(self.stage, 0.0) + u
            if detail is not None:
                self.detail = detail
            self._emit()

    def session_started(self, sid: str) -> None:
        """Mark the start of a session so the bar can advance smoothly inside long sessions."""
        with self._lock:
            self._cur_sid = sid
            self._cur_plan = max(MIN_SESSION_MS, float(self._session_plan.get(sid, self.stats.get("session_ms_avg", DEFAULT_SESSION_MS))))
            self._cur_t0 = time.time()
            self._emit()

    def _cur_session_units(self, now: float) -> float:
        if not self._cur_sid or not self._cur_t0:
            return 0.0
        elapsed_ms = max(0.0, (now - self._cur_t0) * 1000.0)
        return min(self._cur_plan, elapsed_ms)

    def session_done(self, sid: str, actual_ms: float, title: str = "") -> None:
        with self._lock:
            if sid == self._cur_sid:
                self._cur_sid = ""
                self._cur_plan = 0.0
                self._cur_t0 = 0.0
            planned = self._session_plan.get(sid)
            if planned is None:
                planned = max(MIN_SESSION_MS, float(self.stats.get("session_ms_avg", DEFAULT_SESSION_MS)))
                self._session_plan[sid] = planned
                self.total_units += planned
                self._stage_planned["sessions"] = self._stage_planned.get("sessions", 0.0) + planned
            self._session_actual[sid] = max(0.2, float(actual_ms))
            self.done_units += planned
            self._stage_done["sessions"] = self._stage_done.get("sessions", 0.0) + planned
            self._sessions_done += 1
            self.detail = f"处理会话：{title}" if title else f"处理会话 {sid[:8]}"
            self._emit()

    def end_stage(self, stage: str, detail: Optional[str] = None) -> None:
        with self._lock:
            if self.stage == stage:
                self._close_stage_timer()
            # Bring the finished stage exactly to its planned boundary so unused
            # estimates never inflate the remaining time of later stages.
            planned = float(self._stage_planned.get(stage, 0.0))
            done = float(self._stage_done.get(stage, 0.0))
            if planned > done:
                self.done_units += planned - done
                self._stage_done[stage] = planned
            if self.stage == stage:
                self._stage_t0 = 0.0
            if detail is not None:
                self.detail = detail
            self._emit(force=True)

    # ------------------------------------------------------------------ compute
    def _remaining_units(self, now: float) -> float:
        remaining = 0.0
        try:
            cur_idx = STAGE_ORDER.index(self.stage)
        except ValueError:
            cur_idx = 0
        for idx, st in enumerate(STAGE_ORDER):
            planned = float(self._stage_planned.get(st, 0.0))
            if idx < cur_idx:
                continue
            if idx == cur_idx:
                if st == "sessions":
                    done = float(self._stage_done.get("sessions", 0.0)) + self._cur_session_units(now)
                    remaining += max(0.0, planned - done)
                else:
                    elapsed_ms = (now - self._stage_t0) * 1000.0 if self._stage_t0 else 0.0
                    remaining += max(0.0, planned - max(0.0, elapsed_ms))
            else:
                remaining += planned
        return remaining

    def _rate(self, completed_units: float, elapsed: float) -> float:
        """Blended throughput in units/second (historical prior + measured this run)."""
        prior_rate = self._prior_rate()
        return (max(0.0, completed_units) + prior_rate * PRIOR_SECONDS) / max(0.001, elapsed + PRIOR_SECONDS)

    def _stage_fraction(self, stage: str, now: float) -> float:
        if stage == "sessions":
            sp = float(self._stage_planned.get("sessions", 0.0))
            sd = float(self._stage_done.get("sessions", 0.0)) + self._cur_session_units(now)
            return max(0.0, min(1.0, sd / sp)) if sp > 0 else 0.0
        planned = float(self._stage_planned.get(stage, 0.0))
        if planned <= 0:
            return 0.0
        elapsed_ms = (now - self._stage_t0) * 1000.0 if self._stage_t0 else 0.0
        return max(0.0, min(1.0, elapsed_ms / planned))

    def _snapshot(self) -> dict:
        now = time.time()
        elapsed = max(0.0, now - self.t0)
        if self._finished:
            percent = 100
            eta: Optional[float] = 0.0
        else:
            start, end = STAGE_BANDS.get(self.stage, (0.0, 99.0))
            frac = self._stage_fraction(self.stage, now)
            percent = int(start + (end - start) * frac)
            percent = max(0, min(99, percent))
            remaining = self._remaining_units(now)
            if elapsed < 0.25:
                eta = None
            else:
                completed = max(0.0, self.total_units - remaining)
                rate = self._rate(completed, elapsed)
                eta = remaining / max(0.05, rate)
                if eta < 0.6:
                    eta = 0.0
        return {
            "reason": self.reason,
            "percent": int(percent),
            "phase": self.phase,
            "stage": self.stage,
            "detail": self.detail,
            "elapsed_sec": round(elapsed, 2),
            "eta_sec": (round(eta, 2) if eta is not None else None),
            "done": bool(self._finished),
            "ok": bool(self._ok),
            "sessions_done": self._sessions_done,
            "sessions_total": self._sessions_total,
            "done_units": round(self.done_units, 1),
            "total_units": round(self.total_units, 1),
        }

    def _emit(self, force: bool = False) -> None:
        now = time.time()
        if not force and now - self._last_emit < 0.1:
            return
        self._last_emit = now
        try:
            snap = self._snapshot()
            self.percent = snap["percent"]
            self.eta_sec = snap["eta_sec"]
            self.cb(snap)
        except Exception:
            pass

    # ------------------------------------------------------------------ finish
    def finish(self, ok: bool = True) -> None:
        with self._lock:
            if self._finished:
                return
            now = time.time()
            self._close_stage_timer()
            self._finished = True
            self._ok = bool(ok)
            self.done_units = self.total_units
            self.phase = "同步完成" if ok else "同步结束（有警告/错误，详见日志）"
            self.detail = ""
            actual_ms = max(1.0, (now - self.t0) * 1000.0)
            # --- calibrate stats for the next run ---
            try:
                if self.total_units > 50.0:
                    factor = actual_ms / self.total_units
                    old_factor = float(self.stats.get("rate_factor", 1.0))
                    self.stats["rate_factor"] = round(max(0.15, min(8.0, old_factor * 0.5 + factor * 0.5)), 4)
                for st, ms in self._stage_actual_ms.items():
                    if st in self.stats["stage_ms"] and ms > 0:
                        old = float(self.stats["stage_ms"][st])
                        self.stats["stage_ms"][st] = round(max(20.0, min(60000.0, old * 0.6 + ms * 0.4)), 1)
                # Learn session timing only from runs that did real work: fast-path cache
                # hits measure ~1ms and would otherwise drag the average down artificially.
                vals = [v for v in self._session_actual.values() if v >= 3.0]
                if vals:
                    avg = sum(vals) / len(vals)
                    old_avg = float(self.stats.get("session_ms_avg", DEFAULT_SESSION_MS))
                    self.stats["session_ms_avg"] = round(max(5.0, min(5000.0, old_avg * 0.6 + avg * 0.4)), 2)
                self.stats["runs"] = int(self.stats.get("runs", 0)) + 1
                self.stats["last_actual_ms"] = round(actual_ms, 1)
                self._save_stats()
            except Exception:
                pass
            self._emit(force=True)


# ----------------------------------------------------------------------------
# Iterator wrapper: times each session iteration without touching the loop body
# ----------------------------------------------------------------------------
class SessionProgressIter:
    """Wrap a session-id iterator; reports each session's actual duration on advance."""

    def __init__(self, sids, tracker: Optional[ProgressTracker], title_of: Optional[Callable[[str], str]] = None, cache=None):
        self._it = iter(sids)
        self._tracker = tracker
        self._title_of = title_of or (lambda sid: sid[:8])
        self._cache = cache
        self._cur: Optional[str] = None
        self._t0 = 0.0

    def __iter__(self):
        return self

    def _finish_cur(self) -> None:
        if self._cur is None:
            return
        sid = self._cur
        ms = max(0.2, (time.time() - self._t0) * 1000.0)
        self._cur = None
        if self._tracker is not None:
            try:
                self._tracker.session_done(sid, ms, self._title_of(sid))
            except Exception:
                pass
        # Only remember durations of sessions that actually did work (not cache hits).
        if self._cache is not None and ms >= 3.0:
            try:
                self._cache.note_timing(sid, ms)
            except Exception:
                pass

    def __next__(self):
        self._finish_cur()
        nxt = next(self._it)
        self._cur = nxt
        self._t0 = time.time()
        if self._tracker is not None:
            try:
                self._tracker.session_started(nxt)
            except Exception:
                pass
        return nxt

    def close(self) -> None:
        self._finish_cur()
