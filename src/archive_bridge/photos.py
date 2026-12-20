"""Photo collection from Firebase Storage for account archives."""

import json
import os
import re
import ssl
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from collections import Counter

from archive_bridge import errors, image_links

PHOTO_LIMIT = 20_000
MAX_BYTES = 20 * 1024 * 1024
MAX_REDIRECTS = 5
TIMEOUT = 30.0
BUCKET = "udc-idolypride"
STORAGE_BASE = "https://firebasestorage.googleapis.com/v0/b/"
IMAGE_TYPE_ASSET = 1
IMAGE_TYPE_USER = 2
IMAGE_TYPE_GENERATED = 3
IMAGE_TYPE_LABELS = {IMAGE_TYPE_ASSET: "Asset", IMAGE_TYPE_USER: "User", IMAGE_TYPE_GENERATED: "Generated"}
REDIRECT_CODES = (301, 302, 303, 307, 308)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Handler that prevents automatic redirects so we can validate each hop."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _validate_public_user_id(value):
    """Check publicUserId format: uppercase alphanumeric, exactly 8 chars."""
    if not isinstance(value, str) or not value:
        return False
    return bool(re.match(r"^[A-Z0-9]{8}$", value))


def _validate_asset_id(asset_id):
    """Check assetId format: URL-safe, len 1..251, not . or .."""
    if not isinstance(asset_id, str) or not asset_id:
        return False
    if asset_id in (".", ".."):
        return False
    if len(asset_id) > 251:
        return False
    return bool(re.match(r"^[A-Za-z0-9\-_.~]+$", asset_id))


def _build_photo_url(public_user_id, asset_id, thumbnail=False):
    """Build Firebase Storage URL for a photo."""
    suffix = "_t" if thumbnail else ""
    object_path = f"Photo/{public_user_id}/{asset_id}{suffix}"
    encoded_path = urllib.parse.quote(object_path, safe="")
    return f"{STORAGE_BASE}{BUCKET}/o/{encoded_path}?alt=media"


def _validate_image_url(url):
    """image_links.validate_url returns the URL string or raises BridgeError."""
    try:
        return image_links.validate_url(url)
    except errors.BridgeError:
        return None


def _request_headers(headers):
    """Copy request headers as a plain dict (capitally keyed names)."""
    items = getattr(headers, "items", None)
    if items:
        return {key: value for key, value in items()}
    return dict(headers or {})


def _origin(url):
    """Comparable origin tuple: scheme, hostname, port (default 443)."""
    parsed = urllib.parse.urlparse(url)
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    return (parsed.scheme, (parsed.hostname or "").lower(), port)


def _open_request(opener, request):
    """opener.open; a _NoRedirect 3xx surfaces as HTTPError."""
    try:
        return opener.open(request, timeout=TIMEOUT), None
    except urllib.error.HTTPError as err:
        return None, err
    except urllib.error.URLError as err:
        return None, BridgeError("PHOTO_FETCH_FAILED", f"URL error: {err.reason}")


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
        if transport and getattr(transport, "proxy", None):
            proxy_handler = urllib.request.ProxyHandler({"https": transport.proxy})
        else:
            proxy_handler = urllib.request.ProxyHandler({})
        ssl_context = ssl.create_default_context()
        if os.environ.get("SSL_CERT_FILE"):
            import certifi
            ssl_context = ssl.create_default_context(cafile=certifi.where())
        https_handler = urllib.request.HTTPSHandler(context=ssl_context)
        redirect_handler = _NoRedirect()
        opener = urllib.request.build_opener(proxy_handler, https_handler, redirect_handler)

    for _hop in range(MAX_REDIRECTS + 1):
        request = urllib.request.Request(current_url, headers=_request_headers(headers))
        response, err = _open_request(opener, request)

        if err is not None:
            if err.code in REDIRECT_CODES:
                location = (err.headers.get("Location") or "").strip()
                if not location:
                    return None, "PHOTO_REDIRECT_INVALID", err.code
                new_url = urllib.parse.urljoin(current_url, location)
                if not _validate_image_url(new_url):
                    return None, "PHOTO_URL_INVALID", err.code
                if _origin(new_url) != _origin(current_url):
                    headers.pop("Authorization", None)
                current_url = new_url
                continue
            return None, "PHOTO_FETCH_FAILED", err.code

        with response:
            content_type = (response.headers.get("Content-Type") or "").lower().strip()
            if not content_type.startswith("image/"):
                return None, "PHOTO_CONTENT_TYPE", response.status
            data = response.read(MAX_BYTES + 1)
            if len(data) > MAX_BYTES:
                return None, "PHOTO_TOO_LARGE", response.status
        return data, None, None

    return None, "PHOTO_TOO_MANY_REDIRECTS", None


def collect_photos(
    transport,
    public_user_id,
    id_token="",
    include_photos=False,
    opener=None,
    image_links_bundle=None,
):
    """Collect photos for an account and optionally download images."""
    if not include_photos:
        return {"requested": False}, [], []

    if not _validate_public_user_id(public_user_id):
        raise errors.BridgeError("INVALID_PUBLIC_USER_ID", f"Invalid publicUserId: {public_user_id!r}")

    photos_response, _meta = transport.rpc(
        "/api.PublicUser/GetPhotoByPublicUserId",
        {"publicUserId": public_user_id},
    )

    all_photos = photos_response.get("photos") or []

    if len(all_photos) > PHOTO_LIMIT:
        all_photos = all_photos[:PHOTO_LIMIT]

    seen_ids = set()
    deduped_photos = []
    for photo in all_photos:
        asset_id = photo.get("assetId")
        if isinstance(asset_id, str) and asset_id not in seen_ids:
            seen_ids.add(asset_id)
            deduped_photos.append(photo)

    counts = Counter()
    downloaded_files = []
    failures = []

    for photo in deduped_photos:
        asset_id = photo.get("assetId")
        image_type = photo.get("imageType")

        if not _validate_asset_id(asset_id):
            counts["assetSkipped"] += 1
            continue

        if image_type == IMAGE_TYPE_ASSET:
            counts["assetSkipped"] += 1
            continue

        if image_type == IMAGE_TYPE_USER:
            counts["userTotal"] += 1
            for variant, suffix in [("orig", ""), ("tmb", "_t")]:
                url = _build_photo_url(public_user_id, asset_id, thumbnail=(variant == "tmb"))
                data, error_code, http_status = _fetch_image(url, id_token, opener, transport)

                if error_code:
                    counts["failed"] += 1
                    failures.append({
                        "domain": "photos",
                        "errorCode": error_code,
                        "imageType": "User",
                        "variant": variant,
                        "httpStatus": http_status,
                    })
                    continue

                filename = f"{asset_id}{suffix}.jpg"
                downloaded_files.append({
                    "filename": filename,
                    "zip_path": f"photos/{filename}",
                    "data": data,
                    "image_type": "User",
                    "variant": variant,
                    "size": len(data),
                })
                counts["downloaded"] += 1
                counts["bytes"] += len(data)

        elif image_type == IMAGE_TYPE_GENERATED:
            counts["generatedTotal"] += 1
            gen_info = (image_links_bundle or {}).get(asset_id) or {}
            orig_url = gen_info.get("origUrl")
            tmb_url = gen_info.get("tmbUrl")

            if not orig_url and not tmb_url:
                counts["unavailable"] += 1
                continue

            for variant, url in [("orig", orig_url), ("tmb", tmb_url)]:
                if not url:
                    continue

                if not _validate_image_url(url):
                    counts["failed"] += 1
                    failures.append({
                        "domain": "photos",
                        "errorCode": "PHOTO_URL_INVALID",
                        "imageType": "Generated",
                        "variant": variant,
                    })
                    continue

                data, error_code, http_status = _fetch_image(url, "", opener, transport)

                if error_code:
                    counts["failed"] += 1
                    failures.append({
                        "domain": "photos",
                        "errorCode": error_code,
                        "imageType": "Generated",
                        "variant": variant,
                        "httpStatus": http_status,
                    })
                    continue

                suffix = "_t" if variant == "tmb" else ""
                filename = f"{asset_id}{suffix}.jpg"
                downloaded_files.append({
                    "filename": filename,
                    "zip_path": f"photos/{filename}",
                    "data": data,
                    "image_type": "Generated",
                    "variant": variant,
                    "size": len(data),
                })
                counts["downloaded"] += 1
                counts["bytes"] += len(data)

        else:
            counts["assetSkipped"] += 1

    status = "complete" if counts["failed"] == 0 else "partial"
    if counts["downloaded"] == 0 and counts["failed"] == 0:
        status = "empty"

    coverage = {
        "requested": True,
        "userTotal": counts["userTotal"],
        "generatedTotal": counts["generatedTotal"],
        "assetSkipped": counts["assetSkipped"],
        "downloaded": counts["downloaded"],
        "failed": counts["failed"],
        "unavailable": counts["unavailable"],
        "bytes": counts["bytes"],
        "status": status,
        "imagesDownloaded": counts["downloaded"] > 0,
    }

    return coverage, downloaded_files, failures


def write_photo_manifest(output_dir, downloaded_files, coverage):
    """Write photo-manifest.json to the output directory."""
    manifest_path = os.path.join(output_dir, "extra", "photo-manifest.json")
    os.makedirs(os.path.dirname(manifest_path), exist_ok=True)

    photos_list = []
    for item in downloaded_files:
        photos_list.append({
            "filename": item["filename"],
            "bucket": BUCKET,
            "imageType": item["image_type"],
            "variant": item["variant"],
            "bytes": item["size"],
        })

    manifest = {
        "photos": photos_list,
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

    with open(manifest_path, "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2, ensure_ascii=False)

    return manifest_path


def add_photos_to_zip(zip_path, downloaded_files):
    """Add photo files to an existing ZIP archive."""
    if not downloaded_files:
        return

    with zipfile.ZipFile(zip_path, "a", zipfile.ZIP_DEFLATED) as zf:
        for item in downloaded_files:
            zf.writestr(item["zip_path"], item["data"])