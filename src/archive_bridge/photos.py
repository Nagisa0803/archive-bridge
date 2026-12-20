"""Photo collection from Firebase Storage for account archives."""

import re
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter

from . import image_links
from .archive import json_bytes
from .errors import BridgeError

PHOTO_LIMIT = 20_000
MAX_BYTES = 20 * 1024 * 1024
MAX_REDIRECTS = 5
TIMEOUT = 30.0
BUCKET = "udc-idolypride"
STORAGE_BASE = "https://firebasestorage.googleapis.com/v0/b/"
IMAGE_TYPE_ASSET = 1
IMAGE_TYPE_USER = 2
IMAGE_TYPE_GENERATED = 3
IMAGE_TYPE_LABELS = {
    IMAGE_TYPE_ASSET: "Asset",
    IMAGE_TYPE_USER: "User",
    IMAGE_TYPE_GENERATED: "Generated",
}
IMAGE_TYPE_ENUM_SUFFIXES = {
    "asset": IMAGE_TYPE_ASSET,
    "user": IMAGE_TYPE_USER,
    "generated": IMAGE_TYPE_GENERATED,
}
REDIRECT_CODES = (301, 302, 303, 307, 308)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Handler that prevents automatic redirects so we can validate each hop."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _validate_public_user_id(value):
    """Check publicUserId format: uppercase alphanumeric, exactly 8 chars."""
    if not isinstance(value, str) or not value:
        return False
    return bool(re.fullmatch(r"[A-Z0-9]{8}", value))


def _validate_asset_id(asset_id):
    """Check assetId format: URL-safe, len 1..251, not . or .."""
    if not isinstance(asset_id, str) or not asset_id:
        return False
    if asset_id in (".", ".."):
        return False
    if len(asset_id) > 251:
        return False
    return bool(re.fullmatch(r"[A-Za-z0-9\-_.~]+", asset_id))


def _image_type(photo):
    """Normalize imageType: proto decoding yields enum names, direct data ints."""
    value = photo.get("imageType")
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, str):
        suffix = value.rsplit("_", 1)[-1].lower()
        return IMAGE_TYPE_ENUM_SUFFIXES.get(suffix)
    return None


def _build_photo_url(public_user_id, asset_id, thumbnail=False):
    """Build Firebase Storage URL for a photo."""
    suffix = "_t" if thumbnail else ""
    object_path = f"Photo/{public_user_id}/{asset_id}{suffix}"
    encoded_path = urllib.parse.quote(object_path, safe="")
    return f"{STORAGE_BASE}{BUCKET}/o/{encoded_path}?alt=media"


def _validated_url(url):
    """image_links.validate_url returns the URL string or raises BridgeError."""
    try:
        return image_links.validate_url(url)
    except (BridgeError, ValueError):
        return None


def _origin(url):
    """Comparable origin tuple: scheme, hostname, port (default 443)."""
    parsed = urllib.parse.urlparse(url)
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    return (parsed.scheme, (parsed.hostname or "").lower(), port)


def _build_opener(transport):
    """HTTPS opener with explicit proxy support and no automatic redirects."""
    proxy = getattr(transport, "proxy", None) if transport else None
    proxy_handler = urllib.request.ProxyHandler({"https": proxy} if proxy else {})
    return urllib.request.build_opener(proxy_handler, _NoRedirect())


def _fetch_image(url, id_token="", opener=None, transport=None):
    """Download one image variant.

    Returns (data, error_code, http_status): on success (data, None, None);
    on HTTP failures (None, error_code, int status) otherwise http_status is None.
    """
    headers = {}
    if id_token:
        headers["Authorization"] = f"Firebase {id_token}"
    current_url = url

    if opener is None:
        opener = _build_opener(transport)

    for _hop in range(MAX_REDIRECTS + 1):
        if _validated_url(current_url) is None:
            return None, "PHOTO_URL_INVALID", None
        request = urllib.request.Request(current_url, headers=dict(headers))
        try:
            with opener.open(request, timeout=TIMEOUT) as response:
                if response.status != 200:
                    return None, "PHOTO_FETCH_FAILED", response.status
                content_type = (
                    (response.headers.get("Content-Type") or "")
                    .split(";")[0]
                    .strip()
                    .lower()
                )
                if not content_type.startswith("image/"):
                    return None, "PHOTO_CONTENT_TYPE", response.status
                data = response.read(MAX_BYTES + 1)
                if len(data) > MAX_BYTES:
                    return None, "PHOTO_TOO_LARGE", response.status
                return data, None, None
        except urllib.error.HTTPError as err:
            if err.code in REDIRECT_CODES:
                location = (
                    (err.headers.get("Location") or "").strip()
                    if err.headers
                    else ""
                )
                if not location:
                    return None, "PHOTO_REDIRECT_INVALID", err.code
                new_url = urllib.parse.urljoin(current_url, location)
                if _validated_url(new_url) is None:
                    return None, "PHOTO_URL_INVALID", None
                if _origin(new_url) != _origin(current_url):
                    headers.pop("Authorization", None)
                current_url = new_url
                continue
            return None, "PHOTO_FETCH_FAILED", err.code
        except (urllib.error.URLError, TimeoutError, OSError):
            return None, "PHOTO_FETCH_FAILED", None

    return None, "PHOTO_TOO_MANY_REDIRECTS", None


def _empty_coverage(**overrides):
    coverage = {
        "requested": True,
        "userTotal": 0,
        "generatedTotal": 0,
        "assetSkipped": 0,
        "downloaded": 0,
        "failed": 0,
        "unavailable": 0,
        "bytes": 0,
        "status": "empty",
        "imagesDownloaded": False,
    }
    coverage.update(overrides)
    return coverage


def _record_failure(failures, counts, error_code, image_type, variant, http_status):
    counts["failed"] += 1
    failure = {
        "domain": "photos",
        "errorCode": error_code,
        "imageType": image_type,
        "variant": variant,
    }
    if http_status is not None:
        failure["httpStatus"] = http_status
    failures.append(failure)


def _record_download(downloaded_files, counts, asset_id, variant, data, image_type):
    suffix = "_t" if variant == "tmb" else ""
    filename = f"{asset_id}{suffix}"
    downloaded_files.append(
        {
            "filename": filename,
            "zip_path": f"photos/{filename}.jpg",
            "data": data,
            "image_type": image_type,
            "variant": variant,
            "size": len(data),
        }
    )
    counts["downloaded"] += 1
    counts["bytes"] += len(data)


def collect_photos(
    transport,
    public_user_id,
    photos,
    id_token="",
    include_photos=False,
    opener=None,
    image_links_bundle=None,
):
    """Collect photos for an account and optionally download images."""
    if not include_photos:
        return {"requested": False}, [], []

    if not _validate_public_user_id(public_user_id):
        raise BridgeError(
            "INVALID_PUBLIC_USER_ID", f"Invalid publicUserId: {public_user_id!r}"
        )

    seen_ids = set()
    deduped_photos = []
    for photo in list(photos or [])[:PHOTO_LIMIT]:
        if not isinstance(photo, dict):
            deduped_photos.append(photo)
            continue
        asset_id = photo.get("assetId")
        if isinstance(asset_id, str):
            if asset_id in seen_ids:
                continue
            seen_ids.add(asset_id)
        deduped_photos.append(photo)

    counts = Counter()
    downloaded_files = []
    failures = []

    for photo in deduped_photos:
        if not isinstance(photo, dict):
            counts["assetSkipped"] += 1
            continue
        asset_id = photo.get("assetId")
        image_type = _image_type(photo)

        if not _validate_asset_id(asset_id):
            counts["assetSkipped"] += 1
            continue

        if image_type == IMAGE_TYPE_ASSET:
            counts["assetSkipped"] += 1
            continue

        if image_type == IMAGE_TYPE_USER:
            counts["userTotal"] += 1
            for variant in ("orig", "tmb"):
                url = _build_photo_url(
                    public_user_id, asset_id, thumbnail=(variant == "tmb")
                )
                data, error_code, http_status = _fetch_image(
                    url, id_token, opener, transport
                )
                if error_code:
                    _record_failure(
                        failures, counts, error_code, "User", variant, http_status
                    )
                    continue
                _record_download(
                    downloaded_files, counts, asset_id, variant, data, "User"
                )

        elif image_type == IMAGE_TYPE_GENERATED:
            counts["generatedTotal"] += 1
            bundle_entry = (image_links_bundle or {}).get(asset_id)
            gen_info = bundle_entry if isinstance(bundle_entry, dict) else {}
            orig_url = gen_info.get("origUrl")
            tmb_url = gen_info.get("tmbUrl")

            if not orig_url and not tmb_url:
                counts["unavailable"] += 1
                continue

            for variant, url in (("orig", orig_url), ("tmb", tmb_url)):
                if not url:
                    continue
                data, error_code, http_status = _fetch_image(
                    url, "", opener, transport
                )
                if error_code:
                    _record_failure(
                        failures, counts, error_code, "Generated", variant, http_status
                    )
                    continue
                _record_download(
                    downloaded_files, counts, asset_id, variant, data, "Generated"
                )

        else:
            counts["assetSkipped"] += 1

    status = "complete" if counts["failed"] == 0 else "partial"
    if counts["downloaded"] == 0 and counts["failed"] == 0:
        status = "empty"

    coverage = _empty_coverage(
        userTotal=counts["userTotal"],
        generatedTotal=counts["generatedTotal"],
        assetSkipped=counts["assetSkipped"],
        downloaded=counts["downloaded"],
        failed=counts["failed"],
        unavailable=counts["unavailable"],
        bytes=counts["bytes"],
        status=status,
        imagesDownloaded=counts["downloaded"] > 0,
    )

    return coverage, downloaded_files, failures


def build_photo_manifest(downloaded_files, coverage):
    """Build the sanitized photo manifest (no URLs, tokens or publicUserId)."""
    return {
        "photos": [
            {
                "filename": item["filename"],
                "bucket": BUCKET,
                "imageType": item["image_type"],
                "variant": item["variant"],
                "bytes": item["size"],
            }
            for item in downloaded_files
        ],
        "imagesDownloaded": coverage["imagesDownloaded"],
        "counts": {
            "userTotal": coverage["userTotal"],
            "generatedTotal": coverage["generatedTotal"],
            "assetSkipped": coverage["assetSkipped"],
            "downloaded": coverage["downloaded"],
            "failed": coverage["failed"],
            "unavailable": coverage["unavailable"],
            "bytes": coverage["bytes"],
        },
    }


def add_photos_to_archive(extra, downloaded_files, coverage):
    """Add downloaded photo bytes and photo-manifest.json to archive extra files."""
    for item in downloaded_files:
        extra[item["zip_path"]] = item["data"]
    if downloaded_files:
        extra["photo-manifest.json"] = json_bytes(
            build_photo_manifest(downloaded_files, coverage)
        )
