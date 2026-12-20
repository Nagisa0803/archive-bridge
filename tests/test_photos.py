import gc
import json
import tempfile
import unittest
import urllib.error
import urllib.request
import weakref
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from test_product import FakeTransport, UID, PASSWORD
from archive_bridge import codec
from archive_bridge import photos as photos_mod
from archive_bridge.collector import collect
from archive_bridge.errors import BridgeError
from archive_bridge.image_links import collect_image_links
from archive_bridge.photos import (
    MAX_BYTES,
    _build_opener,
    _build_photo_url,
    _fetch_image,
    _validate_asset_id,
    _validate_public_user_id,
    collect_photos,
)

GEN_ORIG_URL = "https://storage.googleapis.com/synthetic-demo/gen-orig.png"
GEN_TMB_URL = "https://storage.googleapis.com/synthetic-demo/gen-tmb.png"
PROXY_OPENER = SimpleNamespace(proxy=None)


class FakeResponse:
    def __init__(self, body=b"", content_type="image/jpeg", status=200):
        self.status = status
        self.headers = {"Content-Type": content_type}
        self._body = body
        self.closed = False

    def read(self, size=-1):
        if size is None or size < 0:
            return self._body
        return self._body[:size]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.closed = True
        return False


class BigResponse:
    """Streams more than MAX_BYTES even though Content-Length claims otherwise."""

    def __init__(self):
        self.status = 200
        self.headers = {
            "Content-Type": "image/jpeg",
            "Content-Length": "10",
        }

    def read(self, size=-1):
        if size is None or size < 0:
            size = MAX_BYTES + 1
        return b"x" * size

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeOpener:
    def __init__(self, responder):
        self.responder = responder
        self.requests = []

    def open(self, request, timeout=None):
        self.requests.append(request)
        result = self.responder(request)
        if isinstance(result, BaseException):
            raise result
        return result

    @property
    def urls(self):
        return [request.full_url for request in self.requests]

    @property
    def authorizations(self):
        return [request.get_header("Authorization") for request in self.requests]


def redirect_to(url, location, code=302):
    return urllib.error.HTTPError(
        url, code, "Redirect", {"Location": location}, None
    )


def not_found(url):
    return urllib.error.HTTPError(url, 404, "Not Found", {}, None)


class UserPhotoTransport(FakeTransport):
    """FakeTransport returning real schema-encoded User/Get photos."""

    def __init__(self, photos=None, image_urls=None, firebase_token=None):
        super().__init__()
        self.photos = photos or []
        self.image_urls = image_urls or {}
        self.firebase_token = firebase_token
        self.token_refs = []

    def firebase(self, token):
        if self.firebase_token is None:
            return super().firebase(token)

        class TrackedToken(str):
            pass

        value = TrackedToken(self.firebase_token)
        self.token_refs.append(weakref.ref(value))
        return value

    def rpc(self, path, values=None, token=None, version=None):
        if path == "/api.Photo/GetImageURL":
            self.calls.append(path)
            rows = [
                {"assetId": asset, **self.image_urls[asset]}
                for asset in (values or {}).get("assetIds", [])
                if asset in self.image_urls
            ]
            data = {"urlList": rows}
            raw = codec.encode(codec.descriptor(path).output_type, data)
            return (
                codec.decode(codec.descriptor(path).output_type, raw),
                raw,
                {"method": path, "status": "0", "responseBytes": len(raw)},
            )
        data, raw, meta = super().rpc(path, values, token, version)
        if path == "/api.User/Get":
            data["userPublic"]["publicUserId"] = "ABCD1234"
            data["photos"] = self.photos
            raw = codec.encode(codec.descriptor(path).output_type, data)
            data = codec.decode(codec.descriptor(path).output_type, raw)
        return data, raw, meta


class ValidationTests(unittest.TestCase):
    def test_public_user_id_format(self):
        for value in ["ABCD1234", "12345678", "ZZZZ0000"]:
            with self.subTest(value=value):
                self.assertTrue(_validate_public_user_id(value))
        for value in ["", "abc", "ABCD123", "ABCD12345", "ABCD-234", "abcd1234", None]:
            with self.subTest(value=value):
                self.assertFalse(_validate_public_user_id(value))

    def test_public_user_id_rejects_trailing_newline(self):
        for value in ["ABCD1234\n", "ABCD1234\r\n", "\nABCD1234"]:
            with self.subTest(value=value):
                self.assertFalse(_validate_public_user_id(value))

    def test_asset_id_rejects_trailing_newline(self):
        for value in ["photo123\n", "photo123\r\n", "photo123\r"]:
            with self.subTest(value=value):
                self.assertFalse(_validate_asset_id(value))

    def test_public_user_id_with_trailing_newline_rejected_by_collect_photos(self):
        with self.assertRaises(BridgeError) as error:
            collect_photos(
                UserPhotoTransport(), "ABCD1234\n", [], include_photos=True
            )
        self.assertEqual(error.exception.code, "INVALID_PUBLIC_USER_ID")

    def test_asset_id_format_and_traversal_rejection(self):
        for value in ["photo123", "photo-123", "photo_123", "photo.123", "a" * 251]:
            with self.subTest(value=value):
                self.assertTrue(_validate_asset_id(value))
        for value in [
            "",
            ".",
            "..",
            "../etc/passwd",
            "..%2Fetc",
            "/abs",
            "a/b",
            "a" * 252,
            None,
        ]:
            with self.subTest(value=value):
                self.assertFalse(_validate_asset_id(value))

    def test_photo_url_format(self):
        self.assertEqual(
            _build_photo_url("ABCD1234", "user-photo-1"),
            "https://firebasestorage.googleapis.com/v0/b/udc-idolypride/o/"
            "Photo%2FABCD1234%2Fuser-photo-1?alt=media",
        )
        self.assertEqual(
            _build_photo_url("ABCD1234", "user-photo-1", thumbnail=True),
            "https://firebasestorage.googleapis.com/v0/b/udc-idolypride/o/"
            "Photo%2FABCD1234%2Fuser-photo-1_t?alt=media",
        )

    def test_invalid_public_user_id_rejected_by_collect_photos(self):
        for value in ["bad", "ABCD12345", "ABCD-234", ""]:
            with self.subTest(value=value):
                with self.assertRaises(BridgeError) as error:
                    collect_photos(
                        UserPhotoTransport(), value, [], include_photos=True
                    )
                self.assertEqual(error.exception.code, "INVALID_PUBLIC_USER_ID")

    def test_traversal_asset_ids_are_skipped_without_requests(self):
        photos = [
            {"assetId": "..", "imageType": 2},
            {"assetId": "../etc/passwd", "imageType": 2},
            {"assetId": "a/b", "imageType": 2},
        ]
        opener = FakeOpener(lambda request: FakeResponse(b"should-not-fetch"))
        coverage, files, failures = collect_photos(
            UserPhotoTransport(),
            "ABCD1234",
            photos,
            id_token="secret-token",
            include_photos=True,
            opener=opener,
        )
        self.assertEqual(opener.requests, [])
        self.assertEqual(files, [])
        self.assertEqual(failures, [])
        self.assertEqual(coverage["assetSkipped"], 3)
        self.assertEqual(coverage["downloaded"], 0)


class FetchTests(unittest.TestCase):
    def test_user_orig_and_thumbnail_send_firebase_authorization(self):
        opener = FakeOpener(
            lambda request: FakeResponse(b"img:" + request.full_url.encode())
        )
        transport = UserPhotoTransport()
        coverage, files, failures = collect_photos(
            transport,
            "ABCD1234",
            [{"assetId": "user-photo-1", "imageType": 2}],
            id_token="runtime-id-token",
            include_photos=True,
            opener=opener,
        )
        self.assertEqual(
            opener.urls,
            [
                "https://firebasestorage.googleapis.com/v0/b/udc-idolypride/o/"
                "Photo%2FABCD1234%2Fuser-photo-1?alt=media",
                "https://firebasestorage.googleapis.com/v0/b/udc-idolypride/o/"
                "Photo%2FABCD1234%2Fuser-photo-1_t?alt=media",
            ],
        )
        self.assertEqual(
            opener.authorizations,
            ["Firebase runtime-id-token", "Firebase runtime-id-token"],
        )
        self.assertEqual(failures, [])
        self.assertEqual(
            set(coverage),
            {
                "requested",
                "userTotal",
                "generatedTotal",
                "assetSkipped",
                "downloaded",
                "failed",
                "unavailable",
                "bytes",
                "status",
                "imagesDownloaded",
            },
        )
        self.assertTrue(coverage["requested"])
        self.assertEqual(coverage["userTotal"], 1)
        self.assertEqual(coverage["downloaded"], 2)
        self.assertEqual(coverage["bytes"], sum(item["size"] for item in files))
        self.assertEqual(coverage["status"], "complete")
        self.assertTrue(coverage["imagesDownloaded"])
        self.assertEqual(
            [(item["filename"], item["zip_path"], item["variant"]) for item in files],
            [
                ("user-photo-1", "photos/user-photo-1.jpg", "orig"),
                ("user-photo-1_t", "photos/user-photo-1_t.jpg", "tmb"),
            ],
        )

    def test_generated_uses_real_image_links_bundle_without_authorization(self):
        user = {
            "userPublic": {"serverUserId": "SERVER0001"},
            "cards": [],
            "photos": [{"assetId": "gen-photo-1", "imageType": 3}],
        }

        def rpc(path, values=None, token=None, version=None):
            self.assertEqual(path, "/api.Photo/GetImageURL")
            data = {
                "urlList": [
                    {
                        "assetId": "gen-photo-1",
                        "origUrl": GEN_ORIG_URL,
                        "tmbUrl": GEN_TMB_URL,
                    }
                ]
            }
            raw = codec.encode(codec.descriptor(path).output_type, data)
            return codec.decode(codec.descriptor(path).output_type, raw), raw

        extra = {}
        failures = []
        bundle, _coverage = collect_image_links(
            user,
            rpc,
            "game-token",
            "synthetic-master",
            extra,
            failures,
            lambda: None,
            lambda **kw: None,
        )
        self.assertEqual(failures, [])
        self.assertEqual(
            set(bundle["photoLinks"]["gen-photo-1"]),
            {"assetId", "origUrl", "tmbUrl"},
        )
        opener = FakeOpener(lambda request: FakeResponse(b"generated-image"))
        coverage, files, photo_failures = collect_photos(
            UserPhotoTransport(),
            "ABCD1234",
            [{"assetId": "gen-photo-1", "imageType": "PhotoImageType_Generated"}],
            id_token="runtime-id-token",
            include_photos=True,
            opener=opener,
            image_links_bundle=bundle["photoLinks"],
        )
        self.assertEqual(opener.urls, [GEN_ORIG_URL, GEN_TMB_URL])
        self.assertEqual(opener.authorizations, [None, None])
        self.assertEqual(photo_failures, [])
        self.assertEqual(coverage["generatedTotal"], 1)
        self.assertEqual(coverage["downloaded"], 2)
        self.assertEqual(
            [(item["filename"], item["image_type"], item["variant"]) for item in files],
            [
                ("gen-photo-1", "Generated", "orig"),
                ("gen-photo-1_t", "Generated", "tmb"),
            ],
        )

    def test_generated_without_bundle_is_unavailable_without_crash(self):
        opener = FakeOpener(lambda request: FakeResponse(b"never"))
        coverage, files, failures = collect_photos(
            UserPhotoTransport(),
            "ABCD1234",
            [{"assetId": "gen-photo-1", "imageType": 3}],
            include_photos=True,
            opener=opener,
            image_links_bundle=None,
        )
        self.assertEqual(opener.requests, [])
        self.assertEqual(files, [])
        self.assertEqual(failures, [])
        self.assertEqual(coverage["generatedTotal"], 1)
        self.assertEqual(coverage["unavailable"], 1)
        self.assertEqual(coverage["downloaded"], 0)
        self.assertFalse(coverage["imagesDownloaded"])

    def test_asset_type_is_skipped_and_counted(self):
        opener = FakeOpener(lambda request: FakeResponse(b"never"))
        photos = [
            {"assetId": "asset-photo-1", "imageType": 1},
            {"assetId": "asset-photo-2", "imageType": "PhotoImageType_Asset"},
        ]
        coverage, files, failures = collect_photos(
            UserPhotoTransport(),
            "ABCD1234",
            photos,
            include_photos=True,
            opener=opener,
        )
        self.assertEqual(opener.requests, [])
        self.assertEqual(files, [])
        self.assertEqual(failures, [])
        self.assertEqual(coverage["assetSkipped"], 2)
        self.assertEqual(coverage["userTotal"], 0)
        self.assertEqual(coverage["generatedTotal"], 0)
        self.assertEqual(coverage["downloaded"], 0)

    def test_duplicate_asset_ids_are_deduplicated(self):
        opener = FakeOpener(lambda request: FakeResponse(b"one"))
        photos = [
            {"assetId": "dup-photo", "imageType": 2},
            {"assetId": "dup-photo", "imageType": 2},
        ]
        coverage, files, _failures = collect_photos(
            UserPhotoTransport(),
            "ABCD1234",
            photos,
            include_photos=True,
            opener=opener,
        )
        self.assertEqual(coverage["userTotal"], 1)
        self.assertEqual(coverage["downloaded"], 2)
        self.assertEqual(len(opener.requests), 2)
        self.assertEqual(len(files), 2)


class RedirectAndResponseTests(unittest.TestCase):
    def test_same_origin_redirect_preserves_authorization(self):
        initial = _build_photo_url("ABCD1234", "user-photo-1")

        def responder(request):
            if request.full_url == initial:
                return redirect_to(initial, "/v0/b/udc-idolypride/o/other?alt=media")
            return FakeResponse(b"redirected")

        opener = FakeOpener(responder)
        data, error_code, status = _fetch_image(
            initial, id_token="runtime-token", opener=opener
        )
        self.assertEqual(data, b"redirected")
        self.assertIsNone(error_code)
        self.assertIsNone(status)
        self.assertEqual(len(opener.requests), 2)
        self.assertEqual(
            opener.authorizations, ["Firebase runtime-token", "Firebase runtime-token"]
        )
        self.assertTrue(opener.urls[1].startswith("https://firebasestorage.googleapis.com/"))

    def test_cross_origin_redirect_strips_authorization(self):
        initial = _build_photo_url("ABCD1234", "user-photo-1")
        target = "https://storage.googleapis.com/synthetic-demo/moved.jpg"

        def responder(request):
            if request.full_url == initial:
                return redirect_to(initial, target)
            return FakeResponse(b"moved")

        opener = FakeOpener(responder)
        data, error_code, _status = _fetch_image(
            initial, id_token="runtime-token", opener=opener
        )
        self.assertEqual(data, b"moved")
        self.assertIsNone(error_code)
        self.assertEqual(opener.urls, [initial, target])
        self.assertEqual(opener.authorizations, ["Firebase runtime-token", None])

    def test_redirect_to_disallowed_host_is_rejected(self):
        initial = _build_photo_url("ABCD1234", "user-photo-1")
        opener = FakeOpener(
            lambda request: redirect_to(request.full_url, "https://evil.example/x")
        )
        data, error_code, _status = _fetch_image(
            initial, id_token="runtime-token", opener=opener
        )
        self.assertIsNone(data)
        self.assertEqual(error_code, "PHOTO_URL_INVALID")
        self.assertEqual(len(opener.requests), 1)

    def test_partial_content_206_is_rejected_with_status(self):
        opener = FakeOpener(
            lambda request: FakeResponse(b"partial", status=206)
        )
        data, error_code, status = _fetch_image(
            "https://storage.googleapis.com/synthetic-demo/a.jpg", opener=opener
        )
        self.assertIsNone(data)
        self.assertEqual(error_code, "PHOTO_FETCH_FAILED")
        self.assertEqual(status, 206)

        coverage, files, failures = collect_photos(
            UserPhotoTransport(),
            "ABCD1234",
            [{"assetId": "user-photo-1", "imageType": 2}],
            include_photos=True,
            opener=FakeOpener(lambda request: FakeResponse(b"partial", status=206)),
        )
        self.assertEqual(files, [])
        self.assertEqual(coverage["downloaded"], 0)
        self.assertEqual(coverage["failed"], 2)
        self.assertEqual(coverage["status"], "partial")
        self.assertEqual(len(failures), 2)
        for failure in failures:
            self.assertEqual(failure["errorCode"], "PHOTO_FETCH_FAILED")
            self.assertEqual(failure["httpStatus"], 206)

    def test_malformed_redirect_port_is_per_photo_validation_error(self):
        initial = _build_photo_url("ABCD1234", "user-photo-1")
        opener = FakeOpener(
            lambda request: redirect_to(
                request.full_url, "https://storage.googleapis.com:abc/x"
            )
        )
        data, error_code, status = _fetch_image(initial, opener=opener)
        self.assertIsNone(data)
        self.assertEqual(error_code, "PHOTO_URL_INVALID")
        self.assertIsNone(status)

        def responder(request):
            if "bad-photo" in request.full_url:
                return redirect_to(
                    request.full_url, "https://storage.googleapis.com:abc/x"
                )
            return FakeResponse(b"good-photo")

        coverage, files, failures = collect_photos(
            UserPhotoTransport(),
            "ABCD1234",
            [
                {"assetId": "bad-photo", "imageType": 2},
                {"assetId": "good-photo", "imageType": 2},
            ],
            include_photos=True,
            opener=FakeOpener(responder),
        )
        self.assertEqual(coverage["failed"], 2)
        self.assertEqual(coverage["downloaded"], 2)
        self.assertEqual(coverage["status"], "partial")
        self.assertEqual(
            [failure["errorCode"] for failure in failures],
            ["PHOTO_URL_INVALID", "PHOTO_URL_INVALID"],
        )
        self.assertEqual(
            sorted(item["filename"] for item in files),
            ["good-photo", "good-photo_t"],
        )

    def test_more_than_five_redirects_is_rejected(self):
        initial = _build_photo_url("ABCD1234", "user-photo-1")
        opener = FakeOpener(
            lambda request: redirect_to(request.full_url, initial)
        )
        data, error_code, _status = _fetch_image(initial, opener=opener)
        self.assertIsNone(data)
        self.assertEqual(error_code, "PHOTO_TOO_MANY_REDIRECTS")
        self.assertEqual(len(opener.requests), 6)

    def test_initial_url_is_validated(self):
        opener = FakeOpener(lambda request: FakeResponse(b"never"))
        data, error_code, _status = _fetch_image(
            "http://storage.googleapis.com/insecure.jpg", opener=opener
        )
        self.assertIsNone(data)
        self.assertEqual(error_code, "PHOTO_URL_INVALID")
        self.assertEqual(opener.requests, [])

    def test_content_type_is_case_insensitive_and_html_rejected(self):
        opener = FakeOpener(lambda request: FakeResponse(b"jpeg", "IMAGE/JPEG"))
        data, error_code, _status = _fetch_image(
            "https://storage.googleapis.com/synthetic-demo/a.jpg", opener=opener
        )
        self.assertEqual(data, b"jpeg")
        self.assertIsNone(error_code)

        opener = FakeOpener(
            lambda request: FakeResponse(b"<html>", "text/html; charset=utf-8")
        )
        data, error_code, status = _fetch_image(
            "https://storage.googleapis.com/synthetic-demo/a.jpg", opener=opener
        )
        self.assertIsNone(data)
        self.assertEqual(error_code, "PHOTO_CONTENT_TYPE")
        self.assertEqual(status, 200)

    def test_streaming_over_20_mb_rejected_without_trusting_content_length(self):
        opener = FakeOpener(lambda request: BigResponse())
        data, error_code, status = _fetch_image(
            "https://storage.googleapis.com/synthetic-demo/big.jpg", opener=opener
        )
        self.assertIsNone(data)
        self.assertEqual(error_code, "PHOTO_TOO_LARGE")
        self.assertEqual(status, 200)

    def test_missing_content_type_rejected(self):
        class NoTypeResponse(FakeResponse):
            def __init__(self):
                super().__init__(b"data")
                self.headers = {}

        opener = FakeOpener(lambda request: NoTypeResponse())
        data, error_code, _status = _fetch_image(
            "https://storage.googleapis.com/synthetic-demo/a.jpg", opener=opener
        )
        self.assertIsNone(data)
        self.assertEqual(error_code, "PHOTO_CONTENT_TYPE")

    def test_default_opener_uses_proxy_and_blocks_automatic_redirects(self):
        transport = SimpleNamespace(proxy="http://127.0.0.1:7892")
        opener = _build_opener(transport)
        proxy_handlers = [
            handler
            for handler in opener.handlers
            if isinstance(handler, urllib.request.ProxyHandler)
        ]
        self.assertEqual(len(proxy_handlers), 1)
        self.assertEqual(
            proxy_handlers[0].proxies, {"https": "http://127.0.0.1:7892"}
        )
        redirect_handlers = [
            handler
            for handler in opener.handlers
            if isinstance(handler, urllib.request.HTTPRedirectHandler)
        ]
        self.assertEqual(len(redirect_handlers), 1)
        self.assertIsInstance(redirect_handlers[0], photos_mod._NoRedirect)

    def test_variant_independence_records_real_404_status(self):
        initial = _build_photo_url("ABCD1234", "variant-photo")
        opener = FakeOpener(
            lambda request: not_found(request.full_url)
            if "_t" in request.full_url
            else FakeResponse(b"original-bytes")
        )
        coverage, files, failures = collect_photos(
            UserPhotoTransport(),
            "ABCD1234",
            [{"assetId": "variant-photo", "imageType": 2}],
            id_token="runtime-id-token",
            include_photos=True,
            opener=opener,
        )
        self.assertEqual(coverage["downloaded"], 1)
        self.assertEqual(coverage["failed"], 1)
        self.assertEqual(coverage["status"], "partial")
        self.assertEqual(
            [(item["filename"], item["variant"], item["data"]) for item in files],
            [("variant-photo", "orig", b"original-bytes")],
        )
        self.assertEqual(len(failures), 1)
        failure = failures[0]
        self.assertEqual(failure["errorCode"], "PHOTO_FETCH_FAILED")
        self.assertEqual(failure["imageType"], "User")
        self.assertEqual(failure["variant"], "tmb")
        self.assertEqual(failure["httpStatus"], 404)
        self.assertIsInstance(failure["httpStatus"], int)
        serialized = json.dumps(failures)
        for forbidden in [
            "firebasestorage.googleapis.com",
            "runtime-id-token",
            "ABCD1234",
            "variant-photo",
        ]:
            self.assertNotIn(forbidden, serialized)


class CollectorPhotoTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.folder = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def run_collector(self, transport, opener, **kwargs):
        captured = {}
        real = photos_mod.collect_photos

        def wrapper(*args, **call_kwargs):
            captured["args"] = args
            captured["kwargs"] = call_kwargs
            call_kwargs = dict(call_kwargs)
            call_kwargs["opener"] = opener
            return real(*args, **call_kwargs)

        with mock.patch.object(photos_mod, "collect_photos", side_effect=wrapper):
            result = collect(
                transport,
                UID,
                PASSWORD,
                self.folder,
                include_image_links=kwargs.get("include_image_links", True),
                include_photos=kwargs.get("include_photos", True),
            )
        with zipfile.ZipFile(self.folder / result["filename"]) as archive:
            files = {name: archive.read(name) for name in archive.namelist()}
        return result, files, captured

    def test_collector_end_to_end_photos_manifest_and_zip(self):
        transport = UserPhotoTransport(
            photos=[
                {"assetId": "user-photo-1", "imageType": 2},
                {"assetId": "gen-photo-1", "imageType": 3},
                {"assetId": "asset-photo-1", "imageType": 1},
            ],
            image_urls={
                "gen-photo-1": {"origUrl": GEN_ORIG_URL, "tmbUrl": GEN_TMB_URL}
            },
        )
        opener = FakeOpener(lambda request: FakeResponse(b"photo-bytes"))
        result, files, captured = self.run_collector(transport, opener)

        self.assertEqual(captured["args"][0], transport)
        self.assertEqual(captured["args"][1], "ABCD1234")
        self.assertEqual(
            [photo["assetId"] for photo in captured["args"][2]],
            ["user-photo-1", "gen-photo-1", "asset-photo-1"],
        )
        self.assertEqual(captured["kwargs"]["id_token"], "synthetic-firebase-session")
        self.assertIsInstance(captured["kwargs"]["id_token"], str)
        self.assertIs(captured["kwargs"]["include_photos"], True)
        self.assertEqual(
            set(captured["kwargs"]["image_links_bundle"]["gen-photo-1"]),
            {"assetId", "origUrl", "tmbUrl"},
        )
        self.assertEqual(
            sorted(opener.urls),
            sorted(
                [
                    GEN_ORIG_URL,
                    GEN_TMB_URL,
                    "https://firebasestorage.googleapis.com/v0/b/udc-idolypride/o/"
                    "Photo%2FABCD1234%2Fuser-photo-1?alt=media",
                    "https://firebasestorage.googleapis.com/v0/b/udc-idolypride/o/"
                    "Photo%2FABCD1234%2Fuser-photo-1_t?alt=media",
                ]
            ),
        )
        self.assertEqual(
            sorted(
                auth
                for auth in opener.authorizations
                if auth is not None
            ),
            ["Firebase synthetic-firebase-session"] * 2,
        )

        for name in [
            "photos/user-photo-1.jpg",
            "photos/user-photo-1_t.jpg",
            "photos/gen-photo-1.jpg",
            "photos/gen-photo-1_t.jpg",
            "photo-manifest.json",
        ]:
            self.assertIn(name, files)
        self.assertNotIn("photos/asset-photo-1.jpg", files)

        manifest = json.loads(files["photo-manifest.json"])
        self.assertEqual(set(manifest), {"photos", "imagesDownloaded", "counts"})
        self.assertTrue(manifest["imagesDownloaded"])
        self.assertEqual(
            set(manifest["counts"]),
            {
                "userTotal",
                "generatedTotal",
                "assetSkipped",
                "downloaded",
                "failed",
                "unavailable",
                "bytes",
            },
        )
        self.assertEqual(
            manifest["counts"],
            {
                "userTotal": 1,
                "generatedTotal": 1,
                "assetSkipped": 1,
                "downloaded": 4,
                "failed": 0,
                "unavailable": 0,
                "bytes": 4 * len(b"photo-bytes"),
            },
        )
        self.assertEqual(len(manifest["photos"]), 4)
        by_name = {entry["filename"]: entry for entry in manifest["photos"]}
        self.assertEqual(
            set(by_name),
            {"user-photo-1", "user-photo-1_t", "gen-photo-1", "gen-photo-1_t"},
        )
        for name, entry in by_name.items():
            self.assertNotIn(".jpg", name)
            self.assertEqual(
                set(entry), {"filename", "bucket", "imageType", "variant", "bytes"}
            )
            self.assertEqual(entry["bucket"], "udc-idolypride")
            self.assertEqual(entry["bytes"], len(b"photo-bytes"))
        self.assertEqual(
            (by_name["user-photo-1"]["imageType"], by_name["user-photo-1"]["variant"]),
            ("User", "orig"),
        )
        self.assertEqual(
            (by_name["user-photo-1_t"]["imageType"], by_name["user-photo-1_t"]["variant"]),
            ("User", "tmb"),
        )
        self.assertEqual(
            (by_name["gen-photo-1"]["imageType"], by_name["gen-photo-1"]["variant"]),
            ("Generated", "orig"),
        )
        self.assertEqual(
            (by_name["gen-photo-1_t"]["imageType"], by_name["gen-photo-1_t"]["variant"]),
            ("Generated", "tmb"),
        )

        for name in files:
            if name.startswith("photos/") or name == "photo-manifest.json":
                body = files[name]
                self.assertNotIn(b"synthetic-firebase-session", body)
                self.assertNotIn(b"firebasestorage.googleapis.com", body)
                self.assertNotIn(b"storage.googleapis.com", body)
                self.assertNotIn(b"ABCD1234", body)
            self.assertNotIn(PASSWORD.encode(), files[name])
            self.assertNotIn(b"synthetic-firebase-session", files[name])
            self.assertNotIn(b"synthetic-game-session", files[name])

        coverage = result["coverage"]
        self.assertEqual(
            set(coverage["photos"]),
            {
                "requested",
                "userTotal",
                "generatedTotal",
                "assetSkipped",
                "downloaded",
                "failed",
                "unavailable",
                "bytes",
                "status",
                "imagesDownloaded",
            },
        )
        self.assertEqual(coverage["photos"]["downloaded"], 4)
        self.assertTrue(coverage["photos"]["imagesDownloaded"])
        self.assertTrue(coverage["photoOriginalsDownloaded"])
        self.assertEqual(coverage["supplementalFailures"], [])
        self.assertEqual(coverage["collectionState"], "finished")
        snapshot = json.loads(files["account.json"])
        self.assertTrue(snapshot["coverage"]["photoOriginalsDownloaded"])
        self.assertEqual(snapshot["coverage"]["photos"]["downloaded"], 4)

    def test_include_photos_false_skips_downloads_and_reports_not_requested(self):
        transport = UserPhotoTransport(
            photos=[{"assetId": "user-photo-1", "imageType": 2}]
        )
        opener = FakeOpener(lambda request: FakeResponse(b"never"))
        with mock.patch.object(photos_mod, "collect_photos") as patched:
            result = collect(
                transport, UID, PASSWORD, self.folder, include_photos=False
            )
            patched.assert_not_called()
        with zipfile.ZipFile(self.folder / result["filename"]) as archive:
            files = {name: archive.read(name) for name in archive.namelist()}
        self.assertEqual(opener.requests, [])
        self.assertNotIn("photo-manifest.json", files)
        self.assertFalse(any(name.startswith("photos/") for name in files))
        snapshot = json.loads(files["account.json"])
        self.assertEqual(snapshot["coverage"]["photos"], {"requested": False})
        self.assertFalse(snapshot["coverage"]["photoOriginalsDownloaded"])
        self.assertNotIn("/api.Photo/GetImageURL", transport.calls)

    def test_collector_clears_live_identity_when_collect_photos_raises(self):
        transport = UserPhotoTransport(
            photos=[{"assetId": "user-photo-1", "imageType": 2}],
            firebase_token="runtime-firebase-token",
        )

        def raising(*args, **kwargs):
            raise BridgeError("SYNTHETIC_PHOTO_FAILURE", "Synthetic photo failure")

        original = photos_mod.collect_photos
        photos_mod.collect_photos = raising
        try:
            result = collect(transport, UID, PASSWORD, self.folder, include_photos=True)
        finally:
            photos_mod.collect_photos = original
        gc.collect()
        self.assertEqual(len(transport.token_refs), 1)
        self.assertIsNone(transport.token_refs[0]())

        with zipfile.ZipFile(self.folder / result["filename"]) as archive:
            files = {name: archive.read(name) for name in archive.namelist()}
        self.assertIn("account.json", files)
        self.assertIn("raw/user.pb", files)
        snapshot = json.loads(files["account.json"])
        self.assertFalse(snapshot["coverage"]["photoOriginalsDownloaded"])
        self.assertEqual(snapshot["coverage"]["photos"]["status"], "failed")
        self.assertEqual(
            set(snapshot["coverage"]["photos"]),
            {
                "requested",
                "userTotal",
                "generatedTotal",
                "assetSkipped",
                "downloaded",
                "failed",
                "unavailable",
                "bytes",
                "status",
                "imagesDownloaded",
            },
        )
        self.assertIn(
            {"domain": "photos", "errorCode": "SYNTHETIC_PHOTO_FAILURE"},
            snapshot["coverage"]["supplementalFailures"],
        )
        self.assertEqual(
            snapshot["coverage"]["collectionState"], "finished_with_warnings"
        )
        for name, body in files.items():
            self.assertNotIn(b"runtime-firebase-token", body, name)
        self.assertEqual(list(self.folder.glob("*.partial")), [])
        self.assertTrue((self.folder / result["filename"]).is_file())

    def test_collector_keeps_primary_backup_on_photo_download_failure(self):
        transport = UserPhotoTransport(
            photos=[{"assetId": "user-photo-1", "imageType": 2}]
        )
        opener = FakeOpener(lambda request: not_found(request.full_url))
        result, files, _captured = self.run_collector(
            transport, opener, include_image_links=False
        )
        self.assertIn("account.json", files)
        self.assertIn("raw/user.pb", files)
        self.assertNotIn("photo-manifest.json", files)
        coverage = result["coverage"]
        self.assertEqual(coverage["photos"]["failed"], 2)
        self.assertEqual(coverage["photos"]["downloaded"], 0)
        self.assertEqual(coverage["photos"]["status"], "partial")
        self.assertFalse(coverage["photoOriginalsDownloaded"])
        self.assertEqual(len(coverage["supplementalFailures"]), 2)
        for failure in coverage["supplementalFailures"]:
            self.assertEqual(failure["domain"], "photos")
            self.assertEqual(failure["httpStatus"], 404)
            self.assertEqual(failure["errorCode"], "PHOTO_FETCH_FAILED")
        serialized = json.dumps(coverage["supplementalFailures"])
        self.assertNotIn("firebasestorage.googleapis.com", serialized)
        self.assertNotIn("synthetic-firebase-session", serialized)
        self.assertNotIn("ABCD1234", serialized)
        self.assertEqual(coverage["collectionState"], "finished_with_warnings")


if __name__ == "__main__":
    unittest.main()
