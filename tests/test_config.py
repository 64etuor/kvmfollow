import os
import unittest
from pathlib import Path
from unittest.mock import patch

from kvmfollow.config import load_config, validate

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


class ConfigTests(unittest.TestCase):
    def test_examples_require_an_explicit_token(self):
        for role in ("hub", "node"):
            path = EXAMPLES / f"{role}.example.json"
            with patch.dict(os.environ, {}, clear=True), self.assertRaisesRegex(ValueError, "token"):
                load_config(path, role)
            with patch.dict(os.environ, KVMFOLLOW_TOKEN="sample"):
                self.assertEqual(load_config(path, role)["token"], "sample")

    def test_reject_ambiguous_settings_before_opening_devices(self):
        with patch.dict(os.environ, KVMFOLLOW_TOKEN="sample"):
            cfg = load_config(EXAMPLES / "node.example.json", "node")
        for change in (
            {"channel": True},
            {"clipboard": "false"},
            {"clipboard_expire_minutes": -1},
            {"clipboard_expire_minutes": True},
            {"mouse_pid": cfg["keyboard_pid"]},
            {"monitor": {"command": "m1ddc", "serial": "example", "inputs": {"2": 300}}},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                validate({**cfg, **change}, "node")
