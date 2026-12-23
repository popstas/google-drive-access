import re
from time import time
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

import requests
from loguru import logger

from .model import PlanfixConfig

# Contact custom field that holds the link to the client's Drive folder.
_FOLDER_FIELD_ID = 823
_CONTACT_PAGE_SIZE = 100
# Guards against an endpoint that ignores the offset: 100k contacts.
_MAX_CONTACT_PAGES = 1000
# A full lookup takes ~15 s and the server handles one request at a time.
_FOLDER_INDEX_TTL = 600
_CARD_TIMEOUT = 10
# The field is free text (several links, HTML), so ids are searched in all of it.
_FOLDER_LINK_ID = re.compile(r"(?:/folders/|[?&;]id=)([A-Za-z0-9_-]+)")


def _linked_folders(contact: Dict[str, Any]) -> Optional[Set[str]]:
    """Folder ids in the contact's folder field; None when it has no such field."""
    values = [
        str(custom_field.get("value") or "")
        for custom_field in contact.get("customFieldData", [])
        if custom_field.get("field", {}).get("id") == _FOLDER_FIELD_ID
    ]
    if not values:
        return None
    return {folder for value in values for folder in _FOLDER_LINK_ID.findall(value)}


class PlanfixClient:
    def __init__(self, config: PlanfixConfig):
        self._config = config
        self._manager_cache: Dict[str, Tuple[Dict[str, Any], float]] = {}
        self._folder_index: Dict[str, Set[int]] = {}
        self._folder_index_time = 0.0

    @staticmethod
    def _headers(token: str) -> Dict[str, str]:
        return {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }

    def get_child_tasks(self, task_id: int) -> List[Dict[str, Any]]:
        payload = {"parentTaskId": task_id, "recursive": True}
        logger.debug("Fetching child tasks for task_id={}", task_id)
        response = requests.post(
            self._config.get_child_tasks.url,
            headers=self._headers(self._config.get_child_tasks.token),
            json=payload,
            timeout=self._config.timeout,
        )
        response.raise_for_status()
        data = response.json()
        tasks = data.get("tasks", [])
        if not isinstance(tasks, list):
            raise ValueError("Unexpected response structure for child tasks")
        logger.info("Received {} child tasks", len(tasks))
        return tasks

    def get_manager(self, assignee_id: str) -> Dict[str, Any]:
        # Check cache
        if assignee_id in self._manager_cache:
            cached_manager, cached_time = self._manager_cache[assignee_id]
            if time() - cached_time < 86400:  # 24 hours
                logger.debug("Using cached manager for assignee_id={}", assignee_id)
                return cached_manager
            else:
                logger.debug(
                    "Cache expired for assignee_id={}, fetching fresh data",
                    assignee_id,
                )

        payload = {"id": int(assignee_id)}
        logger.debug("Fetching manager for assignee_id={}", assignee_id)
        response = requests.post(
            self._config.get_manager.url,
            headers=self._headers(self._config.get_manager.token),
            json=payload,
            timeout=self._config.timeout,
        )
        response.raise_for_status()
        manager = response.json()
        logger.debug("Manager lookup result for {}: {}", assignee_id, manager)

        # Store in cache
        self._manager_cache[assignee_id] = (manager, time())

        return manager

    def get_client_task(self, client_id: int) -> Dict[str, Any]:
        payload = {"clientId": client_id}
        logger.debug("Fetching client task for client_id={}", client_id)
        response = requests.post(
            self._config.get_client_task.url,
            headers=self._headers(self._config.get_client_task.token),
            json=payload,
            timeout=self._config.timeout,
        )
        response.raise_for_status()
        client_task = response.json()
        logger.debug("Client task lookup result for {}: {}", client_id, client_task)
        return client_task

    def update_contact(self, contact_id: str, google_folder: str) -> Dict[str, Any]:
        try:
            contact_id_int = int(contact_id)
        except (ValueError, TypeError):
            raise ValueError(f"Invalid contact ID: {contact_id} (must be a number)")
        payload = {"contactId": contact_id_int, "google_folder": google_folder}
        logger.debug(
            "Updating contact {} with google_folder={}", contact_id_int, google_folder
        )
        response = requests.post(
            self._config.update_contact.url,
            headers=self._headers(self._config.update_contact.token),
            json=payload,
            timeout=self._config.timeout,
        )
        response.raise_for_status()
        result = response.json()
        logger.debug("Update contact result for {}: {}", contact_id_int, result)
        return result

    @property
    def allowed_shared_folders(self) -> Dict[str, Set[int]]:
        return self._config.allowed_shared_folders

    @property
    def denied_folders(self) -> Set[str]:
        return self._config.denied_folders

    def find_folder_holders(
        self,
        folder_id: str,
        cached_ok: Callable[[Set[int]], bool],
        contact_id: Optional[int] = None,
    ) -> Set[int]:
        """Return ids of all contacts whose folder field links to folder_id.

        A cached answer is returned only when cached_ok accepts it: from a list
        up to _FOLDER_INDEX_TTL old, or from one up to contactListMaxAgeHours old
        when the card of contact_id, read now, links the folder. Anything else
        is decided on a fresh load. A failed load raises and caches nothing.
        """
        age = time() - self._folder_index_time
        holders = set(self._folder_index.get(folder_id, ()))
        if age < _FOLDER_INDEX_TTL and cached_ok(holders):
            return holders
        if (
            contact_id is not None
            and self._folder_index_time  # never loaded: nobody else is known
            and age < self._config.contact_list_max_age_hours * 3600
            and self._card_links_folder(contact_id, folder_id)
            and cached_ok(holders | {contact_id})
        ):
            return holders | {contact_id}
        started = time()
        self._folder_index = self._load_folder_index()
        self._folder_index_time = started
        holders = set(self._folder_index.get(folder_id, ()))
        logger.debug("Folder {} is held by contacts {}", folder_id, holders)
        return holders

    def remember_folder_holder(self, folder_id: str, contact_id: int) -> None:
        """Record a client folder that was just handed to a contact."""
        self._folder_index.setdefault(folder_id, set()).add(contact_id)
        # No longer fresh enough to answer alone, still usable next to a card.
        self._folder_index_time = min(
            self._folder_index_time, time() - _FOLDER_INDEX_TTL
        )

    def _card_links_folder(self, contact_id: int, folder_id: str) -> bool:
        """Whether the contact's card, read now, links folder_id.

        Any failure means "not confirmed": the full list then decides.
        """
        endpoint = self._config.contact_list
        if endpoint is None or not endpoint.url.endswith("/list"):
            return False
        try:
            response = requests.get(
                f"{endpoint.url[: -len('/list')]}/{contact_id}",
                headers=self._headers(endpoint.token),
                params={"fields": f"id,{_FOLDER_FIELD_ID}"},
                timeout=min(_CARD_TIMEOUT, self._config.timeout),
            )
            response.raise_for_status()
            data = response.json()
            contact = data["contact"]
            if data["result"] != "success" or contact["id"] != contact_id:
                raise ValueError("Unexpected response for contact")
            return folder_id in (_linked_folders(contact) or ())
        except Exception as exc:  # pylint: disable=broad-except
            # The type only: some requests errors quote the Authorization header.
            logger.warning(
                "Contact {} card not read: {}", contact_id, type(exc).__name__
            )
            return False

    def _load_folder_index(self) -> Dict[str, Set[int]]:
        """Map each linked folder id to the contacts that link to it.

        Planfix silently ignores "contains" filters, so every contact with a
        filled field is paged through. Any doubt about the answer raises: no
        answer must never read as "nobody holds it".
        """
        endpoint = self._config.contact_list
        if endpoint is None:
            raise ValueError("planfix.contactList is not configured")

        index: Dict[str, Set[int]] = {}
        offset = 0
        field_seen = False
        for _ in range(_MAX_CONTACT_PAGES):
            response = requests.post(
                endpoint.url,
                headers=self._headers(endpoint.token),
                json={
                    "offset": offset,
                    "pageSize": _CONTACT_PAGE_SIZE,
                    "fields": f"id,{_FOLDER_FIELD_ID}",
                    "filters": [
                        {
                            "type": 4101,
                            "field": _FOLDER_FIELD_ID,
                            "operator": "notequal",
                            "value": "",
                        }
                    ],
                },
                timeout=self._config.timeout,
            )
            response.raise_for_status()
            data = response.json()
            contacts = data.get("contacts")
            if data.get("result") != "success" or not isinstance(contacts, list):
                raise ValueError("Unexpected response for contact list")
            if not contacts:
                if not field_seen:
                    raise ValueError("Contact list returned no folder links at all")
                return index

            for contact in contacts:
                linked = _linked_folders(contact)
                if linked is None:
                    continue
                field_seen = True
                for linked_id in linked:
                    index.setdefault(linked_id, set()).add(int(contact["id"]))
            # A short page is not necessarily the last one; stepping by the
            # received count can only overlap, never skip.
            offset += len(contacts)
        raise ValueError("Contact list did not end")

    @staticmethod
    def collect_assignee_ids(
        tasks: List[Dict[str, Any]], initial_assignee_ids: List[str]
    ) -> Set[str]:
        assignee_ids: Set[str] = set()
        for task in tasks:
            users = task.get("assignees", {}).get("users", [])
            for user in users:
                user_id = user.get("id", "")
                if user_id.startswith("user:"):
                    assignee_ids.add(user_id.split(":", 1)[1])
        for initial_assignee_id in initial_assignee_ids:
            assignee_ids.add(str(initial_assignee_id))
        return assignee_ids
