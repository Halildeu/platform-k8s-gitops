"""
tests/promotion/test_promotion_lag_baseline.py

The promotion-lag gate in pull-request mode (`--baseline-ref`).

Why this exists: the gate also runs on pull requests that touch the service
catalog or the prod overlay. Run absolutely, it fails on every lag that
stands on the base branch — lags the change did not cause and cannot clear —
so it is red for every such PR whatever the PR contains, and says nothing
about the PR. With a baseline it fails only on a lag the change introduces;
the scheduled run passes no baseline and keeps failing on standing lag.

Each test builds a real git repository (base commit + working-tree change),
so the baseline is read the way CI reads it: `git archive <ref>`. Only the
kustomize render is replaced, by a file inside the same tree.

Run:
    python3 -m unittest tests.promotion.test_promotion_lag_baseline -v
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
_GATE_PATH = _REPO_ROOT / "scripts" / "promotion" / "gate-evidence-check.py"

DIGEST_A = "sha256:" + "a" * 64
DIGEST_B = "sha256:" + "b" * 64
DIGEST_C = "sha256:" + "c" * 64


def _load_gate():
    promo_dir = str(_GATE_PATH.parent)
    if promo_dir not in sys.path:
        sys.path.insert(0, promo_dir)
    spec = importlib.util.spec_from_file_location("gate_evidence_check_lag", _GATE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _days_ago(days: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _ledger(service: str, digest: str, verified_days_ago: int) -> str:
    stamp = _days_ago(verified_days_ago)
    tier = {"status": "GREEN", "checked_at": stamp}
    return json.dumps(
        {
            "service": service,
            "repo": "platform-backend",
            "image": {"digest": digest, "path": "test/test"},
            "promotion": {
                "test": {
                    "smoke_evidence": {
                        "d29_up": tier,
                        "d29_functional": tier,
                        "d29_zanzibar": {**tier, "allow_deny_synthetic": "PASS"},
                    },
                    "verified_at": stamp,
                }
            },
        }
    )


def _catalog(services: dict[str, str]) -> str:
    """services: {name: prod environment state}."""
    lines = ["services:"]
    for name, prod in services.items():
        lines += [
            f"  - name: {name}",
            "    repo: platform-backend",
            "    jwt_validates: false",
            "    environments:",
            "      test: enabled",
            f"      prod: {prod}",
        ]
    return "\n".join(lines) + "\n"


def _render(pins: dict[str, str]) -> str:
    return "".join(
        f"        image: ghcr.io/halildeu/platform-backend-{name}@{digest}\n"
        for name, digest in pins.items()
    )


class PromotionLagBaselineTest(unittest.TestCase):
    def setUp(self) -> None:
        self.mod = _load_gate()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self._git("init", "-q")
        self._git("config", "user.email", "test@example.invalid")
        self._git("config", "user.name", "test")

        # The module reads these three at call time.
        self.mod.REPO_ROOT = self.root
        self.mod.LEDGER_DIR = self.root / "release-candidates"
        self.mod.PROD_OVERLAY = self.root / "kustomize" / "overlays" / "prod"
        # kubectl is replaced; everything else is the real code path.
        self.mod.render_overlay = lambda ref=None: (
            self.mod.PROD_OVERLAY / "render.txt"
        ).read_text()

        # Base: `alpha` was verified 30 days ago on digest A, prod still pins B.
        self._write("docs/operations/services.yaml", _catalog({"alpha": "enabled", "beta": "deferred"}))
        self._write("kustomize/overlays/prod/render.txt", _render({"alpha": DIGEST_B, "beta": DIGEST_B}))
        self._write("release-candidates/platform-backend/alpha-a.json", _ledger("alpha", DIGEST_A, 30))
        self._write("release-candidates/platform-backend/beta-c.json", _ledger("beta", DIGEST_C, 30))
        self._git("add", "-A")
        self._git("commit", "-q", "-m", "base")

    def _git(self, *args: str) -> None:
        subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True)

    def _write(self, rel: str, text: str) -> None:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def _run(self, baseline: str | None) -> tuple[int, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = self.mod.check_promotion_lag(7, baseline)
        return rc, out.getvalue() + err.getvalue()

    # -- the reason the mode exists ------------------------------------------

    def test_standing_lag_still_fails_the_scheduled_run(self) -> None:
        rc, out = self._run(None)
        self.assertEqual(rc, 1, out)
        self.assertIn("alpha: digest=" + DIGEST_A, out)
        self.assertIn("gate FAIL", out)

    def test_a_change_that_leaves_the_lag_picture_alone_passes(self) -> None:
        # Only a catalog entry for a service that never reaches prod is added.
        self._write(
            "docs/operations/services.yaml",
            _catalog({"alpha": "enabled", "beta": "deferred", "gamma": "deferred"}),
        )
        rc, out = self._run("HEAD")
        self.assertEqual(rc, 0, out)
        # The standing lag is still shown, by name, and not silently dropped.
        self.assertIn("already lagging on HEAD", out)
        self.assertIn("alpha: digest=" + DIGEST_A, out)
        self.assertNotIn("gate FAIL", out)

    # -- what a change can still break ---------------------------------------

    def test_bringing_a_lagging_service_into_scope_fails(self) -> None:
        self._write("docs/operations/services.yaml", _catalog({"alpha": "enabled", "beta": "enabled"}))
        rc, out = self._run("HEAD")
        self.assertEqual(rc, 1, out)
        failing = out.split("gate FAIL")[1]
        self.assertIn("beta: digest=" + DIGEST_C, failing)
        self.assertNotIn("alpha:", failing)

    def test_moving_prod_off_the_verified_digest_fails(self) -> None:
        # Start from a base where alpha is in step, then pin prod elsewhere.
        self._write("kustomize/overlays/prod/render.txt", _render({"alpha": DIGEST_A}))
        self._git("add", "-A")
        self._git("commit", "-q", "-m", "alpha promoted")
        self.assertEqual(self._run(None)[0], 0)

        self._write("kustomize/overlays/prod/render.txt", _render({"alpha": DIGEST_C}))
        rc, out = self._run("HEAD")
        self.assertEqual(rc, 1, out)
        self.assertIn("alpha: digest=" + DIGEST_A, out.split("gate FAIL")[1])

    def test_a_newer_verified_generation_is_a_new_lag_not_the_old_one(self) -> None:
        self._write("release-candidates/platform-backend/alpha-c.json", _ledger("alpha", DIGEST_C, 10))
        rc, out = self._run("HEAD")
        self.assertEqual(rc, 1, out)
        self.assertIn("alpha: digest=" + DIGEST_C, out.split("gate FAIL")[1])

    def test_clearing_one_lag_passes_while_another_still_stands(self) -> None:
        self._write("docs/operations/services.yaml", _catalog({"alpha": "enabled", "beta": "enabled"}))
        self._git("add", "-A")
        self._git("commit", "-q", "-m", "two lags")
        self.assertEqual(self._run(None)[0], 1)

        self._write("kustomize/overlays/prod/render.txt", _render({"alpha": DIGEST_A, "beta": DIGEST_B}))
        rc, out = self._run("HEAD")
        self.assertEqual(rc, 0, out)
        self.assertIn("beta: digest=" + DIGEST_C, out)
        self.assertNotIn("alpha: digest=", out.split("already lagging")[1])

    # -- fail-closed ---------------------------------------------------------

    def test_an_unreadable_baseline_counts_every_lag(self) -> None:
        rc, out = self._run("no-such-ref")
        self.assertEqual(rc, 1, out)
        self.assertIn("fail-closed", out)
        self.assertIn("alpha: digest=" + DIGEST_A, out.split("gate FAIL")[1])

    def test_a_baseline_that_cannot_be_evaluated_counts_every_lag(self) -> None:
        # The base commit has no catalog: the gate cannot say what lagged there.
        (self.root / "docs/operations/services.yaml").unlink()
        self._git("add", "-A")
        self._git("commit", "-q", "-m", "catalog missing on base")
        self._write("docs/operations/services.yaml", _catalog({"alpha": "enabled"}))
        rc, out = self._run("HEAD")
        self.assertEqual(rc, 1, out)
        self.assertIn("fail-closed", out)

    def test_the_baseline_is_read_from_the_ref_not_the_working_tree(self) -> None:
        # If the baseline were read from the working tree, every lag would
        # look "already standing" and no change could ever fail.
        self._write("docs/operations/services.yaml", _catalog({"alpha": "enabled", "beta": "enabled"}))
        before = (self.mod.REPO_ROOT, self.mod.LEDGER_DIR, self.mod.PROD_OVERLAY)
        rc, _ = self._run("HEAD")
        self.assertEqual(rc, 1)
        self.assertEqual(before, (self.mod.REPO_ROOT, self.mod.LEDGER_DIR, self.mod.PROD_OVERLAY))


class SplitLagsTest(unittest.TestCase):
    def test_identity_is_service_and_digest(self) -> None:
        mod = _load_gate()
        lags = [
            ("alpha", DIGEST_A, 30, Path("x")),
            ("alpha", DIGEST_C, 10, Path("y")),
            ("beta", DIGEST_A, 30, Path("z")),
        ]
        introduced, standing = mod.split_lags_against_baseline(lags, {("alpha", DIGEST_A)})
        self.assertEqual([(l[0], l[1]) for l in standing], [("alpha", DIGEST_A)])
        self.assertEqual(
            [(l[0], l[1]) for l in introduced], [("alpha", DIGEST_C), ("beta", DIGEST_A)]
        )


if __name__ == "__main__":
    unittest.main()
