"""Locust users for the load test: one user per tenant, each submitting jobs at a
paced rate and reading them back like a client would.

Not imported by pytest (Locust monkey-patches with gevent); the pass logic is in
``checks.py``. ``run.py`` starts it headless and passes the settings in a JSON file
named by ``BF_LOAD_CONFIG``::

    {"tenants": [{"name": "a", "api_key": "bf_...", "jobs": 100}],
     "target_base": "http://host:port", "rate_per_s": 5.0,
     "wait_for_completion": true, "verify": "/path/cert.pem" | true | false,
     "submitted_log": "/path/submitted.jsonl"}

Every request counts in Locust's statistics (submit, read one job, list jobs).

With ``"clients_per_tenant": n`` it is a submission burst: each tenant has n users who
only submit, without pacing or reading, until the tenant's jobs are all sent.
"""

import json
import os
import random
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

import gevent
from locust import HttpUser, constant, task

CONFIG: dict[str, Any] = json.loads(
    Path(os.environ["BF_LOAD_CONFIG"]).read_text(encoding="utf-8")
)
TERMINAL = {"SUCCEEDED", "FAILED", "CANCELLED", "TIMED_OUT"}
_finished: set[str] = set()
BURST_CLIENTS = int(CONFIG.get("clients_per_tenant") or 0)
# Jobs of a burst not yet taken by one of the tenant's users. No lock: gevent switches
# only at input and output.
_burst_left = {t["name"]: int(t["jobs"]) for t in CONFIG["tenants"]}
_burst_done: set[int] = set()


class TenantUser(HttpUser):
    abstract = True
    wait_time = constant(0)
    fixed_count = max(1, BURST_CLIENTS)
    tenant: dict[str, Any]

    def on_start(self) -> None:
        self.client.headers["Authorization"] = f"Bearer {self.tenant['api_key']}"
        self.client.verify = CONFIG.get("verify", True)
        self.remaining = int(self.tenant["jobs"])
        self.pending: list[str] = []
        self.interval = len(CONFIG["tenants"]) / float(CONFIG["rate_per_s"])
        self.next_submit = time.monotonic()
        self.cycle = 0

    def _submit(self) -> None:
        tag = uuid4().hex
        body = {
            "workflow": {"name": "demo_extraction", "version": "1.0.0"},
            "execution": {"timeout_seconds": 60},
            "requirements": {},
            "input": {"url": f"{CONFIG['target_base']}/index.html?tag={tag}"},
            "retry_policy": {"max_attempts": 1},
        }
        with self.client.post(
            "/api/v1/jobs", json=body, name="POST /api/v1/jobs", catch_response=True
        ) as response:
            if response.status_code != 202:
                response.failure(f"status {response.status_code}")
                return
            job_id = response.json()["id"]
            response.success()
        self.remaining -= 1
        self.pending.append(job_id)
        with Path(CONFIG["submitted_log"]).open("a", encoding="utf-8") as log:
            log.write(
                json.dumps({"tenant": self.tenant["name"], "tag": tag, "job": job_id})
                + "\n"
            )

    def _read_one(self) -> None:
        job_id = self.pending.pop(0)
        response = self.client.get(
            f"/api/v1/jobs/{job_id}", name="GET /api/v1/jobs/[id]"
        )
        if response.ok and response.json()["status"] in TERMINAL:
            return
        self.pending.append(job_id)

    def _burst(self) -> None:
        if _burst_left[self.tenant["name"]] > 0:
            _burst_left[self.tenant["name"]] -= 1
            self._submit()
            return
        _burst_done.add(id(self))
        if (
            len(_burst_done) == len(CONFIG["tenants"]) * BURST_CLIENTS
            and self.environment.runner
        ):
            gevent.spawn(self.environment.runner.quit)
        gevent.sleep(1)

    @task
    def work(self) -> None:
        if BURST_CLIENTS:
            self._burst()
            return
        now = time.monotonic()
        if self.remaining and now >= self.next_submit:
            self._submit()
            self.next_submit += self.interval
        if self.pending:
            self._read_one()
        self.cycle += 1
        if self.cycle % 3 == 0:
            self.client.get("/api/v1/jobs?limit=20", name="GET /api/v1/jobs")
        # Smoke runs have no worker: jobs stay QUEUED, so they read until the run ends.
        if CONFIG["wait_for_completion"] and not self.remaining and not self.pending:
            _finished.add(self.tenant["name"])
            if len(_finished) == len(CONFIG["tenants"]) and self.environment.runner:
                # Not called here: quit() stops this very greenlet before it can end.
                gevent.spawn(self.environment.runner.quit)
                return
        gevent.sleep(random.uniform(0.05, 0.15))


for _index, _tenant in enumerate(CONFIG["tenants"]):
    globals()[f"Tenant{_index}"] = type(
        f"Tenant{_index}", (TenantUser,), {"tenant": _tenant}
    )
