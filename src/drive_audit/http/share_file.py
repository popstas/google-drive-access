"""Route handler for sharing a file via 'anyone with the link'.

Only documents are shared: a folder link is refused, because an `anyone`
permission on a folder opens its whole tree and never expires.
"""

import traceback
from datetime import datetime, timedelta, timezone

from googleapiclient.errors import HttpError
from loguru import logger

from ..access_service import ensure_client_file, extract_file_id
from ..google_client import (
    create_anyone_permission,
    get_file_metadata,
    get_file_permissions,
)
from ..http_utils import LocalizedError

FOLDER_MIME = "application/vnd.google-apps.folder"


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

        if metadata.get("driveId") != drive_config.drive_id:
            handler.send_json(
                200, {"answer": handler.translate("share_file_outside_drive")}
            )
            return

        # A folder shared with `anyone` exposes everything inside it, now and
        # later, and the permission cannot expire. That is the leak found on
        # 15.08.2026 in client folders, so refuse folder links outright.
        if metadata.get("mimeType") == FOLDER_MIME:
            handler.send_json(
                200, {"answer": handler.translate("share_file_is_folder")}
            )
            return

        # Before the permissions: an already open file of another client must
        # not be reported as shared. Parents only, so a traceback logged from
        # this line carries no file name.
        parents = metadata.get("parents")
        ensure_client_file(planfix_client, service, drive_config, parents, contact_id)

        permissions = get_file_permissions(service, file_id)
        anyone_perm = next((p for p in permissions if p.get("type") == "anyone"), None)
        if anyone_perm:
            handler.send_json(
                200,
                {
                    "answer": handler.translate(
                        "share_file_already_shared",
                        role=anyone_perm.get("role", "unknown"),
                    )
                },
            )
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
