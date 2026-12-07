import contextlib
import io
import os
import unittest
from unittest.mock import AsyncMock, patch

from maximus.backend.scripts.retain import parse_args, run, validate_database_target


class RetentionScriptTests(unittest.IsolatedAsyncioTestCase):
    def test_dry_run_is_the_default_and_database_name_is_checked(self):
        args = parse_args(["--expected-database", "maximus_staging"])
        self.assertFalse(args.execute)
        self.assertEqual(validate_database_target(
            "maximus_staging", "postgresql+psycopg:///maximus_staging"), "maximus_staging")
        with self.assertRaisesRegex(RuntimeError, "does not match"):
            validate_database_target("maximus_staging", "postgresql+psycopg:///governanca_staging")

    async def test_dry_run_reports_preview_without_running_deletions(self):
        expected = {"as_of": "2026-12-07T00:00:00+00:00", "eligible_for_deletion": {"runs": 2},
                    "old_open_runs": {"total": 1, "lease_null_manual_review": 1,
                                      "lease_expired_pending_recovery": 0}}
        with patch.dict(os.environ, {"DATABASE_URL": "postgresql+psycopg:///maximus_staging"}), \
             patch("maximus.backend.scripts.retain.retention_preview", new=AsyncMock(return_value=expected)), \
             patch("maximus.backend.scripts.retain.retain_daily", new=AsyncMock()) as delete, \
             contextlib.redirect_stdout(io.StringIO()) as output:
            result = await run(["--expected-database", "maximus_staging", "--dry-run"])
        delete.assert_not_awaited()
        self.assertEqual(result["result"], "dry_run")
        self.assertEqual(result["eligible_for_deletion"], expected["eligible_for_deletion"])
        self.assertIn('"database": "maximus_staging"', output.getvalue())


if __name__ == "__main__":
    unittest.main()
