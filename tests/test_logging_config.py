from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from ahrc.logging_config import DEFAULT_FILE_PATH, load_logging_config


class LoggingConfigTests(unittest.TestCase):
    def test_missing_file_uses_debug_defaults(self) -> None:
        config = load_logging_config(Path("does-not-exist.toml"))

        self.assertEqual("DEBUG", config.ui_level)
        self.assertEqual("DEBUG", config.file_level)
        self.assertEqual(DEFAULT_FILE_PATH, config.file_path)

    def test_toml_can_set_ui_and_file_levels_independently(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "ahrc.toml"
            path.write_text('[logging]\nui_level = "warning"\nfile_level = "ERROR"\nfile_path = "logs/console.log"\n', encoding="utf-8")

            config = load_logging_config(path)

        self.assertEqual("WARNING", config.ui_level)
        self.assertEqual("ERROR", config.file_level)
        self.assertEqual(Path("logs/console.log"), config.file_path)

    def test_invalid_level_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "ahrc.toml"
            path.write_text('[logging]\nui_level = "VERBOSE"\n', encoding="utf-8")

            with self.assertRaisesRegex(ValueError, "logging.ui_level"):
                load_logging_config(path)
