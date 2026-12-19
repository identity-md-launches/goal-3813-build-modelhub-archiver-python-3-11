from dataclasses import replace
from unittest import TestCase

from modelhub_archiver.adapters import HfHubClient, HubError
from modelhub_archiver.adapters.http import HttpResponse
from modelhub_archiver.core.ports import Model, Revision

from .support import CannedOpener, TransportError, example_config, reply

API = "https://huggingface.co/api/models"
SHA = "a" * 40


def listing(tag: str | None = "text-generation", size: int = 100) -> str:
    extra = f"&pipeline_tag={tag}" if tag else ""
    return f"{API}?sort=downloads&direction=-1&limit={size}{extra}"


def item(repo: str, downloads: int, tag: str | None = "text-generation", **more: object) -> dict:
    return {"id": repo, "downloads": downloads, "pipeline_tag": tag, **more}


def info(size: int = 10, sha: str = SHA, **more: object) -> HttpResponse:
    return reply({"sha": sha, "siblings": [{"rfilename": "a", "size": size}], **more})


class HubTests(TestCase):
    def setUp(self) -> None:
        self.discovery = example_config().discovery
        self.opener = CannedOpener()
        self.sleeps: list[float] = []

    def client(self, **changes: object) -> HfHubClient:
        options = {k: changes.pop(k) for k in list(changes)
                   if k in ("retries", "page_size", "max_pages", "backoff_seconds")}
        return HfHubClient(replace(self.discovery, **changes), opener=self.opener,
                           sleep=self.sleeps.append, **options)

    def sizes(self, **by_repo: int) -> None:
        for repo, size in by_repo.items():
            self.opener.add(f"{API}/{repo.replace('__', '/')}?blobs=true", info(size))

    def test_lists_in_download_order_with_filters(self) -> None:
        self.opener.add(listing(), reply([
            item("o/big", 900000), item("o/private", 800000, private=True),
            item("o/first", 700000), item("legacy", 600000), {"id": "o/nodl"},
            item("o/wrongtag", 500000, "fill-mask"), item("o/second", 20000),
            item("o/low", 9999), item("o/never", 9998),
        ]))
        self.sizes(o__big=self.discovery.max_bytes_per_repo + 1, o__first=5, o__second=6)
        found = list(self.client().models(20))
        self.assertEqual(found, [Model("o/first", 700000, "text-generation"),
                                 Model("o/second", 20000, "text-generation")])
        self.assertNotIn(f"{API}/o/low?blobs=true", self.opener.urls)
        request = self.opener.requests[0]
        self.assertEqual(request.get_method(), "GET")
        self.assertIsNone(request.get_header("Authorization"))

    def test_limit_is_capped_and_lazy(self) -> None:
        self.opener.add(listing(), reply([item(f"o/m{i}", 50000 - i) for i in range(5)]))
        self.sizes(o__m0=1, o__m1=1, o__m2=1)
        self.assertEqual([m.repo for m in self.client().models(2)], ["o/m0", "o/m1"])
        self.assertNotIn(f"{API}/o/m2?blobs=true", self.opener.urls)
        self.assertEqual([m.repo for m in self.client(limit=1).models(20)], ["o/m0"])
        self.assertEqual(list(self.client().models(0)), [])

    def test_pages_through_link_header(self) -> None:
        second = f"{API}?cursor=abc&limit=2"
        self.opener.add(listing(size=2), reply(
            [item("o/a", 50000), item("o/b", 40000)],
            headers={"link": f'<{second}>; rel="next"'}))
        self.opener.add(second, reply([item("o/c", 30000)]))
        self.sizes(o__a=1, o__b=1, o__c=1)
        found = [m.repo for m in self.client(page_size=2).models(20)]
        self.assertEqual(found, ["o/a", "o/b", "o/c"])

    def test_page_cap_and_foreign_next_link(self) -> None:
        self.opener.add(listing(), reply([item("o/a", 50000)],
                                         headers={"link": f'<{listing()}>; rel="next"'}))
        self.sizes(o__a=1)
        self.assertEqual(len(list(self.client(max_pages=3).models(20))), 1)
        self.assertEqual(self.opener.urls.count(listing()), 3)
        other = CannedOpener()
        other.add(listing(), reply([item("o/a", 50000)], headers={
            "link": '<https://elsewhere.example/api/models?x=1>; rel="next"'}))
        other.add(f"{API}/o/a?blobs=true", info())
        client = HfHubClient(self.discovery, opener=other, sleep=self.sleeps.append)
        with self.assertRaises(HubError):
            list(client.models(20))

    def test_merges_several_tags_and_any_tag(self) -> None:
        self.opener.add(listing("text-generation"), reply(
            [item("o/a", 90000), item("o/c", 30000)]))
        self.opener.add(listing("fill-mask"), reply(
            [item("o/b", 60000, "fill-mask"), item("O/A", 90000, "fill-mask")]))
        self.sizes(o__a=1, o__b=1, o__c=1)
        client = self.client(pipeline_tags=("text-generation", "fill-mask"))
        self.assertEqual([m.repo for m in client.models(20)], ["o/a", "o/b", "o/c"])
        self.opener.add(listing(None), reply([item("o/x", 50000, None)]))
        self.sizes(o__x=1)
        self.assertEqual(list(self.client(pipeline_tags=()).models(20)),
                         [Model("o/x", 50000, None)])

    def test_retries_through_injected_sleep(self) -> None:
        self.opener.add(listing(), TransportError("timeout"), reply({}, 503),
                        reply({}, 429, {"retry-after": "7"}), reply([item("o/a", 50000)]))
        self.sizes(o__a=1)
        self.assertEqual(len(list(self.client().models(20))), 1)
        self.assertEqual(self.sleeps, [2.0, 4.0, 8.0])
        self.sleeps.clear()
        self.opener.add(f"{API}/o/r?blobs=true", reply({}, 429, {"retry-after": "30"}), info())
        self.client().revision("o/r")
        self.assertEqual(self.sleeps, [30.0])

    def test_gives_up_after_retries_and_never_retries_client_errors(self) -> None:
        self.opener.add(listing(), reply({}, 500))
        with self.assertRaisesRegex(HubError, "HTTP 500"):
            list(self.client(retries=2).models(20))
        self.assertEqual(self.sleeps, [2.0, 4.0])
        self.assertEqual(len(self.opener.requests), 3)
        self.opener.add(f"{API}/o/gone?blobs=true", reply({"error": "x"}, 404))
        with self.assertRaisesRegex(HubError, "HTTP 404"):
            self.client().revision("o/gone")
        self.assertEqual(len(self.opener.requests), 4)

    def test_unreadable_revision_drops_the_model(self) -> None:
        self.opener.add(listing(), reply([item("o/gated", 90000), item("o/ok", 80000)]))
        self.opener.add(f"{API}/o/gated?blobs=true", reply({}, 401))
        self.sizes(o__ok=1)
        self.assertEqual([m.repo for m in self.client().models(20)], ["o/ok"])

    def test_revision_sums_plain_and_lfs_sizes(self) -> None:
        self.opener.add(f"{API}/Org/Name-1.5?blobs=true", reply({"sha": SHA, "siblings": [
            {"rfilename": "config.json", "size": 7},
            {"rfilename": "model.safetensors", "size": 135, "lfs": {"size": 1000, "sha256": "x"}},
        ]}))
        self.assertEqual(self.client().revision("Org/Name-1.5"), Revision(SHA, 1007))

    def test_revision_rejects_bad_replies(self) -> None:
        url = f"{API}/o/r?blobs=true"
        bad: list[HttpResponse] = [
            reply([]), reply({"sha": "main", "siblings": []}), reply({"sha": SHA}),
            reply({"sha": SHA, "siblings": [{"rfilename": "a"}]}),
            reply({"sha": SHA, "siblings": [{"rfilename": "a", "size": True}]}),
            info(private=True), info(disabled=True), HttpResponse(200, {}, b"<html>"),
        ]
        for canned in bad:
            opener = CannedOpener()
            opener.add(url, canned)
            with self.assertRaises(HubError):
                HfHubClient(self.discovery, opener=opener, sleep=self.sleeps.append).revision("o/r")
        for repo in ("gpt2", "../x", "a/b/c", "a/b?x=1", ""):
            with self.assertRaises(HubError):
                self.client().revision(repo)
        self.assertEqual(self.opener.requests, [])

    def test_listing_must_be_an_array(self) -> None:
        self.opener.add(listing(), reply({"error": "x"}))
        with self.assertRaises(HubError):
            list(self.client().models(20))

    def test_constructor_validates(self) -> None:
        with self.assertRaises(ValueError):
            self.client(retries=-1)
        with self.assertRaises(ValueError):
            self.client(page_size=0)
