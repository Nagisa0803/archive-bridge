"""One explicit transfer and bounded necessary reads. No discovery or gameplay calls."""

import re
from .archive import write_archive, json_bytes, fingerprint
from .errors import BridgeError


def collect(
    transport,
    uid,
    password,
    output,
    progress=lambda **kw: None,
    *,
    include_image_links=False,
    include_photos=False,
):
    uid = uid.strip()
    if not re.fullmatch(r"[A-Za-z0-9]{4,64}", uid) or not re.fullmatch(
        r"[A-Za-z0-9]{8,16}", password
    ):
        raise BridgeError(
            "INVALID_CREDENTIALS",
            "Use the game transfer ID and its 8–16 letter/digit password.",
        )
    progress(stage="version", percent=3)
    version_info = transport.prepare_version()
    progress(stage="version", percent=5, versionInfo=version_info)
    calls = []

    def rpc(path, values=None, token=None, version=None):
        response, raw, meta = transport.rpc(path, values, token, version)
        calls.append(meta)
        return response, raw

    progress(stage="verify", percent=10)
    result, _ = rpc(
        "/api.Migration/MigratePassword", {"userId": uid, "password": password}
    )
    password = None
    if not result.get("onetimeToken") or str(result.get("linkedUserId", "")) != uid:
        raise BridgeError(
            "TRANSFER_REJECTED",
            "No usable one-time token or matching target was returned. Transfer was not executed.",
        )
    progress(stage="transfer", percent=20)
    execute, _ = rpc("/api.Migration/Execute", {"onetimeToken": result["onetimeToken"]})
    result.clear()
    if not execute.get("token"):
        raise BridgeError(
            "TRANSFER_REJECTED",
            "Official transfer did not return an authentication token.",
        )
    identity = transport.firebase(execute["token"])
    execute.clear()
    token = None
    try:
        progress(stage="login", percent=30)
        login, _ = rpc("/api.Auth/Login", {"firebaseIDToken": identity})
        public = login.get("userPublic", {})
        if uid not in {
            str(public.get("serverUserId", "")),
            str(public.get("publicUserId", "")),
        }:
            raise BridgeError(
                "IDENTITY_MISMATCH",
                "Authenticated account differs from the requested transfer ID. Account data was not read.",
            )
        token = login.get("gameAuthToken")
        if not token:
            raise BridgeError(
                "AUTH_FAILED", "The login response has no game session token."
            )
        expected = fingerprint({"userPublic": public})
        login.clear()
        progress(stage="master", percent=40)
        master, master_raw = rpc("/api.Master/Get", token=token)
        version = master.get("masterTag", {}).get("version")
        if not version:
            raise BridgeError(
                "PROTOCOL_CHANGED", "Master data has no version. Account reading stopped."
            )
        progress(stage="account", percent=55)
        user, raw = rpc("/api.User/Get", token=token, version=version)
        if fingerprint(user) != expected:
            raise BridgeError(
                "IDENTITY_MISMATCH",
                "Returned account does not match the authenticated account.",
            )
        coverage = {
            "collectionState": "collecting_supplemental",
            "clientVersionInfo": version_info,
            "userGet": "complete_response_preserved",
            "allAccountDomainsComplete": False,
            "photoOriginalsDownloaded": False,
            "completeMessageHistory": False,
            "standaloneDomainsPending": True,
            "note": "Full User/Get and original protobuf preserved. Independent history, photo media, and global completeness remain unproven.",
        }
        progress(stage="save", percent=70)
        base = write_archive(output, user, raw, master, master_raw, calls, dict(coverage))
        progress(stage="supplemental", percent=80, backup=base)
        extra = {}
        supplemental = []
        failures = []
        try:
            response, body = rpc("/api.Migration/List", token=token, version=version)
            extra["raw/rpc/migration_list.pb"] = body
            extra["raw/rpc/migration_list.json"] = json_bytes(response)
            supplemental.append(
                {
                    "method": "/api.Migration/List",
                    "record": "migration_list",
                    "response": response,
                    "protobufFile": "raw/rpc/migration_list.pb",
                }
            )
        except Exception as e:
            failures.append(
                {
                    "domain": "migration-list",
                    "errorCode": e.code if isinstance(e, BridgeError) else "READ_FAILED",
                }
            )
        image_links = None
        if include_image_links:
            from .image_links import collect_image_links

            image_links, coverage["imageLinks"] = collect_image_links(
                user, rpc, token, version, extra, failures, transport.check, progress
            )
        else:
            coverage["imageLinks"] = {"requested": False}

        if include_photos:
            from .photos import (
                collect_photos,
                add_photos_to_archive,
            )

            public_user_id = user.get("userPublic", {}).get(
                "publicUserId"
            ) or public.get("publicUserId", "")
            image_links_bundle = None
            if image_links and "photoLinks" in image_links:
                image_links_bundle = image_links["photoLinks"]

            try:
                progress(stage="photos", percent=85)
                photo_coverage, downloaded_files, photo_failures = collect_photos(
                    transport,
                    public_user_id,
                    user.get("photos") or [],
                    id_token=identity,
                    include_photos=True,
                    image_links_bundle=image_links_bundle,
                )
                coverage["photos"] = photo_coverage
                coverage["photoOriginalsDownloaded"] = any(
                    item["variant"] == "orig" for item in downloaded_files
                )

                if photo_failures:
                    failures.extend(photo_failures)

                if downloaded_files:
                    add_photos_to_archive(extra, downloaded_files, photo_coverage)
            except Exception as e:
                failures.append(
                    {
                        "domain": "photos",
                        "errorCode": e.code
                        if isinstance(e, BridgeError)
                        else "PHOTOS_FAILED",
                    }
                )
                coverage["photos"] = {
                    "requested": True,
                    "userTotal": 0,
                    "generatedTotal": 0,
                    "assetSkipped": 0,
                    "downloaded": 0,
                    "failed": 0,
                    "unavailable": 0,
                    "bytes": 0,
                    "status": "failed",
                    "imagesDownloaded": False,
                }
        else:
            coverage["photos"] = {"requested": False}
        coverage["supplementalFailures"] = failures
        coverage["collectionState"] = "finished_with_warnings" if failures else "finished"
        transport.check()
        progress(stage="save", percent=95, backup=base)
        result = write_archive(
            output,
            user,
            raw,
            master,
            master_raw,
            calls,
            coverage,
            extra,
            supplemental,
            image_links,
            replace_filename=base["filename"],
        )
        progress(stage="done", percent=100, backup=result)
        return result
    finally:
        identity = None
        token = None
