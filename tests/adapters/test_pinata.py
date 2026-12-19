import json
import tempfile
from dataclasses import replace
from pathlib import Path
from unittest import TestCase

from modelhub_archiver.adapters import PinataBundlePublisher, PinataError
from modelhub_archiver.adapters.http import HttpResponse

from .support import CannedOpener, TransportError, example_config, reply

URL = "https://api.pinata.cloud/pinning/pinFileToIPFS"
CID = "bafkreigh2akiscaildcqabsyg3dfr6chu3fgpregiymsck7e7aqa4s52zy"
JWT = "header.payload.signature"


class PinataTests(TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.bundle = Path(tmp.name) / "bundle.json"
        self.content = b'{"schema":"modelhub.manifest/1"}' + bytes(range(256))
        self.bundle.write_bytes(self.content)
        self.pin = example_config().pin
        self.opener = CannedOpener()
        self.environ = {"PINATA_JWT": JWT}

    def publisher(self) -> PinataBundlePublisher:
        return PinataBundlePublisher(self.pin, opener=self.opener, environ=self.environ)

    def test_posts_multipart_with_cid_version_1_and_returns_cid(self) -> None:
        self.opener.add(URL, reply({"IpfsHash": CID, "PinSize": 288, "isDuplicate": False}))
        self.assertEqual(self.publisher().publish(self.bundle), CID)
        request = self.opener.requests[0]
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.get_header("Authorization"), f"Bearer {JWT}")
        content_type = request.get_header("Content-type")
        self.assertTrue(content_type.startswith("multipart/form-data; boundary="))
        boundary = content_type.split("boundary=", 1)[1].encode()
        body = b"".join(request.data)
        self.assertEqual(int(request.get_header("Content-length")), len(body))
        parts = body.split(b"--" + boundary)
        self.assertEqual(parts[0], b"")
        self.assertEqual(parts[-1], b"--\r\n")
        fields = {}
        for part in parts[1:-1]:
            head, _, value = part.partition(b"\r\n\r\n")
            name = head.split(b'name="', 1)[1].split(b'"', 1)[0].decode()
            self.assertTrue(value.endswith(b"\r\n"))
            fields[name] = (head, value[:-2])
        self.assertEqual(sorted(fields), ["file", "pinataMetadata", "pinataOptions"])
        self.assertEqual(json.loads(fields["pinataOptions"][1]), {"cidVersion": 1})
        self.assertEqual(fields["file"][1], self.content)
        self.assertIn(b'filename="manifest.json"', fields["file"][0])
        self.assertNotIn(JWT.encode(), body)

    def test_jwt_comes_from_the_named_variable_at_publish_time(self) -> None:
        self.opener.add(URL, reply({"IpfsHash": CID}))
        self.pin = replace(self.pin, pinata_jwt_env="OTHER_JWT",
                           pinata_api_url="https://pin.example/")
        publisher = self.publisher()
        for value in (None, "", "   ", "two words"):
            self.environ.pop("OTHER_JWT", None)
            if value is not None:
                self.environ["OTHER_JWT"] = value
            with self.assertRaisesRegex(PinataError, "OTHER_JWT"):
                publisher.publish(self.bundle)
        self.assertEqual(self.opener.requests, [])
        self.environ["OTHER_JWT"] = "later"
        self.opener.add("https://pin.example/pinning/pinFileToIPFS", reply({"IpfsHash": CID}))
        self.assertEqual(publisher.publish(self.bundle), CID)
        self.assertEqual(self.opener.requests[0].get_header("Authorization"), "Bearer later")

    def test_failures_raise_without_leaking_the_jwt(self) -> None:
        outcomes = [reply({"error": JWT}, 401), reply({"error": "x"}, 500), reply({"ok": 1}),
                    reply({"IpfsHash": ""}), reply({"IpfsHash": "ipfs://" + CID}),
                    reply([CID]), HttpResponse(200, {}, b"not json"),
                    TransportError("URLError: no HTTP reply")]
        for outcome in outcomes:
            opener = CannedOpener()
            opener.add(URL, outcome)
            publisher = PinataBundlePublisher(self.pin, opener=opener, environ=self.environ)
            with self.assertRaises(PinataError) as caught:
                publisher.publish(self.bundle)
            self.assertNotIn(JWT, str(caught.exception))
            self.assertEqual(len(opener.requests), 1)

    def test_missing_bundle(self) -> None:
        with self.assertRaises(PinataError):
            self.publisher().publish(self.bundle.with_name("absent.json"))
        self.assertEqual(self.opener.requests, [])

    def test_bundle_changing_during_upload_is_refused(self) -> None:
        def shrinking(request, timeout):  # type: ignore[no-untyped-def]
            self.bundle.write_bytes(b"short")
            b"".join(request.data)
            return reply({"IpfsHash": CID})

        publisher = PinataBundlePublisher(self.pin, opener=shrinking, environ=self.environ)
        with self.assertRaisesRegex(PinataError, "changed size"):
            publisher.publish(self.bundle)
