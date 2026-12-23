"""Route handler for the folder of one order, shared with its translator."""

import traceback
from pathlib import Path

from loguru import logger

from ..access_service import (
    duplicate_note,
    ensure_client_folder,
    extract_folder_id,
    normalize_emails,
    write_permission_row,
)
from ..google_client import (
    add_user_permission,
    create_folder,
    find_child_folder,
    get_file_permissions,
)
from ..http_utils import LocalizedError

TRANSLATIONS_FOLDER = "Переводы"
# Its own file: shared_folders.csv is closed as a whole as the list of link shares.
ORDER_FOLDERS_CSV = "order_folders.csv"
EDITOR_ROLES = {"writer", "fileOrganizer", "organizer"}


def _child_folder_id(service, parent_id: str, name: str, drive_id: str) -> str:
    folder = find_child_folder(service, parent_id, name, drive_id)
    return (folder or create_folder(service, parent_id, name, drive_id))["id"]


def handle(handler, payload, *, planfix_client, service, drive_config, role):
    """Handle the /create_order_folder route."""
    required_fields = ["contact_id", "folder_url", "task_id"]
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

    try:
        contact_id = int(payload["contact_id"])
        task_id = str(payload["task_id"]).strip()
        if not task_id.isdecimal() or int(task_id) == 0:
            raise LocalizedError("bad_task_id")
        client_folder_id = extract_folder_id(str(payload["folder_url"]))
        emails = list(
            {e.lower(): e for e in normalize_emails(payload.get("email"))}.values()
        )

        duplicates = ensure_client_folder(
            planfix_client, service, drive_config, client_folder_id, contact_id
        )
        translations_id = _child_folder_id(
            service, client_folder_id, TRANSLATIONS_FOLDER, drive_config.drive_id
        )
        folder_id = _child_folder_id(
            service, translations_id, str(int(task_id)), drive_config.drive_id
        )

        granted, existing = [], []
        if emails:
            editors = {
                permission.get("emailAddress", "").lower()
                for permission in get_file_permissions(service, folder_id)
                if permission.get("type") == "user"
                and permission.get("role") in EDITOR_ROLES
            }
            for email in emails:
                if email.lower() in editors:
                    existing.append(email)
                    continue
                # Opened before the grant: no access that remove_access can't see.
                with (Path(drive_config.output_dir) / ORDER_FOLDERS_CSV).open(
                    "a", encoding="utf-8", newline=""
                ) as csv_handle:
                    permission = add_user_permission(service, folder_id, email, role)
                    write_permission_row(
                        csv_handle,
                        contact_id=contact_id,
                        file_id=folder_id,
                        permission_id=permission.get("id"),
                        permission_email=email,
                        permission_type="user",
                        role=permission.get("role", role),
                    )
                granted.append(email)
    except LocalizedError as exc:
        logger.warning("create_order_folder refused ({})", exc.key)
        handler.send_json(200, {"answer": handler.translate(exc.key, **exc.context)})
        return
    except Exception as exc:  # pylint: disable=broad-except
        # Not logger.exception: diagnose=True would print the Planfix token.
        logger.error("create_order_folder failed: {}: {}", exc, traceback.format_exc())
        handler.send_json(200, {"answer": handler.translate("internal_server_error")})
        return

    folder_url = f"https://drive.google.com/drive/folders/{folder_id}"
    if emails:
        answer = handler.translate(
            "order_folder_access",
            folder_url=folder_url,
            granted=handler._format_accounts(granted),
            existing=handler._format_accounts(existing),
        )
    else:
        answer = handler.translate("order_folder_no_account", folder_url=folder_url)
    handler.send_json(
        200,
        {
            "answer": answer + duplicate_note(handler, duplicates),
            "folder_id": folder_id,
            "folder_url": folder_url,
            "granted_accounts": granted,
            "existing_accounts": existing,
        },
    )
