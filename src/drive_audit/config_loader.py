"""Configuration loading helpers."""

from typing import Any, Dict

import yaml

from .model import (
    HttpConfig,
    ModerateDeleteConfig,
    PlanfixConfig,
    PlanfixEndpointConfig,
    ShareFileConfig,
)
from .translations import TRANSLATIONS


def load_config(config_path: str) -> Dict[str, Any]:
    with open(config_path, "r", encoding="utf-8") as config_file:
        return yaml.safe_load(config_file)


def build_planfix_config(config_data: Dict[str, Any]) -> PlanfixConfig:
    planfix_section = config_data.get("planfix")
    if not planfix_section:
        raise ValueError("planfix configuration section is missing")
    contact_list = planfix_section.get("contactList")
    allowed_shared_folders = planfix_section.get("allowedSharedFolders") or {}
    denied_folders = planfix_section.get("deniedFolders") or []
    # A bare string would turn into a set of characters and deny nothing.
    if not isinstance(denied_folders, list):
        raise ValueError("planfix.deniedFolders must be a list of folder ids")
    max_list_age = planfix_section.get(
        "contactListMaxAgeHours", PlanfixConfig.contact_list_max_age_hours
    )
    # A YAML bool is an int here; `not >= 0` also rejects NaN.
    if type(max_list_age) not in (int, float) or not max_list_age >= 0:
        raise ValueError("planfix.contactListMaxAgeHours must be a number >= 0")
    return PlanfixConfig(
        get_child_tasks=PlanfixEndpointConfig(
            url=planfix_section["getChildTasks"]["url"],
            token=planfix_section["getChildTasks"]["token"],
        ),
        get_manager=PlanfixEndpointConfig(
            url=planfix_section["getManager"]["url"],
            token=planfix_section["getManager"]["token"],
        ),
        get_client_task=PlanfixEndpointConfig(
            url=planfix_section["getClientTask"]["url"],
            token=planfix_section["getClientTask"]["token"],
        ),
        update_contact=PlanfixEndpointConfig(
            url=planfix_section["updateContact"]["url"],
            token=planfix_section["updateContact"]["token"],
        ),
        role=planfix_section["role"],
        timeout=int(planfix_section.get("timeout", 120)),
        contact_list=(
            PlanfixEndpointConfig(url=contact_list["url"], token=contact_list["token"])
            if contact_list
            else None
        ),
        allowed_shared_folders={
            str(folder_id): {int(contact_id) for contact_id in contact_ids}
            for folder_id, contact_ids in allowed_shared_folders.items()
        },
        denied_folders={str(folder_id) for folder_id in denied_folders},
        contact_list_max_age_hours=max_list_age,
    )


def build_share_file_config(config_data: Dict[str, Any]) -> ShareFileConfig:
    section = config_data.get("share_file", {})
    return ShareFileConfig(
        days=int(section.get("days", 90)),
        role=str(section.get("role", "commenter")),
        public_client_folder=bool(section.get("public_client_folder", False)),
        order_folders=_parse_bool(
            section.get("order_folders", False), "share_file.order_folders"
        ),
    )


_TRUE_STRINGS = {"true", "yes", "on", "1"}
_FALSE_STRINGS = {"false", "no", "off", "0", ""}


def _parse_bool(value: Any, key: str) -> bool:
    """Parse a YAML flag strictly: a quoted "false" must not become True."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        folded = value.strip().casefold()
        if folded in _TRUE_STRINGS:
            return True
        if folded in _FALSE_STRINGS:
            return False
    raise ValueError(f"{key} must be true or false, got {value!r}")


def build_moderate_delete_config(config_data: Dict[str, Any]) -> ModerateDeleteConfig:
    section = config_data.get("commands", {}).get("moderate_delete", {})
    defaults = ModerateDeleteConfig()
    return ModerateDeleteConfig(
        sheet_id=str(section.get("sheet_id", defaults.sheet_id)),
        # An explicit ``name_marker: null`` must fail validation, not become "None".
        name_marker=str(section.get("name_marker", defaults.name_marker) or ""),
        scan_roots=list(section.get("scan_roots", defaults.scan_roots) or []),
        scan_interval_seconds=int(
            section.get("scan_interval_seconds", defaults.scan_interval_seconds)
        ),
        max_per_run=int(section.get("max_per_run", defaults.max_per_run)),
        report_csv=str(section.get("report_csv", defaults.report_csv)),
        use_activity_api=_parse_bool(
            section.get("use_activity_api", defaults.use_activity_api),
            "commands.moderate_delete.use_activity_api",
        ),
        allowed_renamer_domains=list(
            section.get("allowed_renamer_domains", defaults.allowed_renamer_domains)
            or []
        ),
        allow_folder_delete=_parse_bool(
            section.get("allow_folder_delete", defaults.allow_folder_delete),
            "commands.moderate_delete.allow_folder_delete",
        ),
    )


def build_http_config(config_data: Dict[str, Any]) -> HttpConfig:
    http_section = config_data.get("http")
    if not http_section:
        raise ValueError("http configuration section is missing")

    lang = str(config_data.get("lang", "en")).lower()
    if lang not in TRANSLATIONS:
        lang = "en"

    return HttpConfig(
        port=int(http_section["port"]), token=str(http_section["token"]), lang=lang
    )
