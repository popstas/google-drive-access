"""Route handler for sharing a file via 'anyone with the link'.

An `anyone` permission on a folder opens its whole tree and never expires, so
a folder link is refused unless `share_file.order_folders` is on, and then only
the folder of one order is opened, view only.
"""

import csv
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path

from googleapiclient.errors import HttpError
from loguru import logger

from ..access_service import (
    FOLDER_MIME_TYPE,
    ensure_client_file,
    ensure_order_folder,
    extract_file_id,
)
from ..google_client import (
    create_anyone_permission,
    get_file_metadata,
    get_file_permissions,
)
from ..http_utils import LocalizedError

SHARED_FOLDERS_CSV = "shared_folders.csv"


def _record_shared_folder(output_dir: str, folder_id: str, contact_id: int) -> None:
    """List the folder in the CSV that the remove_access command closes links by."""
    row = {
        "shared_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "contact_id": contact_id,
        "file_id": folder_id,
        "permission_id": "anyoneWithLink",  # Drive's constant id of this permission
        "permission_email": "",
        "permission_type": "anyone",
        "role": "reader",
        "inherited": "False",
        "inherited_from_id": "",
    }
    with (Path(output_dir) / SHARED_FOLDERS_CSV).open(
        "a", encoding="utf-8", newline=""
    ) as handle:
        writer = csv.DictWriter(handle, fieldnames=list(row))
        if handle.tell() == 0:
            writer.writeheader()
        writer.writerow(row)


def handle(
    handler, payload, *, planfix_client, service, drive_config, share_file_config
):
    """Handle the /share_file route."""
    required_fields = ["document_url"]
    missing_fields = [field for field in required_fields if field not in payload]
    if missing_fields:
        handler.send_json(
            200,
            {
                "answer": handler.translate(
                    "missing_fields", fields=", ".join(missing_fields)
                )
            },
        )
        return

    document_url = None  # logged by the refusals below
    try:
        document_url = str(payload["document_url"])
        contact_id = payload.get("contact_id")
        if contact_id in (None, ""):
            contact_id = None
            logger.warning("share_file without contact_id: {}", document_url)
        else:
            contact_id = int(contact_id)

        file_id = extract_file_id(document_url)

        try:
            metadata = get_file_metadata(service, file_id)
        except HttpError as error:
            if hasattr(error, "resp") and error.resp.status == 404:
                handler.send_json(
                    200, {"answer": handler.translate("share_file_not_found")}
                )
                return
            raise

        is_folder = metadata.get("mimeType") == FOLDER_MIME_TYPE
        if metadata.get("driveId") != drive_config.drive_id:
            key = "share_file_outside_drive"
            if is_folder and share_file_config.order_folders:
                key = "folder_outside_drive"
            handler.send_json(200, {"answer": handler.translate(key)})
            return

        # A folder shared with `anyone` exposes everything inside it, now and
        # later, and the permission cannot expire. That is the leak found on
        # 15.08.2026 in client folders, so folder links are off by default.
        if is_folder and not share_file_config.order_folders:
            handler.send_json(
                200, {"answer": handler.translate("share_file_is_folder")}
            )
            return

        # Before the permissions: an already open file of another client must
        # not be reported as shared. Parents only, so a traceback logged from
        # this line carries no file name.
        parents = metadata.get("parents")
        if is_folder:
            if metadata.get("trashed"):
                raise LocalizedError("folder_not_found")
            ensure_order_folder(
                planfix_client, service, drive_config, file_id, parents, contact_id
            )
        else:
            ensure_client_file(
                planfix_client, service, drive_config, parents, contact_id
            )

        permissions = get_file_permissions(service, file_id)
        anyone_perm = next((p for p in permissions if p.get("type") == "anyone"), None)
        if anyone_perm:
            handler.send_json(
                200,
                {
                    "answer": handler.translate(
                        (
                            "share_folder_already_shared"
                            if is_folder
                            else "share_file_already_shared"
                        ),
                        role=anyone_perm.get("role", "unknown"),
                    )
                },
            )
            return

        if is_folder:
            # Recorded first: a row without a permission is harmless, an open
            # folder missing from the list would never be closed.
            _record_shared_folder(drive_config.output_dir, file_id, contact_id)
            create_anyone_permission(service, file_id, "reader", None)
            handler.send_json(200, {"answer": handler.translate("share_folder_shared")})
            return

        role = share_file_config.role
        days = share_file_config.days
        expiration_time = None
        if days > 0:
            expiration_time = (
                datetime.now(timezone.utc) + timedelta(days=days)
            ).strftime("%Y-%m-%dT%H:%M:%S.000Z")

        create_anyone_permission(service, file_id, role, expiration_time)

        if days > 0:
            answer = handler.translate("share_file_shared", days=days, role=role)
        else:
            answer = handler.translate("share_file_shared_no_expire", role=role)

    except LocalizedError as exc:
        logger.warning("share_file refused ({}): {}", exc.key, document_url)
        handler.send_json(200, {"answer": handler.translate(exc.key, **exc.context)})
        return
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("share_file refused (internal_server_error): {}", document_url)
        # Not logger.exception: diagnose=True would print the Planfix token.
        logger.error("share_file failed: {}: {}", exc, traceback.format_exc())
        handler.send_json(200, {"answer": handler.translate("internal_server_error")})
        return

    handler.send_json(200, {"answer": answer})
