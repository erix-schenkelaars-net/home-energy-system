#!/usr/bin/env python3
"""
test_check_updates_pub.py
=========================
Unit tests for tools/check_updates.py, without network: get_json is replaced by a fake PyPI.

Pinned: a release whose Requires-Python excludes the service's Python is never offered as the
version to take (on 2026-12-18 the report offered numpy 2.5.5, which needs >= 3.12, to a 3.11 image).

Run with:  python -m pytest tools/test_check_updates_pub.py -v
"""

import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

_here = str(Path(__file__).resolve().parent)
if _here not in sys.path:
    sys.path.insert(0, _here)

import check_updates as cu  # noqa: E402


def _ago(days):
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()


FAKE = {"info": {"version": "2.5.5"}, "releases": {
    "2.1.3": [{"upload_time_iso_8601": _ago(400), "requires_python": ">=3.10"}],
    "2.4.6": [{"upload_time_iso_8601": _ago(200), "requires_python": ">=3.11"}],
    "2.5.5": [{"upload_time_iso_8601": _ago(30), "requires_python": ">=3.12"}],
    "2.6.0": [{"upload_time_iso_8601": _ago(2), "requires_python": ">=3.12"}],
}}


def _fake_get_json(url):
    return {"vulnerabilities": []} if url.count("/") > 5 else FAKE


class TestPyOk(unittest.TestCase):
    def test_specs(self):
        self.assertTrue(cu.py_ok(">=3.12", "3.13"))
        self.assertFalse(cu.py_ok(">=3.12", "3.11"))
        self.assertTrue(cu.py_ok(">=3.7,<3.11", "3.10"))
        self.assertFalse(cu.py_ok(">=3.7,<3.11", "3.11"))
        self.assertTrue(cu.py_ok(">=3.9,!=3.9.1", "3.11"))
        self.assertTrue(cu.py_ok("==3.11.*", "3.11"))

    def test_unknown_is_allowed(self):
        self.assertTrue(cu.py_ok(None, "3.11"))
        self.assertTrue(cu.py_ok(">=3.12", None))
        self.assertTrue(cu.py_ok("weird", "3.11"))


class TestTake(unittest.TestCase):
    @patch.object(cu, "get_json", _fake_get_json)
    def test_python_311_gets_newest_that_installs(self):
        newest, _, take, _, _ = cu.pypi_report("numpy", "2.1.3", "3.11")
        self.assertEqual(newest, "2.6.0")
        self.assertEqual(take, "2.4.6")

    @patch.object(cu, "get_json", _fake_get_json)
    def test_python_313_gets_newest_old_enough(self):
        self.assertEqual(cu.pypi_report("numpy", "2.1.3", "3.13")[2], "2.5.5")

    @patch.object(cu, "get_json", _fake_get_json)
    def test_unknown_python_keeps_old_behaviour(self):
        self.assertEqual(cu.pypi_report("numpy", "2.1.3")[2], "2.5.5")


if __name__ == "__main__":
    unittest.main()
