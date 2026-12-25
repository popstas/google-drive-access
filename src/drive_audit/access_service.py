"""Service-level helpers for Drive and Planfix orchestration."""

import ast
import csv
import json
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set, TextIO, Tuple, Union
from urllib.parse import parse_qs, urlparse

from googleapiclient.errors import HttpError
from loguru import logger

from .google_client import (
    add_user_permission,
    create_folder,
    ensure_public_subdir,
    find_child_folder,
    get_file_metadata,
    get_file_permissions,
    has_subfolders,
)
from .http_utils import LocalizedError
from .model import DriveConfig
from .planfix_client import PlanfixClient

FOLDER_MIME_TYPE = "application/vnd.google-apps.folder"
MAX_FOLDER_DEPTH = 30
TRANSLATIONS_FOLDER = "Переводы"


def extract_file_id(document_url: str) -> str:
    parsed = urlparse(document_url)
    query_params = parse_qs(parsed.query)
    if "id" in query_params and query_params["id"]:
        return query_params["id"][0]

    match = re.search(
        r"/(?:document|spreadsheets|presentation|file|folders)/d?/?([A-Za-z0-9_-]+)",
        parsed.path,
    )
    if match:
        return match.group(1)

    raise LocalizedError("unable_extract_file_id")


def extract_folder_id(folder_url: str) -> str:
    parsed = urlparse(folder_url)
    query_params = parse_qs(parsed.query)
    if "id" in query_params and query_params["id"]:
        return query_params["id"][0]

    match = re.search(r"/folders/([A-Za-z0-9_-]+)", parsed.path)
    if match:
        return match.group(1)

    raise LocalizedError("unable_extract_folder_id")


def parse_assignee_ids(assignee_id: Any) -> List[str]:
    """
    Parse assignee_id which can be:
    - A single value (string or number)
    - A Python-style array string like "['7', '1']"
    - A JSON array string like '["7", "1"]'
    - An actual JSON array
    """
    if isinstance(assignee_id, list):
        return [str(item) for item in assignee_id]

    if isinstance(assignee_id, (int, float)):
        return [str(assignee_id)]

    assignee_id_str = str(assignee_id).strip()

    if assignee_id_str.startswith("[") or (
        assignee_id_str.startswith("'") and "[" in assignee_id_str
    ):
        try:
            parsed = ast.literal_eval(assignee_id_str)
            if isinstance(parsed, list):
                return [str(item) for item in parsed]
        except (ValueError, SyntaxError):
            pass

        try:
            parsed = json.loads(assignee_id_str)
            if isinstance(parsed, list):
                return [str(item) for item in parsed]
        except json.JSONDecodeError:
            pass

    return [assignee_id_str]


def normalize_assignee_ids(assignee_ids: List[Union[str, Dict[str, Any]]]) -> List[str]:
    normalized_ids: List[str] = []
    for assignee_id in assignee_ids:
        if isinstance(assignee_id, dict):
            assignee_str = str(assignee_id.get("id", "")).strip()
        else:
            assignee_str = str(assignee_id).strip()

        if not assignee_str:
            continue

        if assignee_str.startswith("user:"):
            assignee_str = assignee_str.split(":", 1)[1]
        normalized_ids.append(assignee_str)
    return normalized_ids


def collect_google_accounts(
    planfix_client: PlanfixClient, assignee_ids: List[str]
) -> List[str]:
    google_accounts: List[str] = []
    seen_accounts = set()
    for assignee_id in assignee_ids:
        manager = planfix_client.get_manager(assignee_id)
        google_account = manager.get("google_account")
        if google_account and google_account not in seen_accounts:
            seen_accounts.add(google_account)
            google_accounts.append(google_account)
            logger.debug(
                "Collected google account {} for assignee {}",
                google_account,
                assignee_id,
            )
    return google_accounts


def set_permissions(
    service, folder_id: str, google_accounts: List[str], role: str
) -> List[Dict[str, Any]]:
    results: List[Dict[str, Any]] = []
    for account in google_accounts:
        permission = add_user_permission(service, folder_id, account, role)
        results.append(
            {
                "email": account,
                "permission_id": permission.get("id"),
                "role": role,
            }
        )
    return results


def collect_existing_user_accounts(service, folder_id: str) -> List[str]:
    permissions = get_file_permissions(service, folder_id)
    return [
        permission["emailAddress"]
        for permission in permissions
        if permission.get("type") == "user" and permission.get("emailAddress")
    ]


def normalize_emails(email: Union[str, List[Any], None]) -> List[str]:
    if email is None:
        return []
    if isinstance(email, str):
        raw_items = email.split(",")
    elif isinstance(email, list):
        raw_items = []
        for item in email:
            raw_items.extend(str(item).split(","))
    else:
        raw_items = [str(email)]

    seen: set = set()
    result: List[str] = []
    for item in raw_items:
        cleaned = item.strip()
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        result.append(cleaned)
    return result


def write_permission_row(
    handle: TextIO,
    *,
    contact_id: Optional[int],
    file_id: str,
    permission_id: str,
    permission_email: str,
    permission_type: str,
    role: str,
) -> None:
    """Append a direct permission to a CSV that remove_access takes it off by."""
    row = {
        "shared_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "contact_id": contact_id,
        "file_id": file_id,
        "permission_id": permission_id,
        "permission_email": permission_email,
        "permission_type": permission_type,
        "role": role,
        "inherited": "False",
        "inherited_from_id": "",
    }
    writer = csv.DictWriter(handle, fieldnames=list(row))
    if handle.tell() == 0:
        writer.writeheader()
    writer.writerow(row)


def ensure_folder_on_drive(
    drive_service, drive_config: DriveConfig, folder_id: str
) -> Optional[Dict[str, Any]]:
    """Refuse a folder the service account cannot manage.

    A folder in someone's My Drive (or on another shared drive) is visible
    to the service account, but every permission change on it fails with
    403. Check this before touching anything, so the user gets a clear
    message instead of an internal error.
    """
    if not drive_config.drive_id:
        return

    try:
        metadata = get_file_metadata(drive_service, folder_id)
    except HttpError as error:
        if getattr(getattr(error, "resp", None), "status", None) == 404:
            raise LocalizedError("folder_not_found") from error
        raise

    if metadata.get("driveId") != drive_config.drive_id:
        raise LocalizedError("folder_outside_drive")
    return metadata


def ensure_client_folder(
    planfix_client: PlanfixClient,
    drive_service,
    drive_config: DriveConfig,
    folder_id: str,
    contact_id: int,
) -> List[int]:
    """Refuse a folder that is not this contact's own client folder.

    The folder link comes from a CRM field a manager can type anything into,
    so call this before writing to Drive or granting anything.

    Returns the ids of this contact and its known duplicates when they share
    the folder, otherwise an empty list.
    """
    if folder_id in planfix_client.denied_folders:
        raise LocalizedError("service_folder")

    metadata = ensure_folder_on_drive(drive_service, drive_config, folder_id)

    # Client folders sit directly in the drive root. The root itself has no
    # parents, and granting it would open every client folder at once.
    if metadata is not None and (
        metadata.get("parents") != [drive_config.drive_id]
        or metadata.get("mimeType") != FOLDER_MIME_TYPE
    ):
        raise LocalizedError("not_client_folder")

    holders, foreign = folder_holders(planfix_client, folder_id, contact_id)
    if foreign:
        raise LocalizedError("folder_of_other_client", contacts=_join_ids(foreign))
    others = holders - {contact_id}
    return sorted(others | {contact_id}) if others else []


def folder_holders(
    planfix_client: PlanfixClient, folder_id: str, contact_id: Optional[int]
) -> Tuple[Set[int], Set[int]]:
    """Return the contacts linking the folder and those that bar contact_id.

    A cached list is enough only to say yes: a missing or foreign holder is
    decided on a fresh load. Without contact_id any holder is a yes.
    """
    allowed = planfix_client.allowed_shared_folders.get(folder_id, set())

    def is_own(holders):
        if contact_id is None:
            return bool(holders)
        return contact_id in holders and (holders == {contact_id} or holders <= allowed)

    holders = planfix_client.find_folder_holders(
        folder_id, cached_ok=is_own, contact_id=contact_id
    )
    if contact_id is None or (contact_id in allowed and holders <= allowed):
        return holders, set()
    return holders, holders - {contact_id}


def _join_ids(contact_ids) -> str:
    return ", ".join(str(contact_id) for contact_id in sorted(contact_ids))


def ensure_client_file(
    planfix_client: PlanfixClient,
    drive_service,
    drive_config: DriveConfig,
    parents: Optional[List[str]],
    contact_id: Optional[int],
) -> None:
    """Refuse a file that is not inside a client folder (this contact's one).

    Climbs from the file's parents to the folder lying directly in the drive
    root. Anything short of reaching it refuses.
    """
    for _ in range(MAX_FOLDER_DEPTH):
        if not parents or parents[0] == drive_config.drive_id:
            break
        folder_id = parents[0]
        if folder_id in planfix_client.denied_folders:
            raise LocalizedError("service_folder")
        parents = get_file_metadata(drive_service, folder_id).get("parents")
        if parents == [drive_config.drive_id]:
            holders, foreign = folder_holders(planfix_client, folder_id, contact_id)
            if not holders:
                break
            if foreign:
                raise LocalizedError(
                    "file_of_other_client", contacts=_join_ids(foreign)
                )
            return
    raise LocalizedError("file_folder_without_client")


def _is_translation_folder(
    drive_service, drive_config: DriveConfig, folder_id: str
) -> bool:
    """`<client folder>/Переводы` or `<client folder>/Переводы/<task number>`.

    The name alone is not enough: whoever has a grant on another first-level
    folder can rename it. So "Переводы" must also carry no grant of its own.
    """
    folder = get_file_metadata(drive_service, folder_id)
    if folder.get("name", "").isdecimal():
        folder_id = folder["parents"][0]
        folder = get_file_metadata(drive_service, folder_id)
    if folder.get("name") != TRANSLATIONS_FOLDER:
        return False
    client = get_file_metadata(drive_service, folder["parents"][0])
    if client.get("parents") != [drive_config.drive_id]:
        return False
    permissions = get_file_permissions(drive_service, folder_id)
    # An empty list is a failed request: a shared drive folder always has members.
    return bool(permissions) and all(
        (
            permission.get("type") == "anyone"
            and permission.get("role") in ("reader", "commenter")
        )
        or all(
            detail.get("inherited")
            for detail in permission.get("permissionDetails") or [{}]
        )
        for permission in permissions
    )


def ensure_order_folder(
    planfix_client: PlanfixClient,
    drive_service,
    drive_config: DriveConfig,
    folder_id: str,
    parents: Optional[List[str]],
    contact_id: Optional[int],
) -> None:
    """Refuse a folder that is not the folder of one order of this contact.

    A link opens the whole tree, so the client folder itself and a folder with
    subfolders (say, every article of the client) are refused. The folders of
    translations may have subfolders.
    """
    if contact_id is None:
        raise LocalizedError("share_folder_without_contact")
    if folder_id in planfix_client.denied_folders:
        raise LocalizedError("service_folder")
    if parents == [drive_config.drive_id]:
        raise LocalizedError("share_folder_is_client_folder")
    ensure_client_file(planfix_client, drive_service, drive_config, parents, contact_id)
    if has_subfolders(
        drive_service, folder_id, drive_config.drive_id
    ) and not _is_translation_folder(drive_service, drive_config, folder_id):
        raise LocalizedError("share_folder_has_subfolders")


def duplicate_note(handler, duplicates: List[int]) -> str:
    """Line for the answer when the folder is shared with a duplicate contact."""
    if not duplicates:
        return ""
    contacts = _join_ids(duplicates)
    return " \n" + handler.translate("duplicate_contact", contacts=contacts)


def grant_access(
    planfix_client: PlanfixClient,
    drive_service,
    drive_config: DriveConfig,
    role: str,
    task_id: int,
    initial_assignee_ids: List[str],
    folder_id: str,
    email: Union[str, List[Any], None] = None,
) -> Dict[str, List[str]]:
    ensure_folder_on_drive(drive_service, drive_config, folder_id)

    if drive_config.public_subdir:
        ensure_public_subdir(
            drive_service,
            folder_id,
            drive_config.public_subdir,
            drive_config.drive_id,
        )

    email_accounts = normalize_emails(email)
    if email_accounts:
        google_accounts = email_accounts
    else:
        tasks = planfix_client.get_child_tasks(task_id)
        assignee_ids = PlanfixClient.collect_assignee_ids(tasks, initial_assignee_ids)
        google_accounts = collect_google_accounts(planfix_client, sorted(assignee_ids))
    existing_accounts = collect_existing_user_accounts(drive_service, folder_id)
    existing_accounts_set = set(existing_accounts)

    new_accounts = [
        account for account in google_accounts if account not in existing_accounts_set
    ]

    if new_accounts:
        set_permissions(drive_service, folder_id, new_accounts, role)

    return {
        "granted_accounts": new_accounts,
        "existing_accounts": [
            account for account in google_accounts if account in existing_accounts_set
        ],
    }


def get_task_and_assignees(
    planfix_client: PlanfixClient, contact_id: int
) -> Tuple[int, List[str]]:
    client_task = planfix_client.get_client_task(contact_id)
    if not client_task.get("found"):
        raise LocalizedError("client_task_not_found")

    task_id = int(client_task.get("taskId"))
    assignees = client_task.get("assignees", {}).get("users", [])
    initial_assignee_ids = normalize_assignee_ids(assignees)
    return task_id, initial_assignee_ids


def create_client_folder(drive_service, drive_config: DriveConfig, folder_name: str):
    folder_name = folder_name.strip()
    if not folder_name:
        raise LocalizedError("folder_name_empty")

    existing_folder = find_child_folder(
        drive_service,
        drive_config.root_folder_id,
        folder_name,
        drive_config.drive_id,
    )
    if existing_folder:
        return existing_folder, False

    folder = create_folder(
        drive_service,
        drive_config.root_folder_id,
        folder_name,
        drive_config.drive_id,
    )
    return folder, True
