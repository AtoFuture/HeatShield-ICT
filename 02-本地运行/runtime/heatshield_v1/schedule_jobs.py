"""Bounded, process-local schedule jobs over the existing single-solver lock.

Results are not durable across a server restart. Cancellation is cooperative
at routing/search checkpoints; a running solver is never killed mid-calculation.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from concurrent.futures import CancelledError
import hashlib
import json
import logging
import threading
import time
from typing import Callable

from fastapi import HTTPException

LOG = logging.getLogger(__name__)
TERMINAL = frozenset({'SUCCEEDED', 'PARTIAL', 'FAILED', 'CANCELLED'})


@dataclass
class _Job:
    job_id: str
    input_hash: str
    scenario_id: str | None = None
    created: float = field(default_factory=time.time)
    started: float = field(default_factory=time.monotonic)
    finished: float | None = None
    status: str = 'RUNNING'
    phase: str = 'preparing'
    completed_methods: list[str] = field(default_factory=list)
    result: dict | None = None
    error: dict | None = None
    cancel: threading.Event = field(default_factory=threading.Event)


class ScheduleJobs:
    def __init__(self, solver_lock, *, capacity=8, ttl_seconds=1800):
        self._solver_lock = solver_lock
        self._lock = threading.RLock()
        self._jobs: dict[str, _Job] = {}
        self._capacity = capacity
        self._ttl = ttl_seconds

    def _prune(self):
        now = time.monotonic()
        for key, job in list(self._jobs.items()):
            if job.finished is not None and now - job.finished > self._ttl:
                del self._jobs[key]

    def _snapshot(self, job):
        elapsed = (job.finished or time.monotonic()) - job.started
        return {
            'job_id': job.job_id, 'status': job.status, 'phase': job.phase,
            'created_at_unix': job.created, 'elapsed_seconds': round(elapsed, 1),
            'completed_methods': list(job.completed_methods), 'total_methods': 4,
            'cancel_requested': job.cancel.is_set(),
            'result': job.result, 'error': job.error,
            'storage': 'PROCESS_LOCAL', 'expires_after_completion_seconds': self._ttl,
        }

    def get(self, job_id):
        with self._lock:
            self._prune()
            job = self._jobs.get(job_id)
            if job is None:
                raise HTTPException(404, detail={'code': 'SCHEDULE_JOB_EXPIRED',
                    'message': '计算记录已过期或服务已重启，请重新生成。'})
            return self._snapshot(job)

    def cancel(self, job_id):
        with self._lock:
            self.get(job_id)
            job = self._jobs[job_id]
            if job.status not in TERMINAL:
                job.cancel.set()
                job.status = 'CANCELLING'
            return self._snapshot(job)

    def discard_finished_scenario(self, scenario_id: str):
        """Discard only job results belonging to the exited demo scenario."""
        with self._lock:
            for job_id, job in list(self._jobs.items()):
                if job.scenario_id == scenario_id and job.finished is not None:
                    del self._jobs[job_id]

    def start(self, job_id: str, payload: dict, run: Callable):
        fingerprint = hashlib.sha256(json.dumps(payload, sort_keys=True,
            ensure_ascii=False, allow_nan=False).encode()).hexdigest()
        with self._lock:
            self._prune()
            if job_id in self._jobs:
                job = self._jobs[job_id]
                if job.input_hash != fingerprint:
                    raise HTTPException(409, detail={'code': 'REQUEST_ID_CONFLICT',
                        'message': '该提交编号已用于不同任务，请重新提交。'})
                return self._snapshot(job)
            if not self._solver_lock.acquire(blocking=False):
                raise HTTPException(409, detail={'code': 'SCHEDULE_BUSY',
                    'message': '已有调度正在计算，请等待其完成。'})
            try:
                finished = sorted((j for j in self._jobs.values() if j.finished is not None),
                                  key=lambda j: j.finished)
                while len(self._jobs) >= self._capacity and finished:
                    del self._jobs[finished.pop(0).job_id]
                plan = payload.get("plan")
                scenario_id = plan.get("scenario_id") if isinstance(plan, dict) else None
                job = _Job(job_id, fingerprint, scenario_id=scenario_id)
                self._jobs[job_id] = job
                threading.Thread(target=self._run, args=(job, run),
                                 name='heatshield-schedule', daemon=True).start()
            except BaseException:
                self._jobs.pop(job_id, None)
                self._solver_lock.release()
                raise
            return self._snapshot(job)

    def _run(self, job, run):
        def progress(phase, completed):
            with self._lock:
                job.phase = phase
                job.completed_methods = list(completed)
        result = None
        error = None
        status = 'CANCELLED'
        try:
            if not job.cancel.is_set():
                result = run(progress, job.cancel.is_set)
                status = 'SUCCEEDED' if result.get('status') == 'COMPUTED' else 'PARTIAL'
        except CancelledError:
            status = 'CANCELLED'
        except HTTPException as exc:
            status = 'FAILED'
            error = {'status': exc.status_code, 'detail': exc.detail}
        except Exception as exc:
            LOG.error('Schedule job %s failed (%s)', job.job_id, type(exc).__name__)
            status = 'FAILED'
            error = {'status': 500, 'detail': {'code': 'SCHEDULE_FAILED',
                'message': '调度计算失败，请重新生成。'}}
        finally:
            with self._lock:
                if job.cancel.is_set() or status == 'CANCELLED':
                    status, result, error = 'CANCELLED', None, None
                job.status, job.result, job.error = status, result, error
                job.phase = 'finished'
                job.finished = time.monotonic()
                # A client observing a terminal job can immediately submit again.
                self._solver_lock.release()
