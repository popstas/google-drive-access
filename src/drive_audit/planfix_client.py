from time import time
from typing import Any, Dict, List, Set, Tuple

import requests
from loguru import logger

from .http_utils import LocalizedError, extract_folder_id
from .model import PlanfixConfig

# Contact custom field that holds the link to the client's Drive folder.
_FOLDER_FIELD_ID = 823
_CONTACT_PAGE_SIZE = 100
# Guards against an endpoint that ignores the offset: 100k contacts.
_MAX_CONTACT_PAGES = 1000


class PlanfixClient:
    def __init__(self, config: PlanfixConfig):
        self._config = config
        self._manager_cache: Dict[str, Tuple[Dict[str, Any], float]] = {}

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

    def find_folder_holders(self, folder_id: str) -> Set[int]:
        """Return ids of all contacts whose folder field links to folder_id.

        Planfix silently ignores "contains" filters, so every contact with a
        filled field is paged through and compared here. Any doubt about the
        answer raises: no answer must never read as "nobody holds it".
        """
        endpoint = self._config.contact_list
        if endpoint is None:
            raise ValueError("planfix.contactList is not configured")

        holders: Set[int] = set()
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
                logger.debug("Folder {} is held by contacts {}", folder_id, holders)
                return holders

            for contact in contacts:
                for custom_field in contact.get("customFieldData", []):
                    if custom_field.get("field", {}).get("id") != _FOLDER_FIELD_ID:
                        continue
                    field_seen = True
                    # One field may carry several links, e.g. on separate lines.
                    for part in str(custom_field.get("value") or "").split():
                        try:
                            linked_id = extract_folder_id(part)
                        except LocalizedError:
                            continue
                        if linked_id == folder_id:
                            holders.add(int(contact["id"]))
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
