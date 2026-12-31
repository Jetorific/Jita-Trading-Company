import logging
import os
import tempfile
import unittest

from eve_mm import logging_setup
from eve_mm.logging_setup import setup_logging


class TestLoggingSetup(unittest.TestCase):
    def setUp(self):
        # reset the global configured flag + drop existing handlers so each test
        # starts from a clean slate (the eve_mm logger is a process-wide singleton)
        logging_setup._configured = False
        logger = logging.getLogger("eve_mm")
        for h in list(logger.handlers):
            logger.removeHandler(h)
            h.close()
        self.tmpdir = tempfile.mkdtemp()

    def tearDown(self):
        logger = logging.getLogger("eve_mm")
        for h in list(logger.handlers):
            logger.removeHandler(h)
            h.close()
        logging_setup._configured = False

    def _flush(self):
        for h in logging.getLogger("eve_mm").handlers:
            h.flush()

    def test_creates_both_log_files(self):
        setup_logging(level=logging.INFO, log_dir=self.tmpdir)
        self.assertTrue(os.path.exists(os.path.join(self.tmpdir, "eve_mm.log")))
        self.assertTrue(os.path.exists(os.path.join(self.tmpdir, "eve_mm_error.log")))

    def test_full_log_captures_info_and_error(self):
        setup_logging(level=logging.INFO, log_dir=self.tmpdir)
        log = logging.getLogger("eve_mm.test_full")
        log.info("info msg")
        log.error("error msg")
        self._flush()
        full = open(os.path.join(self.tmpdir, "eve_mm.log")).read()
        self.assertIn("info msg", full)
        self.assertIn("error msg", full)

    def test_error_log_excludes_info_but_keeps_warning(self):
        setup_logging(level=logging.INFO, log_dir=self.tmpdir)
        log = logging.getLogger("eve_mm.test_err")
        log.info("info msg")
        log.warning("warning msg")
        log.error("error msg")
        self._flush()
        err = open(os.path.join(self.tmpdir, "eve_mm_error.log")).read()
        self.assertNotIn("info msg", err)
        self.assertIn("warning msg", err)
        self.assertIn("error msg", err)

    def test_idempotent_no_duplicate_handlers(self):
        setup_logging(level=logging.INFO, log_dir=self.tmpdir)
        n = len(logging.getLogger("eve_mm").handlers)
        setup_logging(level=logging.INFO, log_dir=self.tmpdir)  # second call = no-op
        self.assertEqual(len(logging.getLogger("eve_mm").handlers), n)

    def test_child_loggers_route_to_eve_mm_handlers(self):
        setup_logging(level=logging.INFO, log_dir=self.tmpdir)
        logging.getLogger("eve_mm.some.deep.module").info("routed msg")
        self._flush()
        full = open(os.path.join(self.tmpdir, "eve_mm.log")).read()
        self.assertIn("routed msg", full)


if __name__ == "__main__":
    unittest.main()