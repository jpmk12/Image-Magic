"""An iCloud 'not finished indexing' failure explains itself and books its own retry."""
import time

from image_magic import jobs


class _Settings:
    apple_id = "x@y.z"
    auto_sync_hours = 0


def _runner():
    r = jobs.JobRunner.__new__(jobs.JobRunner)
    r.log = [(0, "2026-12-05 09:34:05 INFO     Apple iCloud Photo Library has not finished indexing yet")]
    r.state = jobs.JobState(kind="sync", state="running", started=time.time())
    return r


def test_explanation_and_retry_booking():
    msg = jobs._explain_icloudpd_failure(1, [line for _, line in _runner().log])
    assert "isn't indexed yet" in msg and "icloud.com/photos" in msg
    r = _runner()
    out = r._plan_retry("quick", msg)
    assert "try again in 30 minutes" in out and "attempt 1 of 6" in out
    assert r.retry_at > time.time() + 29 * 60 and r.retry_mode == "quick"
    assert r.retry_due() is None                       # not yet
    r.retry_at = time.time() - 1
    r.state.state = "failed"
    assert r.retry_due() == "quick" and r.retry_at is None
    for _ in range(jobs.RETRY_MAX - 1):
        assert "will try again" in r._plan_retry("quick", msg)
    assert "tried 6 times" in r._plan_retry("quick", msg) and r.retry_at is None
