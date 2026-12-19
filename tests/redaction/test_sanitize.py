"""Unit coverage of core.diagnostics with artificial, noncredential markers."""

from __future__ import annotations

import ast
import json
from pathlib import Path
from unittest import TestCase

from modelhub_archiver.core.diagnostics import MASK, URL_MASK, sanitize, sanitize_detail
from modelhub_archiver.pipeline._redact import redact

MARKER = "REDACTION_UNIT_MARKER"
TX = "0x" + "ab" * 32
CID = "bafkreiet5yke4muhclkxo224lv77imzbqmmjbhr6apd4ibzd3oshc4zyze"
INFO = "c" * 40
COMMIT = "a" * 40
SOURCE = Path(__file__).resolve().parents[2] / "src" / "modelhub_archiver" / "core" / "diagnostics.py"


class LabelledValueTests(TestCase):
    variants = (
        # api_key: case, whitespace and separator variants
        "api_key={m}", "API_KEY={m}", "Api-Key: {m}", "api key : {m}", "apikey=>{m}",
        "x-api-key:\t{m}", "pinata_api_key={m}", "pinataApiKey={m}", "--api-key {m}",
        "--api-key={m}",
        # quoted and JSON
        "api_key='{m}'", 'api_key="{m} with spaces"', '{{"api_key": "{m}"}}',
        "{{'apiKey': '{m}'}}", '{{\\"api_key\\": \\"{m}\\"}}', 'api_key="{m}',
        # authorization
        "Authorization: Bearer {m}", "authorization={m}", "AUTHORIZATION: Basic {m}",
        "proxy-authorization: {m}", '"Authorization": "Bearer {m}"',
        # access tokens
        "access_token={m}", "Access-Token: {m}", "accessToken: {m}", "ACCESS TOKEN = {m}",
        "--access-token {m}", '{{"access_token":"{m}"}}',
        # URLs, Bearer, JWT, Hugging Face tokens
        "see https://user:{m}@wallet.invalid/rpc", "rpc wallet.invalid/v3?key={m}&x=1",
        "Bearer {m}", "eyJhbGciOiJub25lIn0.eyJ{m}.c2ln",
    )

    def test_every_variant_hides_the_marker_and_keeps_the_rest(self) -> None:
        for template in self.variants:
            text = "error: provider rejected " + template.format(m=MARKER) + " after 3 tries"
            with self.subTest(template=template):
                safe = sanitize(text)
                self.assertNotIn(MARKER, safe)
                self.assertTrue(MASK in safe or URL_MASK in safe)
                self.assertTrue(safe.startswith("error: provider rejected "))
                self.assertTrue(safe.endswith(" after 3 tries") or safe.endswith("tries"))
                self.assertEqual(sanitize(safe), safe)  # stable when applied twice
                self.assertEqual(redact(text), safe)

    def test_hugging_face_user_token_shape_is_masked(self) -> None:
        letters = "RedactionLettersMarker" * 2
        self.assertEqual(sanitize("token hf_" + letters + " used"), "token " + MASK + " used")
        self.assertEqual(sanitize("hf_import hf_hub"), "hf_import hf_hub")

    def test_json_detail_stays_parseable(self) -> None:
        detail = json.dumps({"ref": "r1", "fee": 7, "tx": TX,
                             "error": f"api_key='{MARKER}' token: {MARKER}",
                             "pinataApiKey": MARKER, "nested": [{"access_token": MARKER}]})
        safe = sanitize_detail(detail)
        self.assertNotIn(MARKER, safe)
        value = json.loads(safe)
        self.assertEqual((value["ref"], value["fee"], value["tx"]), ("r1", 7, TX))
        self.assertEqual(value["pinataApiKey"], MASK)
        untouched = json.dumps({"ref": "r1", "tx": TX, "cost": 3})
        self.assertIs(sanitize_detail(untouched), untouched)
        self.assertEqual(sanitize_detail("plain api_key=" + MARKER), "plain api_key=" + MASK)


class PreservationTests(TestCase):
    def test_identifiers_hashes_and_refusals_are_not_masked(self) -> None:
        keep = (
            f"tx {TX} cid {CID} infoHash {INFO} commit {COMMIT}",
            f"ipfs://{CID}/model.safetensors",
            "archive/owner/name model.safetensors.index.json v1.2.3",
            "licence 'other:restricted' is not in the allowlist; read its terms",
            "model.safetensors does not match Hugging Face's hash",
            "stale --parent-hash 0x" + "1" * 64,
            "max_tokens=5 token_count=3 tokens: 4 authorization header missing",
            "<rpc-url> <url> <redacted>",
        )
        for text in keep:
            with self.subTest(text=text):
                self.assertEqual(sanitize(text), text)

    def test_mixed_message_masks_each_secret_and_keeps_identifiers(self) -> None:
        text = (f"upload {CID} failed via https://wallet.invalid/{MARKER} "
                f"(Authorization: Bearer {MARKER}; api_key={MARKER}) tx {TX}")
        safe = sanitize(text)
        self.assertNotIn(MARKER, safe)
        self.assertIn(CID, safe)
        self.assertIn(TX, safe)
        self.assertIn(URL_MASK, safe)
        self.assertIn("api_key=" + MASK, safe)

    def test_masking_happens_before_truncation(self) -> None:
        for pad in range(1985, 2001):
            text = "x" * pad + " api_key=" + MARKER + "_TAIL"
            with self.subTest(pad=pad):
                cut = redact(text)
                self.assertLessEqual(len(cut), 2000)
                for size in range(4, len(MARKER) + 1):
                    self.assertNotIn(MARKER[:size], cut[pad:])
        long = ("api_key=" + MARKER + " ") * 2000
        self.assertNotIn(MARKER, sanitize(long))
        self.assertEqual(len(sanitize(long, limit=500)), 500)


class LongInputTests(TestCase):
    def test_long_runs_are_scanned_in_linear_time(self) -> None:
        import time
        for text in ("x" * 200_000, "a." * 100_000, "a-" * 100_000, "eyJ" + "a" * 200_000,
                     "api_key " * 25_000, "https://" * 25_000):
            with self.subTest(start=text[:8]):
                started = time.perf_counter()
                sanitize(text)
                self.assertLess(time.perf_counter() - started, 2.0)


class ImportTests(TestCase):
    def test_diagnostics_has_no_project_imports(self) -> None:
        tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
        relative = [node for node in ast.walk(tree)
                    if isinstance(node, ast.ImportFrom) and (node.level or 0) > 0]
        absolute = [alias.name for node in ast.walk(tree) if isinstance(node, ast.Import)
                    for alias in node.names]
        self.assertEqual(relative, [])
        self.assertFalse([name for name in absolute if name.startswith("modelhub_archiver")])
