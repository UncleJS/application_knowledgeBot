# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 UncleJS
"""Worker robustness: job-recovery policy, parse timeout in a child process, tokenizer choice.
No database or model server needed."""

import operator
import time
from datetime import datetime, timedelta

import pytest

from app.ingest import supervise
from app.ingest.parse import TOKENIZER_ID, tokenizer_for

NOW = datetime(2026, 12, 19, 10, 0, 0)


def test_stale_action_leaves_live_jobs_alone():
    assert supervise.stale_action(1, NOW - timedelta(seconds=30), NOW) is None
    assert supervise.stale_action(3, NOW - timedelta(seconds=30), NOW) is None


def test_stale_action_requeues_dead_jobs():
    assert supervise.stale_action(1, NOW - timedelta(minutes=11), NOW) == "requeue"
    assert supervise.stale_action(2, None, NOW) == "requeue"      # never heartbeated


def test_stale_action_fails_after_max_attempts():
    assert supervise.stale_action(3, None, NOW) == "fail"
    assert supervise.stale_action(5, NOW - timedelta(hours=1), NOW) == "fail"
    assert "3 attempts" in supervise.GAVE_UP_ERROR


def test_startup_action_reclaims_every_running_job():
    # still running at startup = crash/kill (a graceful stop re-queues): reclaimed whatever the
    # heartbeat age, and the attempt counts
    assert supervise.startup_action(1, NOW - timedelta(seconds=30), NOW) == "requeue"
    assert supervise.startup_action(2, NOW - timedelta(seconds=30), NOW) == "requeue"
    assert supervise.startup_action(3, NOW - timedelta(seconds=30), NOW) == "fail"
    assert supervise.startup_action(1, NOW - timedelta(minutes=11), NOW) == "requeue"
    assert supervise.startup_action(2, None, NOW) == "requeue"
    assert supervise.startup_action(3, None, NOW) == "fail"


def test_parse_timeout_scales_with_pages():
    assert supervise.parse_timeout(1800, None) == 1800
    assert supervise.parse_timeout(1800, 10) == 1800
    assert supervise.parse_timeout(1800, 500) == 500 * supervise.SECONDS_PER_PAGE


def test_run_in_child_returns_result():
    assert supervise.run_in_child(operator.add, (2, 3), timeout_s=60) == 5


def test_run_in_child_reports_errors():
    with pytest.raises(supervise.ChildError, match="ValueError"):
        supervise.run_in_child(int, ("not a number",), timeout_s=60)


def test_run_in_child_kills_on_timeout():
    t0 = time.monotonic()
    with pytest.raises(supervise.ChildTimeout):
        supervise.run_in_child(time.sleep, (60,), timeout_s=2)
    assert time.monotonic() - t0 < 30


def test_run_in_child_stops_on_request():
    with pytest.raises(supervise.ChildStopped):
        supervise.run_in_child(time.sleep, (60,), timeout_s=60, should_stop=lambda: True)


def test_tokenizer_for_embed_model():
    assert TOKENIZER_ID == "BAAI/bge-m3"
    assert tokenizer_for("bge-m3") == "BAAI/bge-m3"
    assert tokenizer_for("bge-m3:latest") == "BAAI/bge-m3"
    assert tokenizer_for("qwen3-embedding:0.6b").startswith("Qwen/")
    assert tokenizer_for("something-else") == TOKENIZER_ID
    assert tokenizer_for(None) == TOKENIZER_ID
