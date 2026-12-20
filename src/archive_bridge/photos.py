"""Photo collection from Firebase Storage for account archives."""

import io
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
TIMEOUT = 30.0
BUCKET = "udc-idolypride"
STORAGE_BASE = "https://firebasestorage.googleapis.com/v0/b/"
IMAGE_TYPE_ASSET = 1
IMAGE_TYPE_USER = 2
IMAGE_TYPE_GENERATED = 3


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


def _fetch_image(url, id_token="", opener=None, transport=None):
    """Download an image with HTTPS-only, redirect host validation, and Content-Type check."""
    headers = {}
    if id_token:
        headers["Authorization"] = f"Firebase {id_token}"

    if opener is None:
        if transport and hasattr(transport, "proxy") and transport.proxy:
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

    request = urllib.request.Request(url, headers=headers)
    current_url = url

    for attempt in range(10):
        try:
            with opener.open(request, timeout=TIMEOUT) as response:
                status = response.status
                if status in (301, 302, 303, 307, 308):
                    location = response.headers.get("Location")
                    if not location:
                        return None, f"HTTP {status}: missing Location header"

                    new_url = urllib.parse.urljoin(current_url, location)
                    parsed = urllib.parse.urlparse(new_url)

                    if parsed.scheme != "https":
                        return None, f"Redirect to non-HTTPS: {parsed.scheme}"

                    validation = image_links.validate_url(new_url)
                    if not validation.get("ok"):
                        return None, f"Redirect host not allowed: {parsed.hostname}"

                    if "Authorization" in request.headers:
                        request = urllib.request.Request(new_url)
                    else:
                        request = urllib.request.Request(new_url, headers=request.headers)
                    current_url = new_url
                    continue

                if status != 200:
                    return None, f"HTTP {status}"

                content_type = response.headers.get("Content-Type", "")
                if not content_type.startswith("image/"):
                    return None, f"Non-image Content-Type: {content_type}"

                data = response.read(MAX_BYTES + 1)
                if len(data) > MAX_BYTES:
                    return None, "Response exceeds 20MB limit"

                return data, None

        except urllib.error.HTTPError as e:
            return None, f"HTTP error {e.code}"
        except urllib.error.URLError as e:
            return None, f"URL error: {e.reason}"
        except Exception as e:
            return None, f"Download error: {type(e).__name__}"

    return None, "Too many redirects"


def collect_photos(
    transport,
    public_user_id,
    output_dir,
    user_public,
    id_token="",
    include_photos=False,
    opener=None,
    image_links_bundle=None,
):
    """Collect photos for an account and optionally download images."""
    if not include_photos:
        return {"requested": False}, [], []

    if not _validate_public_user_id(public_user_id):
        raise errors.ValidationError(f"Invalid publicUserId: {public_user_id}")

    photos_response, _meta = transport.call(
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
                url = _build_photo_url(public_user_id, asset_id, thumbnail=(suffix == "_t"))
                data, error = _fetch_image(url, id_token, opener, transport)

                if error:
                    counts["failed"] += 1
                    failures.append({
                        "domain": "photos",
                        "errorCode": "FETCH_FAILED",
                        "imageType": "User",
                        "variant": variant,
                        "httpStatus": error if error.isdigit() else None,
                    })
                    continue

                filename = f"{asset_id}{suffix}.jpg"
                zip_path = f"photos/{filename}"
                downloaded_files.append({"filename": filename, "zip_path": zip_path, "data": data})
                counts["downloaded"] += 1
                counts["bytes"] += len(data)

        elif image_type == IMAGE_TYPE_GENERATED:
            counts["generatedTotal"] += 1
            gen_info = image_links_bundle.get(asset_id, {})
            orig_url = gen_info.get("origUrl")
            tmb_url = gen_info.get("tmbUrl")

            if not orig_url and not tmb_url:
                counts["unavailable"] += 1
                continue

            for variant, url in [("orig", orig_url), ("tmb", tmb_url)]:
                if not url:
                    continue

                validation = image_links.validate_url(url)
                if not validation.get("ok"):
                    counts["failed"] += 1
                    failures.append({
                        "domain": "photos",
                        "errorCode": "INVALID_URL",
                        "imageType": "Generated",
                        "variant": variant,
                    })
                    continue

                data, error = _fetch_image(url, "", opener, transport)

                if error:
                    counts["failed"] += 1
                    failures.append({
                        "domain": "photos",
                        "errorCode": "FETCH_FAILED",
                        "imageType": "Generated",
                        "variant": variant,
                        "httpStatus": error if error.isdigit() else None,
                    })
                    continue

                suffix = "_t" if variant == "tmb" else ""
                filename = f"{asset_id}{suffix}.jpg"
                zip_path = f"photos/{filename}"
                downloaded_files.append({"filename": filename, "zip_path": zip_path, "data": data})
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
        asset_id = item["filename"].replace("_t.jpg", "").replace(".jpg", "")
        variant = "tmb" if "_t.jpg" in item["filename"] else "orig"
        image_type = "Generated" if asset_id.startswith("gen-") else "User"

        photos_list.append({
            "filename": item["filename"].replace(".jpg", ""),
            "bucket": BUCKET,
            "imageType": image_type,
            "variant": variant,
            "bytes": len(item["data"]),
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
