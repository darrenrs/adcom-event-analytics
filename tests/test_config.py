from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from adcom_archive.config import ConfigError, load_config, parse_env_file


class ConfigTests(unittest.TestCase):
    def test_loads_project_env_and_process_environment_wins(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            (root / ".env").write_text(
                """
                # comment
                ADCOM_API_TIMEOUT_SECONDS=30
                ADCOM_ANCHOR_PLAYER_IDS='FIRST, SECOND'
                """,
                encoding="utf-8",
            )
            config = load_config(
                project_root=root,
                environ={"ADCOM_API_TIMEOUT_SECONDS": "15"},
            )
            self.assertEqual(config.api_timeout_seconds(), 15)
            self.assertEqual(config.anchor_player_ids(), ("FIRST", "SECOND"))
            self.assertEqual(config.enrichment_concurrency(), 4)
            self.assertEqual(config.enrichment_requests_per_second(), 8)
            self.assertEqual(config.enrichment_absence_retry_delay_seconds(), 5)
            self.assertEqual(config.enrichment_rate_limit_retry_delay_seconds(), 5)
            self.assertEqual(config.enrichment_transient_retry_delay_seconds(), 60)

    def test_missing_env_is_an_error(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            with self.assertRaisesRegex(ConfigError, "does not exist"):
                load_config(project_root=Path(temporary_directory), environ={})

    def test_duplicate_key_is_an_error(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / ".env"
            path.write_text("ADCOM_API_TOKEN=one\nADCOM_API_TOKEN=two\n")
            with self.assertRaisesRegex(ConfigError, "duplicate key"):
                parse_env_file(path)

    def test_anchor_entries_preserve_order_and_reject_duplicates(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            (root / ".env").write_text(
                "ADCOM_ANCHOR_PLAYER_IDS=FIRST,SECOND,FIRST\n"
            )
            config = load_config(project_root=root, environ={})
            with self.assertRaisesRegex(ConfigError, "duplicate"):
                config.anchor_player_ids()

    def test_paths_from_env_must_be_absolute(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            (root / ".env").write_text("ADCOM_DATABASE_PATH=relative.sqlite\n")
            config = load_config(project_root=root, environ={})
            with self.assertRaisesRegex(ConfigError, "absolute"):
                config.database_path()

    def test_api_values_are_validated_only_when_requested(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            database = root / "archive.sqlite"
            (root / ".env").write_text(f"ADCOM_DATABASE_PATH={database}\n")
            config = load_config(project_root=root, environ={})
            self.assertEqual(config.database_path(), database)
            with self.assertRaisesRegex(ConfigError, "ADCOM_API_BASE_URL"):
                config.api_base_url()

    def test_api_base_is_an_origin_and_placeholders_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            (root / ".env").write_text(
                "\n".join(
                    (
                        "ADCOM_API_BASE_URL=" + "https" + "://api.invalid/api",
                        "ADCOM_API_TOKEN=REPLACE_WITH_API_TOKEN",
                        "ADCOM_ANCHOR_PLAYER_IDS=REPLACE_WITH_PLAYER_ID",
                    )
                )
                + "\n"
            )
            config = load_config(project_root=root, environ={})
            with self.assertRaisesRegex(ConfigError, "only the API origin"):
                config.api_base_url()
            with self.assertRaisesRegex(ConfigError, "placeholder"):
                config.api_token()
            with self.assertRaisesRegex(ConfigError, "placeholder"):
                config.anchor_player_ids()

    def test_enrichment_policy_values_must_be_positive(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            (root / ".env").write_text(
                "ADCOM_ENRICHMENT_CONCURRENCY=0\n"
                "ADCOM_ENRICHMENT_REQUESTS_PER_SECOND=not-a-number\n"
            )
            config = load_config(project_root=root, environ={})
            with self.assertRaisesRegex(ConfigError, "positive integer"):
                config.enrichment_concurrency()
            with self.assertRaisesRegex(ConfigError, "must be a number"):
                config.enrichment_requests_per_second()


if __name__ == "__main__":
    unittest.main()
