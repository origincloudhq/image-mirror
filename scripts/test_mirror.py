#!/usr/bin/env python3
"""Tests for scripts/mirror.py that need no network. Run: python3 -m unittest discover scripts"""

from __future__ import annotations

import io
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mirror  # noqa: E402

DIGEST = "sha256:" + "0" * 64
TARGET = "ghcr.io/origincloudhq/mirror/registry.k8s.io/kube-scheduler:v1.37.4"
DENIED = (
    "Error: PUT https://ghcr.io/v2/origincloudhq/mirror/registry.k8s.io/kube-scheduler/manifests/"
    f"{DIGEST}: DENIED: requested access to the resource is denied"
)
MISMATCH = f"Error: manifest digest: {DIGEST} does not match requested digest sha256:{'1' * 64}"
NETWORK = "Error: Get https://registry.k8s.io/v2/: dial tcp: lookup registry.k8s.io: no such host"


class RetryableTest(unittest.TestCase):
    def test_denied_is_retried(self):
        self.assertTrue(mirror.retryable(DENIED))

    def test_other_errors_are_not(self):
        for out in (MISMATCH, NETWORK, "", "access denied by policy"):
            with self.subTest(out=out):
                self.assertFalse(mirror.retryable(out))


class CopyTest(unittest.TestCase):
    image = mirror.Image("registry.k8s.io/kube-scheduler", "v1.37.4", DIGEST, None)

    def copy(self, outcomes: list[tuple[bool, str]]):
        sleeps: list[float] = []
        log = io.StringIO()
        with mock.patch.object(mirror, "run", side_effect=outcomes) as run, redirect_stdout(log):
            ok, out = mirror.copy(self.image, TARGET, delays=(10, 30), sleep=sleeps.append)
        return ok, out, run.call_count, sleeps, log.getvalue().splitlines()

    def test_success_first_time(self):
        ok, _, calls, sleeps, log = self.copy([(True, "")])
        self.assertEqual((ok, calls, sleeps, log), (True, 1, [], []))

    def test_denied_then_success(self):
        ok, _, calls, sleeps, log = self.copy([(False, DENIED), (False, DENIED), (True, "")])
        self.assertTrue(ok)
        self.assertEqual((calls, sleeps), (3, [10, 30]))
        self.assertEqual(len(log), 2)
        self.assertTrue(log[0].startswith("retry registry.k8s.io/kube-scheduler:v1.37.4 attempt 2/3 in 10s:"))
        self.assertTrue(log[1].startswith("retry registry.k8s.io/kube-scheduler:v1.37.4 attempt 3/3 in 30s:"))

    def test_denied_every_time_fails_after_three_attempts(self):
        ok, out, calls, sleeps, _ = self.copy([(False, DENIED)] * 3)
        self.assertEqual((ok, out, calls, sleeps), (False, DENIED, 3, [10, 30]))

    def test_digest_mismatch_is_not_retried(self):
        ok, out, calls, sleeps, log = self.copy([(False, MISMATCH)])
        self.assertEqual((ok, out, calls, sleeps, log), (False, MISMATCH, 1, [], []))

    def test_other_error_after_denied_stops(self):
        ok, out, calls, sleeps, _ = self.copy([(False, DENIED), (False, NETWORK)])
        self.assertEqual((ok, out, calls, sleeps), (False, NETWORK, 2, [10]))


if __name__ == "__main__":
    unittest.main()
