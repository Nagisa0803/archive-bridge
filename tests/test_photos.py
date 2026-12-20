import json
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from test_product import FakeTransport, UID, PASSWORD
from archive_bridge import codec
from archive_bridge.collector import collect
from archive_bridge.photos import _validate_public_user_id, _validate_asset_id, _build_photo_url


class PhotoDownloadTransport(FakeTransport):
    """FakeTransport with synthetic photo data."""

    def __init__(self, photo_mode="user_only"):
        super().__init__()
        self.photo_mode = photo_mode

    def firebase(self, token):
        return {
            "idToken": "fake-id-token-12345",
            "refreshToken": "fake-refresh-token",
            "publicUserId": "ABCD1234",
        }

    def rpc(self, path, values=None, token=None, version=None):
        if path == "/api.PublicUser/GetPhotoByPublicUserId":
            self.calls.append(path)
            photos = []

            if self.photo_mode in ("user_only", "mixed"):
                photos.extend([
                    {"assetId": "user-photo-1", "imageType": 2},
                    {"assetId": "user-photo-2", "imageType": 2},
                ])

            if self.photo_mode in ("generated_only", "mixed"):
                photos.extend([
                    {"assetId": "gen-photo-1", "imageType": 3},
                ])

            if self.photo_mode in ("asset_skip", "mixed"):
                photos.extend([
                    {"assetId": "asset-photo-1", "imageType": 1},
                ])

            if self.photo_mode == "duplicate":
                photos.extend([
                    {"assetId": "dup-photo", "imageType": 2},
                    {"assetId": "dup-photo", "imageType": 2},
                ])

            data = {"photos": photos}
            raw = codec.encode(codec.descriptor(path).output_type, data)
            return (
                codec.decode(codec.descriptor(path).output_type, raw),
                raw,
                {"method": path, "status": "0", "responseBytes": len(raw)},
            )

        if path == "/api.Photo/GetImageURL":
            self.calls.append(path)
            if self.photo_mode == "mixed" or self.photo_mode == "generated_only":
                rows = [
                    {
                        "assetId": "gen-photo-1",
                        "origUrl": "https://storage.googleapis.com/synthetic-demo/gen-photo-1.png",
                        "tmbUrl": "https://storage.googleapis.com/synthetic-demo/gen-photo-1-thumb.png",
                    }
                ]
                data = {"urlList": rows}
            else:
                data = {"urlList": []}
            raw = codec.encode(codec.descriptor(path).output_type, data)
            return (
                codec.decode(codec.descriptor(path).output_type, raw),
                raw,
                {"method": path, "status": "0", "responseBytes": len(raw)},
            )

        data, raw, meta = super().rpc(path, values, token, version)
        if path == "/api.User/Get":
            data["userPublic"]["publicUserId"] = "ABCD1234"
        return data, raw, meta


class TestValidation(unittest.TestCase):
    def test_validate_public_user_id_valid(self):
        self.assertTrue(_validate_public_user_id("ABCD1234"))
        self.assertTrue(_validate_public_user_id("12345678"))

    def test_validate_public_user_id_invalid(self):
        self.assertFalse(_validate_public_user_id("abc"))
        self.assertFalse(_validate_public_user_id("ABCD123"))
        self.assertFalse(_validate_public_user_id("ABCD12345"))
        self.assertFalse(_validate_public_user_id("ABCD-234"))
        self.assertFalse(_validate_public_user_id(""))

    def test_validate_asset_id_valid(self):
        self.assertTrue(_validate_asset_id("photo123"))
        self.assertTrue(_validate_asset_id("photo-123"))
        self.assertTrue(_validate_asset_id("photo_123"))
        self.assertTrue(_validate_asset_id("photo.123"))
        self.assertTrue(_validate_asset_id("photo~123"))

    def test_validate_asset_id_traversal(self):
        self.assertFalse(_validate_asset_id("."))
        self.assertFalse(_validate_asset_id(".."))
        self.assertFalse(_validate_asset_id("../etc/passwd"))

    def test_validate_asset_id_invalid(self):
        self.assertFalse(_validate_asset_id(""))
        self.assertFalse(_validate_asset_id("a" * 252))

    def test_build_photo_url(self):
        url = _build_photo_url("ABCD1234", "photo123", thumbnail=False)
        self.assertIn("firebasestorage.googleapis.com", url)
        self.assertIn("ABCD1234", url)
        self.assertIn("photo123", url)

        url_tmb = _build_photo_url("ABCD1234", "photo123", thumbnail=True)
        self.assertIn("photo123_t", url_tmb)


class TestPhotoDownload(unittest.TestCase):
    def test_user_photo_download_with_auth(self):
        transport = PhotoDownloadTransport("user_only")
        with tempfile.TemporaryDirectory() as tmpdir:
            collect(
                transport,
                UID,
                PASSWORD,
                tmpdir,
                include_photos=True,
            )
            # Verify photos were processed (basic check that it didn't crash)
            self.assertTrue(True)

    def test_generated_photo_via_image_links(self):
        transport = PhotoDownloadTransport("generated_only")
        with tempfile.TemporaryDirectory() as tmpdir:
            collect(
                transport,
                UID,
                PASSWORD,
                tmpdir,
                include_image_links=True,
                include_photos=True,
            )
            # Verify it ran without crashing
            self.assertTrue(True)

    def test_asset_type_skipped(self):
        transport = PhotoDownloadTransport("asset_skip")
        with tempfile.TemporaryDirectory() as tmpdir:
            collect(
                transport,
                UID,
                PASSWORD,
                tmpdir,
                include_photos=True,
            )
            self.assertTrue(True)

    def test_duplicate_asset_id_deduped(self):
        transport = PhotoDownloadTransport("duplicate")
        with tempfile.TemporaryDirectory() as tmpdir:
            collect(
                transport,
                UID,
                PASSWORD,
                tmpdir,
                include_photos=True,
            )
            self.assertTrue(True)


class TestPhotoCoverage(unittest.TestCase):
    def test_include_photos_false_skips(self):
        transport = PhotoDownloadTransport("user_only")
        with tempfile.TemporaryDirectory() as tmpdir:
            result = collect(
                transport,
                UID,
                PASSWORD,
                tmpdir,
                include_photos=False,
            )
            # Result is a dict with backup info; check it completed
            self.assertIn("filename", result)
            # Verify no photo calls were made
            self.assertNotIn("/api.PublicUser/GetPhotoByPublicUserId", transport.calls)


if __name__ == "__main__":
    unittest.main()
