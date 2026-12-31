import logging
import threading
import time
import unittest

from eve_mm.web.jobs import JobManager


def _wait(mgr: JobManager, job_id: str, timeout: float = 5.0):
    """Poll until the job finishes (done/error) or time out."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = mgr.get(job_id)
        if job is not None and job.status in ("done", "error"):
            return job
        time.sleep(0.01)
    raise TimeoutError(f"job {job_id} did not finish within {timeout}s")


class TestJobManager(unittest.TestCase):
    def setUp(self):
        # Under unittest the eve_mm logger has no handlers, so jobs.py's
        # log.exception would print tracebacks to stderr. A NullHandler keeps
        # test output clean without changing production behaviour.
        self._logger = logging.getLogger("eve_mm")
        self._null = logging.NullHandler()
        self._logger.addHandler(self._null)

    def tearDown(self):
        self._logger.removeHandler(self._null)

    def test_successful_job_returns_result(self):
        mgr = JobManager()
        job_id = mgr.submit("test", lambda: 42)
        job = _wait(mgr, job_id)
        self.assertEqual(job.status, "done")
        self.assertEqual(job.result, 42)
        self.assertIsNotNone(job.finished_at)

    def test_failing_job_captures_error(self):
        mgr = JobManager()

        def boom():
            raise ValueError("kaboom")

        job_id = mgr.submit("test", boom)
        job = _wait(mgr, job_id)
        self.assertEqual(job.status, "error")
        self.assertIn("kaboom", job.error)
        self.assertIn("ValueError", job.error)  # error type is recorded too
        self.assertIsNone(job.result)

    def test_get_missing_job_returns_none(self):
        mgr = JobManager()
        self.assertIsNone(mgr.get("does-not-exist"))

    def test_list_jobs_returns_all(self):
        mgr = JobManager()
        id1 = mgr.submit("test", lambda: 1)
        id2 = mgr.submit("test", lambda: 2)
        _wait(mgr, id1)
        _wait(mgr, id2)
        jobs = mgr.list_jobs()
        self.assertEqual(len(jobs), 2)
        self.assertEqual({j.id for j in jobs}, {id1, id2})

    def test_to_dict_shape(self):
        mgr = JobManager()
        job_id = mgr.submit("scan", lambda: {"opps": []})
        job = _wait(mgr, job_id)
        d = job.to_dict()
        self.assertEqual(d["id"], job_id)
        self.assertEqual(d["kind"], "scan")
        self.assertEqual(d["status"], "done")
        self.assertEqual(d["result"], {"opps": []})
        self.assertIsNone(d["error"])

    def test_max_workers_limits_concurrency(self):
        # With max_workers=1, a second job must wait for the first to finish.
        mgr = JobManager(max_workers=1)
        started = []
        release = threading.Event()

        def job_fn():
            started.append(threading.current_thread().name)
            release.wait(timeout=2)
            return "ok"

        id1 = mgr.submit("test", job_fn)
        for _ in range(200):  # wait until the first job actually starts
            if started:
                break
            time.sleep(0.01)
        id2 = mgr.submit("test", job_fn)
        time.sleep(0.05)
        self.assertEqual(len(started), 1)  # second is blocked on the semaphore
        release.set()
        _wait(mgr, id1)
        _wait(mgr, id2)
        self.assertEqual(len(started), 2)  # now both have run


if __name__ == "__main__":
    unittest.main()