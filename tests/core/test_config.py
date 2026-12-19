from dataclasses import FrozenInstanceError
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from unittest import TestCase

from modelhub_archiver.core.config import ConfigError, load_config

EXAMPLE = Path(__file__).resolve().parents[2] / "config/archiver.example.toml"


class ConfigTests(TestCase):
    def setUp(self):
        self.text = EXAMPLE.read_text(encoding="utf-8")
        self.path = Path(self.enterContext(TemporaryDirectory())) / "archiver.toml"

    def load(self, text):
        self.path.write_text(text, encoding="utf-8")
        return load_config(str(self.path))

    def test_example(self):
        cfg = load_config(EXAMPLE)
        self.assertEqual(cfg.discovery.pipeline_tags, ("text-generation",))
        self.assertEqual(cfg.budgets.usdfc_per_month, 5 * 10**18)
        self.assertIsInstance(cfg.paths.database, Path)
        self.assertFalse(cfg.seeding.enabled)
        self.assertFalse(cfg.filecoin.fund)
        self.assertEqual(cfg.filecoin.parallel, 4)
        with self.assertRaises(FrozenInstanceError):
            cfg.cli.command = "other"
        with self.assertRaisesRegex(ConfigError, "chains.calibration.wallet_rpc_url"):
            cfg.validate_for_send()

    def test_send_guard_checks_last_placeholder(self):
        text = re.sub("REPLACE-[A-Z-]+-URL", "http://localhost:1234", self.text)
        text = re.sub("REPLACE-[A-Z-]+-SENDER-ADDRESS", "0x" + "1" * 40, text)
        with self.assertRaisesRegex(ConfigError, "chains.sepolia.registry_address"):
            self.load(text).validate_for_send()
        self.load(text.replace("REPLACE-WITH-REGISTRY-CONTRACT-ADDRESS",
                               "0x" + "2" * 40)).validate_for_send()

    def test_zero_budget_and_unfiltered_tags(self):
        cfg = self.load(self.text.replace('["text-generation"]', '[]')
                        .replace("bytes_per_day = 53687091200", "bytes_per_day = 0"))
        self.assertEqual(cfg.discovery.pipeline_tags, ())
        self.assertEqual(cfg.budgets.bytes_per_day, 0)

    def test_bad_values_name_dotted_key(self):
        for key, value in [
            ("discovery.limit", "true"), ("discovery.limit", "0"),
            ("discovery.min_downloads", "-1"), ("discovery.max_bytes_per_repo", "0"),
            ("discovery.hf_api_url", '"ftp://host"'), ("discovery.sort", '"likes"'),
            ("discovery.pipeline_tags", '["ok", 1]'), ("paths.database", '" "'),
            ("torrent.trackers", '["udp://host:99999"]'),
            ("seeding.enabled", "1"), ("cli.command", '""'), ("cli.timeout_seconds", "0"),
            ("filecoin.network", '"mainnet"'), ("filecoin.parallel", "-1"),
            ("filecoin.fund", '"true"'), ("filecoin.https_mirrors", "0"),
            ("pin.provider", '"other"'), ("pin.pinata_jwt_env", '"bad name"'),
            ("pin.kubo_api_url", '"http://["'), ("chains.sepolia.relation", '"other"'),
            ("chains.sepolia.registry_address", '"bad"'),
            ("chains.calibration.wallet_rpc_url", '"http://"'),
            ("chains.calibration.sender_address", '"0x' + "0" * 40 + '"'),
            ("budgets.usdfc_per_month", "1.5"), ("budgets.eth_gas_per_day", "-1"),
            ("budgets.bytes_per_day", "false"), ("budgets.disk_high_water_bytes", "-1"),
        ]:
            with self.subTest(key=key, value=value):
                field = key.split(".")[-1]
                pattern = rf"^{field} = (?:\[[^\]]*\]|.*)$"
                text = re.sub(pattern, f"{field} = {value}", self.text, count=1, flags=re.M)
                with self.assertRaisesRegex(ConfigError, re.escape(key)):
                    self.load(text)

    def test_missing_unknown_and_malformed(self):
        with self.assertRaisesRegex(ConfigError, "discovery.limit"):
            self.load(self.text.replace("limit = 20", ""))
        with self.assertRaisesRegex(ConfigError, "budgets.typo"):
            self.load(self.text + "\ntypo = 10")
        with self.assertRaisesRegex(ConfigError, "chains.sepolia"):
            self.load(self.text.replace("[chains.sepolia]", "[chains.other]"))
        with self.assertRaisesRegex(ConfigError, "archiver.toml"):
            self.load("[")
