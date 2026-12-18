import copy
import json
import os
import tempfile
import unittest
from pathlib import Path

from astra_mux.config import ConfigError, Provider, load_config

BASE = {
    "host": "127.0.0.1",
    "port": 8317,
    "providers": [
        {
            "name": "p1",
            "base_url": "https://example.test/v1/",
            "api_key_env": "TEST_CONFIG_KEY",
            "priority": 10,
            "apis": ["chat", "responses"],
            "models": ["gpt-6.3-astra"],
            "cooldown_seconds": 5,
            "timeout_seconds": 30,
            "model_map": {"gpt-6.3-astra": "openai/gpt-6.3-astra"},
        }
    ],
}


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name
        os.environ["TEST_CONFIG_KEY"] = "secret"

    def tearDown(self):
        self._tmp.cleanup()
        os.environ.pop("TEST_CONFIG_KEY", None)
        os.environ.pop("TEST_CLIENT_KEY", None)

    def write(self, data):
        path = Path(self.tmp) / "config.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def test_loads_provider_and_normalizes_url(self):
        path = self.write(BASE)
        cfg = load_config(path)
        self.assertEqual(cfg.host, "127.0.0.1")
        self.assertEqual(cfg.port, 8317)
        provider = cfg.providers[0]
        self.assertIsInstance(provider, Provider)
        self.assertEqual(provider.base_url, "https://example.test/v1")
        self.assertEqual(provider.apis, frozenset({"chat", "responses"}))
        self.assertEqual(provider.models, ("gpt-6.3-astra",))
        self.assertEqual(provider.target_model("gpt-6.3-astra"), "openai/gpt-6.3-astra")
        self.assertEqual(provider.target_model("other"), "other")
        self.assertTrue(provider.supports("chat", "gpt-6.3-astra"))
        self.assertFalse(provider.supports("chat", "other"))
        self.assertEqual(provider.api_key(), "secret")

    def test_require_keys_fails_when_missing(self):
        path = self.write(BASE)
        os.environ.pop("TEST_CONFIG_KEY")
        with self.assertRaises(ConfigError):
            load_config(path, require_keys=True)

    def test_duplicate_names_fail(self):
        data = copy.deepcopy(BASE)
        data["providers"].append(copy.deepcopy(data["providers"][0]))
        with self.assertRaises(ConfigError):
            load_config(self.write(data))

    def test_unknown_api_fails(self):
        data = copy.deepcopy(BASE)
        data["providers"][0]["apis"] = ["chat", "embedding"]
        with self.assertRaises(ConfigError):
            load_config(self.write(data))

    def test_bad_port_fails(self):
        data = copy.deepcopy(BASE)
        data["port"] = 0
        with self.assertRaises(ConfigError):
            load_config(self.write(data))

    def test_invalid_json_fails(self):
        path = Path(self.tmp) / "config.json"
        path.write_text("{not json", encoding="utf-8")
        with self.assertRaises(ConfigError):
            load_config(path)

    def test_client_key_env(self):
        data = copy.deepcopy(BASE)
        data["client_api_key_env"] = "TEST_CLIENT_KEY"
        cfg = load_config(self.write(data))
        with self.assertRaises(ConfigError):
            cfg.client_api_key({"OTHER": "x"})
        os.environ["TEST_CLIENT_KEY"] = "tok"
        self.assertEqual(cfg.client_api_key(), "tok")


if __name__ == "__main__":
    unittest.main()

