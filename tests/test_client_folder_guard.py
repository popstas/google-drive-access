"""Access is granted only to the contact's own client folder."""

import csv
import dataclasses
from types import SimpleNamespace

import pytest
import requests
from googleapiclient.errors import HttpError
from loguru import logger

from drive_audit.access_service import ensure_client_folder, folder_holders
from drive_audit.commands.remove_access import remove_access
from drive_audit.config_loader import build_planfix_config
from drive_audit.http import (
    create_client_folder,
    set_client_folder_access,
    share_file,
    share_folder,
)
from drive_audit.http_utils import LocalizedError
from drive_audit.model import DriveConfig, ShareFileConfig
from drive_audit.planfix_client import PlanfixClient
from drive_audit.translations import translate

REAL_POST = requests.post  # before the world fixture fakes it
FOLDER = "folderOwn"
FOLDER_URL = f"https://drive.google.com/drive/folders/{FOLDER}"
FOLDER_MIME = "application/vnd.google-apps.folder"
HELD_BY_2 = "Папка записана у другого клиента (контакты 2)"
DUPLICATE_NOTE = "Внимание: у контакта есть дубль, контакты 1, 2"
ALLOWED = {FOLDER: [1, 2]}


class Handler:
    def __init__(self):
        self.responses = []

    def send_json(self, status_code, payload):
        self.responses.append((status_code, payload))

    def translate(self, key, **context):
        return translate("ru", key, **context)

    def _format_accounts(self, accounts):
        return ", ".join(accounts)

    @property
    def answer(self):
        return self.responses[0][1]["answer"]


class Response:
    def __init__(self, data, status=200):
        self._data = data
        self.status = status

    def raise_for_status(self):
        if self.status >= 400:
            raise requests.HTTPError(f"{self.status}")

    def json(self):
        if isinstance(self._data, Exception):
            raise self._data
        return self._data


def contact(contact_id, value):
    return {
        "id": contact_id,
        "customFieldData": [{"field": {"id": 823}, "value": value}],
    }


def url(folder_id):
    return f"https://drive.google.com/drive/folders/{folder_id}"


def page(*contacts):
    return Response({"result": "success", "contacts": list(contacts)})


def card(contact_id, value):
    return Response({"result": "success", "contact": contact(contact_id, value)})


def planfix_config(allowed=None, contact_list=True, denied=None, **extra):
    endpoint = {"url": "https://planfix.example.com/x", "token": "t"}
    section = {
        name: endpoint
        for name in ("getChildTasks", "getManager", "getClientTask", "updateContact")
    }
    section["role"] = "writer"
    if contact_list:
        section["contactList"] = {
            "url": "https://planfix.example.com/rest/contact/list",
            "token": "list-token",
        }
    if allowed:
        section["allowedSharedFolders"] = allowed
    if denied is not None:
        section["deniedFolders"] = denied
    section.update(extra)
    return build_planfix_config({"planfix": section})


@pytest.fixture
def drive_config():
    return DriveConfig(
        credentials_file="creds.json",
        delegated_user=None,
        drive_id="drive",
        root_folder_id="drive",
        root_folder_name="Root",
        include_trashed=False,
        include_shortcuts=True,
        max_depth=None,
        limit=None,
        public_subdir="public",
        writer_subdir="docs",
        output_dir="./data",
        yaml_file="drive_audit.yml",
        files_csv="files.csv",
        permissions_csv="permissions.csv",
    )


@pytest.fixture
def world(monkeypatch):
    """Fake Drive and Planfix; records every write the routes attempt."""

    class World:
        metadata = {"driveId": "drive", "parents": ["drive"], "mimeType": FOLDER_MIME}
        pages = [page(contact(1, FOLDER_URL))]
        requests = []
        writes = []

    state = World()
    state.requests, state.writes = [], []

    def fake_post(post_url, headers, json, timeout):
        state.requests.append((post_url, headers, json))
        index = len(state.requests) - 1
        return state.pages[index] if index < len(state.pages) else page()

    monkeypatch.setattr("drive_audit.planfix_client.requests.post", fake_post)
    state.cards, state.card_reads = {}, []

    def fake_get(card_url, headers, params, timeout):
        state.card_reads.append((card_url, headers, params, timeout))
        contact_id = int(card_url.rsplit("/", 1)[1])
        answer = state.cards.get(contact_id, Response({}, status=400))
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr("drive_audit.planfix_client.requests.get", fake_get)
    monkeypatch.setattr(
        "drive_audit.access_service.get_file_metadata",
        lambda service, file_id: state.metadata,
    )

    def write(name, result=None):
        def fake(*args, **kwargs):
            state.writes.append(name)
            return result

        return fake

    report = {"granted_accounts": ["a@example.com"], "existing_accounts": []}
    for route in ("set_client_folder_access", "share_folder", "create_client_folder"):
        monkeypatch.setattr(
            f"drive_audit.http.{route}.grant_access", write("grant_access", report)
        )
    for route in ("set_client_folder_access", "share_folder"):
        monkeypatch.setattr(
            f"drive_audit.http.{route}.create_anyone_permission", write("anyone")
        )
    monkeypatch.setattr(
        "drive_audit.http.share_folder.find_child_folder",
        lambda *args: {"id": "sub"},
    )
    monkeypatch.setattr(
        "drive_audit.http.share_folder.get_item_info",
        lambda *args: {"mimeType": FOLDER_MIME, "parents": [FOLDER]},
    )
    return state


def set_access(drive_config, config=None, contact_id=1, folder_url=FOLDER_URL):
    handler = Handler()
    set_client_folder_access.handle(
        handler,
        {
            "contact_id": contact_id,
            "folder_url": folder_url,
            "email": "a@example.com",
        },
        planfix_client=PlanfixClient(config or planfix_config()),
        service=object(),
        drive_config=drive_config,
        role="writer",
    )
    return handler


def test_own_folder_is_granted(world, drive_config):
    handler = set_access(drive_config)

    assert world.writes == ["grant_access"]
    assert handler.responses[0][1]["granted_accounts"] == ["a@example.com"]
    assert "дубль" not in handler.answer


def test_folder_nobody_holds_is_granted(world, drive_config):
    world.pages = [page(contact(2, url("otherFolder")), contact(3, "no link here"))]

    set_access(drive_config)

    assert world.writes == ["grant_access"]


def test_holder_search_request(world, drive_config):
    set_access(drive_config)

    post_url, headers, body = world.requests[0]
    assert post_url == "https://planfix.example.com/rest/contact/list"
    assert headers["Authorization"] == "Bearer list-token"
    assert body == {
        "offset": 0,
        "pageSize": 100,
        "fields": "id,823",
        "filters": [{"type": 4101, "field": 823, "operator": "notequal", "value": ""}],
    }


def test_foreign_folder_is_refused(world, drive_config):
    world.pages = [page(contact(2, FOLDER_URL))]

    handler = set_access(drive_config)

    assert handler.answer == HELD_BY_2
    assert world.writes == []


@pytest.mark.parametrize(
    "value",
    [
        f"{FOLDER_URL}?usp=drive_link",
        f"https://drive.google.com/drive/u/1/folders/{FOLDER}",
        f"https://drive.google.com/open?id={FOLDER}",
        f"{url('otherFolder')}\n{FOLDER_URL}",
        f"{url('otherFolder')},{FOLDER_URL}",
        f"{url('otherFolder')};{FOLDER_URL}",
        f"{url('otherFolder')}<br>{FOLDER_URL}",
        f'<a href="https://drive.google.com/open?usp=x&amp;id={FOLDER}">link</a>',
        f"see https://[ {FOLDER_URL}",
    ],
)
def test_holder_link_forms_are_recognised(world, drive_config, value):
    world.pages = [page(contact(2, value))]

    handler = set_access(drive_config)

    assert handler.answer == HELD_BY_2
    assert world.writes == []


def test_holder_on_a_later_page_is_found(world, drive_config):
    # A short page is not necessarily the last one: only an empty page ends it.
    world.pages = [
        page(contact(1, FOLDER_URL)),
        page(contact(2, FOLDER_URL)),
    ]

    handler = set_access(drive_config)

    assert [body["offset"] for _, _, body in world.requests] == [0, 1, 2]
    assert handler.answer == HELD_BY_2
    assert world.writes == []


def test_listed_duplicate_is_granted(world, drive_config):
    world.pages = [page(contact(1, FOLDER_URL), contact(2, FOLDER_URL))]

    handler = set_access(drive_config, planfix_config(allowed=ALLOWED))

    assert world.writes == ["grant_access"]
    assert handler.answer.endswith(DUPLICATE_NOTE)


@pytest.mark.parametrize(
    "holders, contact_id, named",
    [
        ([1, 2, 3], 1, "2, 3"),  # a holder outside the list
        ([1, 2], 4, "1, 2"),  # the requester is outside the list
    ],
)
def test_contact_outside_the_list_is_refused(
    world, drive_config, holders, contact_id, named
):
    world.pages = [page(*[contact(holder, FOLDER_URL) for holder in holders])]

    handler = set_access(
        drive_config, planfix_config(allowed={FOLDER: [1, 2]}), contact_id
    )

    assert handler.answer == f"Папка записана у другого клиента (контакты {named})"
    assert world.writes == []


@pytest.mark.parametrize(
    "metadata",
    [
        # the drive root: files.get returns no parents for it
        {"driveId": "drive", "mimeType": FOLDER_MIME},
        {"driveId": "drive", "parents": ["client"], "mimeType": FOLDER_MIME},
        {"driveId": "drive", "parents": ["drive"], "mimeType": "text/plain"},
    ],
)
def test_not_a_client_folder_is_refused(world, drive_config, metadata):
    world.metadata = metadata

    handler = set_access(drive_config)

    assert handler.answer == (
        "Это не клиентская папка: нужна папка клиента в корне общего диска"
    )
    assert world.writes == []


def test_folder_outside_drive_keeps_its_message(world, drive_config):
    world.metadata = {"driveId": "another", "parents": ["x"], "mimeType": FOLDER_MIME}

    handler = set_access(drive_config)

    assert handler.answer == translate("ru", "folder_outside_drive")
    assert world.writes == []


def test_without_drive_id_holders_are_still_checked(world, drive_config):
    world.pages = [page(contact(2, FOLDER_URL))]

    handler = set_access(dataclasses.replace(drive_config, drive_id=""))

    assert handler.answer == HELD_BY_2
    assert world.writes == []


@pytest.mark.parametrize(
    "response",
    [
        Response({}, status=500),
        Response({"result": "fail", "contacts": []}),
        Response({"result": "success"}),
        # nothing carries the field: the lookup is broken, not "nobody holds it"
        page(),
        page({"id": 2, "customFieldData": []}),
    ],
)
def test_planfix_failure_refuses(world, drive_config, response):
    world.pages = [response]

    handler = set_access(drive_config)

    assert handler.answer == translate("ru", "internal_server_error")
    assert world.writes == []


def test_missing_contact_list_config_refuses(world, drive_config):
    handler = set_access(drive_config, planfix_config(contact_list=False))

    assert handler.answer == translate("ru", "internal_server_error")
    assert world.writes == []


def share(drive_config, config=None):
    handler = Handler()
    share_folder.handle(
        handler,
        {
            "contact_id": 1,
            "folder_url": FOLDER_URL,
            "email": "a@example.com",
            "public_access": True,
        },
        planfix_client=PlanfixClient(config or planfix_config()),
        service=object(),
        drive_config=drive_config,
        role="writer",
    )
    return handler


def test_share_folder_of_own_folder_is_granted(world, drive_config):
    share(drive_config)

    assert world.writes == ["grant_access", "anyone"]


def test_share_folder_refuses_foreign_folder(world, drive_config):
    world.pages = [page(contact(2, FOLDER_URL))]

    handler = share(drive_config)

    assert handler.answer == HELD_BY_2
    assert world.writes == []


def test_unparseable_value_of_another_contact_blocks_nobody(world, drive_config):
    world.pages = [page(contact(2, "see https://["), contact(1, FOLDER_URL))]

    set_access(drive_config)

    assert world.writes == ["grant_access"]


def create(monkeypatch, world, drive_config, existing, config=None, client=None):
    monkeypatch.setattr(
        "drive_audit.http.create_client_folder.get_task_and_assignees",
        lambda client, contact_id: (7, []),
    )
    monkeypatch.setattr(
        "drive_audit.access_service.find_child_folder", lambda *args: existing
    )

    def fake_create_folder(*args):
        world.writes.append("create_folder")
        return {"id": "new"}

    monkeypatch.setattr("drive_audit.access_service.create_folder", fake_create_folder)
    handler = Handler()
    create_client_folder.handle(
        handler,
        {"contact_id": 1, "folder_name": "Client Name"},
        planfix_client=client or PlanfixClient(config or planfix_config()),
        service=object(),
        drive_config=drive_config,
        role="writer",
    )
    return handler


def test_create_refuses_existing_folder_of_another_client(
    monkeypatch, world, drive_config
):
    world.pages = [page(contact(2, FOLDER_URL))]

    handler = create(monkeypatch, world, drive_config, {"id": FOLDER})

    assert handler.answer == HELD_BY_2
    assert world.writes == []


def test_create_reuses_own_existing_folder(monkeypatch, world, drive_config):
    handler = create(monkeypatch, world, drive_config, {"id": FOLDER})

    assert world.writes == ["grant_access"]
    assert handler.responses[0][1]["folder_id"] == FOLDER


def test_create_new_folder_needs_no_holder_lookup(monkeypatch, world, drive_config):
    handler = create(monkeypatch, world, drive_config, None)

    assert world.writes == ["create_folder", "grant_access"]
    assert world.requests == []
    assert handler.responses[0][1]["folder_id"] == "new"


def test_share_folder_names_the_duplicate_contact(world, drive_config):
    world.pages = [page(contact(1, FOLDER_URL), contact(2, FOLDER_URL))]

    handler = share(drive_config, planfix_config(allowed=ALLOWED))

    assert handler.answer.endswith(DUPLICATE_NOTE)


def test_create_names_the_duplicate_contact(monkeypatch, world, drive_config):
    world.pages = [page(contact(1, FOLDER_URL), contact(2, FOLDER_URL))]

    handler = create(
        monkeypatch,
        world,
        drive_config,
        {"id": FOLDER},
        planfix_config(allowed=ALLOWED),
    )

    assert handler.answer.endswith(DUPLICATE_NOTE)


def check(client, drive_config, contact_id=1, folder_id=FOLDER):
    return ensure_client_folder(client, object(), drive_config, folder_id, contact_id)


@pytest.fixture
def clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr("drive_audit.planfix_client.time", lambda: now[0])
    return now


def relink(world, *contacts):
    """Planfix field changed; forget the recorded requests."""
    world.requests.clear()
    world.pages = [page(*contacts)]


def test_own_folder_is_answered_from_cache_until_it_expires(world, drive_config, clock):
    client = PlanfixClient(planfix_config())
    check(client, drive_config)

    relink(world, contact(1, FOLDER_URL))
    clock[0] += 599
    check(client, drive_config)
    assert world.requests == []

    clock[0] += 2
    check(client, drive_config)
    assert world.requests


def test_listed_duplicate_is_answered_from_cache(world, drive_config, clock):
    world.pages = [page(contact(1, FOLDER_URL), contact(2, FOLDER_URL))]
    client = PlanfixClient(planfix_config(allowed=ALLOWED))
    check(client, drive_config)

    world.requests.clear()
    assert check(client, drive_config, contact_id=2) == [1, 2]
    assert world.requests == []


def test_refusal_is_never_given_from_a_stale_list(world, drive_config, clock):
    world.pages = [page(contact(1, FOLDER_URL), contact(2, FOLDER_URL))]
    client = PlanfixClient(planfix_config())
    with pytest.raises(LocalizedError):
        check(client, drive_config)

    relink(world, contact(1, FOLDER_URL))  # the wrong link was removed
    assert check(client, drive_config) == []

    relink(world, contact(1, FOLDER_URL), contact(3, url("third")))
    with pytest.raises(LocalizedError):
        check(client, drive_config, contact_id=3)
    assert [body["offset"] for _, _, body in world.requests] == [0, 2]


def test_folder_new_to_the_contact_is_looked_up_again(world, drive_config, clock):
    client = PlanfixClient(planfix_config())
    check(client, drive_config)

    # not in the cached list at all, then recorded by someone else since
    relink(world, contact(1, FOLDER_URL), contact(2, url("fresh")))
    with pytest.raises(LocalizedError):
        check(client, drive_config, folder_id="fresh")
    assert world.requests

    # held by contact 1 in the cache, requested by contact 4 who just linked it
    relink(world, contact(1, FOLDER_URL))
    with pytest.raises(LocalizedError):
        check(client, drive_config, contact_id=4)
    assert world.requests


def test_failed_holder_lookup_is_not_cached(world, drive_config, clock):
    client = PlanfixClient(planfix_config())
    world.pages = [Response({}, status=500)]
    with pytest.raises(requests.HTTPError):
        check(client, drive_config)

    relink(world, contact(1, FOLDER_URL))
    check(client, drive_config)
    assert world.requests


def test_partly_loaded_list_is_not_kept(world, drive_config, clock):
    client = PlanfixClient(planfix_config())
    world.pages = [page(contact(1, FOLDER_URL)), Response({}, status=500)]
    with pytest.raises(requests.HTTPError):
        check(client, drive_config)

    relink(world, contact(1, FOLDER_URL), contact(2, FOLDER_URL))
    with pytest.raises(LocalizedError):
        check(client, drive_config)


def test_failed_reload_does_not_renew_the_old_list(world, drive_config, clock):
    client = PlanfixClient(planfix_config())
    check(client, drive_config)

    clock[0] += 601
    world.requests.clear()
    world.pages = [Response({}, status=500)]
    with pytest.raises(requests.HTTPError):
        check(client, drive_config)

    relink(world, contact(1, FOLDER_URL), contact(2, FOLDER_URL))
    with pytest.raises(LocalizedError):
        check(client, drive_config)


def aged_client(world, clock, age=601, listed=(1,), **config):
    """A client whose list, holding FOLDER for `listed`, is `age` seconds old."""
    world.pages = [page(*[contact(holder, FOLDER_URL) for holder in listed])]
    client = PlanfixClient(planfix_config(**config))
    client.find_folder_holders(FOLDER, cached_ok=bool)
    clock[0] += age
    relink(world, *[contact(holder, FOLDER_URL) for holder in listed])
    world.cards = {1: card(1, FOLDER_URL)}
    return client


@pytest.mark.parametrize("age, timeout, used", [(601, 120, 10), (86399, 5, 5)])
def test_own_card_confirms_an_old_list(world, drive_config, clock, age, timeout, used):
    client = aged_client(world, clock, age, timeout=timeout)

    assert check(client, drive_config) == []
    assert world.requests == []
    [(card_url, headers, params, card_timeout)] = world.card_reads
    assert card_url == "https://planfix.example.com/rest/contact/1"
    assert headers["Authorization"] == "Bearer list-token"
    assert params == {"fields": "id,823"}
    assert card_timeout == used


@pytest.mark.parametrize(
    "age, config",
    [
        (86401, {}),
        (3601, {"contactListMaxAgeHours": 1}),
        (601, {"contactListMaxAgeHours": 0}),
        (601, {"contactList": {"url": "https://planfix.example.com/x", "token": "t"}}),
    ],
)
def test_full_list_is_read_without_the_card(world, drive_config, clock, age, config):
    client = aged_client(world, clock, age, **config)

    check(client, drive_config)

    assert world.requests
    assert world.card_reads == []


def test_card_without_the_folder_is_decided_on_a_full_list(world, drive_config, clock):
    client = aged_client(world, clock)
    world.cards = {1: card(1, url("other"))}
    relink(world, contact(2, FOLDER_URL))

    with pytest.raises(LocalizedError):
        check(client, drive_config)


@pytest.mark.parametrize("still_there", [True, False])
def test_foreign_holder_of_an_old_list_is_looked_up_again(
    world, drive_config, clock, still_there
):
    client = aged_client(world, clock, listed=(1, 2))
    if not still_there:
        relink(world, contact(1, FOLDER_URL))

    if still_there:
        with pytest.raises(LocalizedError):
            check(client, drive_config)
    else:
        assert check(client, drive_config) == []
    assert world.requests


@pytest.mark.parametrize(
    "answer",
    [
        requests.exceptions.InvalidHeader("Bearer list-token"),
        requests.Timeout(),
        Response(card(1, FOLDER_URL).json(), status=400),
        Response(card(1, FOLDER_URL).json(), status=403),
        Response({**card(1, FOLDER_URL).json(), "result": "fail"}),
        Response(ValueError("not JSON")),
        card(2, FOLDER_URL),
    ],
)
def test_unreadable_card_leaves_the_decision_to_the_full_list(
    world, drive_config, clock, warnings, answer
):
    client = aged_client(world, clock)
    world.cards = {1: answer}

    assert check(client, drive_config) == []
    assert world.requests

    clock[0] += 601
    relink(world, contact(2, FOLDER_URL))
    with pytest.raises(LocalizedError):
        check(client, drive_config)
    assert len(world.card_reads) == 2
    assert "card not read" in warnings[0]
    assert "list-token" not in "".join(warnings)


def test_without_contact_an_old_list_is_not_used(world, clock):
    client = aged_client(world, clock)

    folder_holders(client, FOLDER, None)

    assert world.requests
    assert world.card_reads == []


def test_listed_duplicate_is_confirmed_by_its_card(world, drive_config, clock):
    client = aged_client(world, clock, listed=(1, 2), allowedSharedFolders=ALLOWED)
    world.cards = {2: card(2, FOLDER_URL)}

    assert check(client, drive_config, contact_id=2) == [1, 2]
    assert world.requests == []


def test_created_folder_is_confirmed_by_the_card(
    monkeypatch, world, drive_config, clock
):
    client = aged_client(world, clock, age=0)
    create(monkeypatch, world, drive_config, None, client=client)
    world.cards = {1: card(1, url("new")), 3: card(3, url("new"))}

    assert check(client, drive_config, folder_id="new") == []
    assert world.requests == []
    assert len(world.card_reads) == 1  # the list alone is no longer fresh

    relink(world, contact(1, url("new")), contact(3, url("new")))
    with pytest.raises(LocalizedError):
        check(client, drive_config, contact_id=3, folder_id="new")
    assert world.requests


def test_new_holder_does_not_replace_the_old_ones(world, drive_config, clock):
    client = aged_client(world, clock, listed=(2,))
    client.remember_folder_holder(FOLDER, 1)

    with pytest.raises(LocalizedError):
        check(client, drive_config)
    assert world.requests


def test_created_folder_does_not_renew_the_old_list(world, drive_config, clock):
    client = aged_client(world, clock, age=86401)
    client.remember_folder_holder("new", 5)

    assert check(client, drive_config) == []
    assert world.requests


def test_card_names_a_holder_the_old_list_misses(world, clock):
    client = aged_client(world, clock)
    world.cards = {1: card(1, url("new"))}

    assert folder_holders(client, "new", 1) == ({1}, set())
    assert world.requests == []


def test_list_age_is_counted_from_the_start_of_the_load(monkeypatch, world, clock):
    client = PlanfixClient(planfix_config(contactListMaxAgeHours=0))
    load = client._load_folder_index

    def slow_load():
        clock[0] += 30
        return load()

    monkeypatch.setattr(client, "_load_folder_index", slow_load)
    folder_holders(client, FOLDER, 1)
    clock[0] += 571
    relink(world, contact(1, FOLDER_URL))
    folder_holders(client, FOLDER, 1)

    assert world.requests


def test_card_is_not_enough_before_the_list_is_loaded(world, drive_config, clock):
    client = PlanfixClient(planfix_config())
    client.remember_folder_holder(FOLDER, 1)
    world.cards = {1: card(1, FOLDER_URL)}

    check(client, drive_config)

    assert world.requests
    assert world.card_reads == []


def test_contact_list_max_age_config():
    assert planfix_config().contact_list_max_age_hours == 24
    assert planfix_config(contactListMaxAgeHours=0).contact_list_max_age_hours == 0


@pytest.mark.parametrize("value", [-1, "24", None, True, float("nan")])
def test_bad_contact_list_max_age_is_rejected(value):
    with pytest.raises(ValueError, match="contactListMaxAgeHours"):
        planfix_config(contactListMaxAgeHours=value)


SERVICE_FOLDER = "Это служебная папка, а не папка клиента"


@pytest.mark.parametrize("route", ["set_access", "share", "create"])
def test_denied_folder_is_refused_on_every_route(
    monkeypatch, world, drive_config, route
):
    # Refused even though the requesting contact holds it (world's default).
    config = planfix_config(denied=[FOLDER])

    if route == "create":
        handler = create(monkeypatch, world, drive_config, {"id": FOLDER}, config)
    else:
        handler = {"set_access": set_access, "share": share}[route](
            drive_config, config
        )

    assert handler.answer == SERVICE_FOLDER
    assert world.requests == []
    assert world.writes == []


def test_folder_outside_the_denied_list_is_granted(world, drive_config):
    set_access(drive_config, planfix_config(denied=["serviceFolder"]))

    assert world.writes == ["grant_access"]
    assert world.requests != []


def test_denied_folders_config():
    assert planfix_config().denied_folders == set()
    assert planfix_config(denied=[]).denied_folders == set()
    assert planfix_config(denied=["a", "b"]).denied_folders == {"a", "b"}
    with pytest.raises(ValueError):
        planfix_config(denied="a")


FILE = "file123"
FILE_URL = f"https://docs.google.com/document/d/{FILE}/edit"
NO_CLIENT = translate("ru", "file_folder_without_client")
FILE_OF_2 = "Ссылка ведёт в папку другого клиента (контакты 2)"
SHARED = translate("ru", "share_file_shared", days=90, role="commenter")


@pytest.fixture
def tree(monkeypatch, world):
    """Item id -> parent id. The file sits in a subfolder of the client folder."""
    nodes = {FILE: "sub", "sub": FOLDER, FOLDER: "drive", "other": "drive"}

    def metadata(service, item_id):
        if item_id not in nodes:
            raise HttpError(SimpleNamespace(status=403, reason="Forbidden"), b"no")
        parent = nodes[item_id]
        return {
            "driveId": "drive",
            "name": "Secret name",
            "mimeType": "text/plain" if item_id == FILE else FOLDER_MIME,
            "parents": [parent] if parent else [],
        }

    for module in ("access_service", "http.share_file"):
        monkeypatch.setattr(f"drive_audit.{module}.get_file_metadata", metadata)
    world.permissions, world.permission_reads = [], []

    def permissions(service, file_id):
        world.permission_reads.append(file_id)
        return world.permissions

    monkeypatch.setattr("drive_audit.http.share_file.get_file_permissions", permissions)
    monkeypatch.setattr(
        "drive_audit.http.share_file.create_anyone_permission",
        lambda *args: world.writes.append("anyone"),
    )
    return nodes


@pytest.fixture
def warnings():
    messages = []
    sink = logger.add(messages.append, level="WARNING", format="{message}")
    yield messages
    logger.remove(sink)


def share_one_file(drive_config, config=None, client=None, **payload):
    handler = Handler()
    share_file.handle(
        handler,
        {"document_url": FILE_URL, **payload},
        planfix_client=client or PlanfixClient(config or planfix_config()),
        service=object(),
        drive_config=drive_config,
        share_file_config=ShareFileConfig(days=90, role="commenter"),
    )
    return handler


def assert_refused(world, warnings, handler, answer, key):
    assert handler.answer == answer
    assert "anyone" not in world.writes
    assert world.permission_reads == []
    refusals = [line for line in warnings if key in line]
    assert refusals and FILE_URL in refusals[0]
    assert "Secret name" not in "".join(warnings)


def test_file_in_own_client_folder_is_shared(world, tree, drive_config, warnings):
    handler = share_one_file(drive_config, contact_id=1)

    assert handler.answer == SHARED
    assert world.writes == ["anyone"]
    assert warnings == []


@pytest.mark.parametrize("denied", ["sub", FOLDER])
def test_file_under_a_service_folder_is_refused(
    world, tree, drive_config, warnings, denied
):
    handler = share_one_file(drive_config, planfix_config(denied=[denied]))

    assert_refused(world, warnings, handler, SERVICE_FOLDER, "service_folder")
    assert world.requests == []


@pytest.mark.parametrize(
    "broken",
    [
        {FILE: "drive"},  # the file itself lies in the drive root
        {FILE: None},
        {"sub": None},
        {FOLDER: "sub"},  # a cycle
    ],
)
def test_file_without_a_top_folder_is_refused(
    world, tree, drive_config, warnings, broken
):
    tree.update(broken)

    handler = share_one_file(drive_config, contact_id=1)

    assert_refused(world, warnings, handler, NO_CLIENT, "file_folder_without_client")


@pytest.mark.parametrize("folders, answer", [(30, SHARED), (31, NO_CLIENT)])
def test_depth_limit(world, tree, drive_config, folders, answer):
    chain = [FILE] + [f"level{i}" for i in range(folders - 1)] + [FOLDER, "drive"]
    tree.update(zip(chain, chain[1:]))

    assert share_one_file(drive_config, contact_id=1).answer == answer


def test_unreadable_ancestor_refuses(world, tree, drive_config, warnings):
    del tree["sub"]

    handler = share_one_file(drive_config, contact_id=1)

    answer = translate("ru", "internal_server_error")
    assert_refused(world, warnings, handler, answer, "internal_server_error")


@pytest.mark.parametrize("payload", [{}, {"contact_id": 1}])
def test_folder_nobody_holds_refuses_the_file(
    world, tree, drive_config, warnings, payload
):
    world.pages = [page(contact(2, url("otherFolder")))]

    handler = share_one_file(drive_config, **payload)

    assert_refused(world, warnings, handler, NO_CLIENT, "file_folder_without_client")


@pytest.mark.parametrize("permissions", [[], [{"type": "anyone", "role": "reader"}]])
def test_file_of_another_client_is_refused(
    world, tree, drive_config, warnings, permissions
):
    # An already open file is refused too, and keeps its permission.
    world.permissions = permissions
    world.pages = [page(contact(2, FOLDER_URL))]

    handler = share_one_file(drive_config, contact_id="1")

    assert_refused(world, warnings, handler, FILE_OF_2, "file_of_other_client")


def test_listed_duplicate_may_share_the_file(world, tree, drive_config):
    world.pages = [page(contact(1, FOLDER_URL), contact(2, FOLDER_URL))]

    handler = share_one_file(
        drive_config, planfix_config(allowed=ALLOWED), contact_id=2
    )

    assert handler.answer == SHARED


@pytest.mark.parametrize("payload", [{}, {"contact_id": ""}, {"contact_id": None}])
def test_without_contact_any_holder_is_enough(
    world, tree, drive_config, warnings, payload
):
    world.pages = [page(contact(2, FOLDER_URL))]

    handler = share_one_file(drive_config, **payload)

    assert handler.answer == SHARED
    assert any("without contact_id" in line and FILE_URL in line for line in warnings)


def test_non_numeric_contact_is_refused(world, tree, drive_config, warnings):
    handler = share_one_file(drive_config, contact_id="abc")

    answer = translate("ru", "internal_server_error")
    assert_refused(world, warnings, handler, answer, "internal_server_error")


def test_planfix_failure_refuses_the_file(world, tree, drive_config, warnings):
    world.pages = [Response({}, status=500)]

    handler = share_one_file(drive_config, contact_id=1)

    answer = translate("ru", "internal_server_error")
    assert_refused(world, warnings, handler, answer, "internal_server_error")


@pytest.mark.parametrize("payload", [{}, {"contact_id": 1}])
def test_file_of_a_cached_holder_needs_no_new_load(
    world, tree, drive_config, clock, payload
):
    client = PlanfixClient(planfix_config())
    check(client, drive_config)
    relink(world, contact(1, FOLDER_URL))

    assert share_one_file(drive_config, client=client, **payload).answer == SHARED
    assert world.requests == []


@pytest.mark.parametrize("contact_id, folder", [(3, FOLDER), (None, "fresh")])
def test_stale_list_never_refuses_a_file(
    world, tree, drive_config, clock, contact_id, folder
):
    client = PlanfixClient(planfix_config())
    check(client, drive_config, folder_id="other")  # cached: contact 1 has FOLDER
    tree.update({"sub": folder, folder: "drive"})
    relink(world, contact(3, url(folder)))

    handler = share_one_file(drive_config, client=client, contact_id=contact_id)

    assert handler.answer == SHARED
    assert world.requests


def test_planfix_error_log_has_no_token(monkeypatch, world, tree, drive_config):
    def down(*args, **kwargs):
        raise requests.ConnectionError("down")

    # Real requests frames, the ones holding the Authorization header.
    monkeypatch.setattr("drive_audit.planfix_client.requests.post", REAL_POST)
    monkeypatch.setattr("requests.adapters.HTTPAdapter.send", down)
    messages = []
    # diagnose prints variable values, as the server's file sink does
    sink = logger.add(messages.append, diagnose=True)

    share_one_file(drive_config, contact_id=1)

    logger.remove(sink)
    log = "".join(messages)
    assert "ConnectionError: down" in log
    assert "list-token" not in log


def test_body_that_is_not_an_object_gets_an_answer(drive_config):
    handler = Handler()

    share_file.handle(
        handler,
        ["document_url"],
        planfix_client=object(),
        service=object(),
        drive_config=drive_config,
        share_file_config=ShareFileConfig(days=90, role="commenter"),
    )

    assert handler.answer == translate("ru", "internal_server_error")


# --- /share_file with a link to the folder of one order ---

ORDER = "orderFolder"
FOLDER_SHARED = "Папка открыта по ссылке на комментирование"


@pytest.fixture
def order(monkeypatch, tmp_path, world, tree, drive_config):
    """The order's folder: client folder / sub / orderFolder with one document."""
    tree[ORDER] = "sub"
    world.subfolders, world.created = {}, []
    monkeypatch.setattr(
        "drive_audit.access_service.has_subfolders",
        lambda service, folder_id, drive_id: world.subfolders[(folder_id, drive_id)],
    )
    world.subfolders[(ORDER, "drive")] = False
    monkeypatch.setattr(
        "drive_audit.http.share_file.create_anyone_permission",
        lambda service, file_id, role, expires: world.created.append(
            (file_id, role, expires, shares(tmp_path))
        ),
    )
    drive_config.output_dir = str(tmp_path)
    return tmp_path


def shares(folder):
    path = folder / "shared_folders.csv"
    if not path.exists():
        return []
    with path.open(encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def share_order(drive_config, folder_id=ORDER, enabled=True, config=None, **payload):
    handler = Handler()
    share_file.handle(
        handler,
        {"document_url": url(folder_id) + "?usp=sharing", "contact_id": 1, **payload},
        planfix_client=PlanfixClient(config or planfix_config()),
        service=object(),
        drive_config=drive_config,
        share_file_config=ShareFileConfig(
            days=90, role="commenter", order_folders=enabled
        ),
    )
    return handler


def assert_folder_refused(world, order, handler, answer):
    assert handler.answer == answer
    assert world.created == []
    assert world.permission_reads == []
    assert shares(order) == []


def test_order_folder_is_opened_for_commenting(world, order, drive_config):
    handler = share_order(drive_config)

    assert handler.answer == FOLDER_SHARED
    [(file_id, role, expires, rows_before_grant)] = world.created
    # A folder link cannot expire, whatever share_file.days says.
    assert (file_id, role, expires) == (ORDER, "commenter", None)
    # Written before the grant: no open folder may be missing from the list.
    assert rows_before_grant == shares(order)
    [row] = shares(order)
    assert row["file_id"] == ORDER
    assert row["role"] == "commenter"
    assert row["contact_id"] == "1"
    assert row["shared_at"]


def test_order_folders_are_refused_until_enabled(world, order, drive_config):
    handler = share_order(drive_config, enabled=False)

    answer = translate("ru", "share_file_is_folder")
    assert_folder_refused(world, order, handler, answer)
    assert world.requests == []


@pytest.mark.parametrize(
    "enabled, key",
    [(True, "folder_outside_drive"), (False, "share_file_outside_drive")],
)
def test_order_folder_outside_the_drive_is_refused(
    monkeypatch, world, order, drive_config, enabled, key
):
    monkeypatch.setattr(
        "drive_audit.http.share_file.get_file_metadata",
        lambda *args: {"driveId": None, "parents": ["x"], "mimeType": FOLDER_MIME},
    )

    handler = share_order(drive_config, enabled=enabled)

    assert_folder_refused(world, order, handler, translate("ru", key))


def test_trashed_order_folder_is_refused(monkeypatch, world, order, drive_config):
    # Its subfolders are trashed with it, so the subfolder check cannot see them.
    trashed = {"driveId": "drive", "parents": ["sub"], "mimeType": FOLDER_MIME}
    monkeypatch.setattr(
        "drive_audit.http.share_file.get_file_metadata",
        lambda *args: {**trashed, "trashed": True},
    )

    answer = translate("ru", "folder_not_found")
    assert_folder_refused(world, order, share_order(drive_config), answer)


@pytest.mark.parametrize("contact_id", ["", None])
def test_order_folder_needs_a_contact(world, order, drive_config, contact_id):
    handler = share_order(drive_config, contact_id=contact_id)

    answer = translate("ru", "share_folder_without_contact")
    assert_folder_refused(world, order, handler, answer)


def test_client_folder_itself_is_not_opened(world, order, drive_config):
    handler = share_order(drive_config, folder_id=FOLDER)

    answer = translate("ru", "share_folder_is_client_folder")
    assert_folder_refused(world, order, handler, answer)


def test_drive_root_is_not_opened(world, order, tree, drive_config):
    tree["drive"] = None

    root = "https://drive.google.com/open?id=drive"
    handler = share_order(drive_config, document_url=root)

    assert_folder_refused(world, order, handler, NO_CLIENT)


def test_order_folder_of_another_client_is_refused(world, order, drive_config):
    world.pages = [page(contact(2, FOLDER_URL))]

    assert_folder_refused(world, order, share_order(drive_config), FILE_OF_2)


def test_order_folder_nobody_holds_is_refused(world, order, drive_config):
    world.pages = [page(contact(1, url("otherFolder")))]

    assert_folder_refused(world, order, share_order(drive_config), NO_CLIENT)


@pytest.mark.parametrize("denied", [ORDER, "sub", FOLDER])
def test_order_folder_under_a_service_folder_is_refused(
    world, order, drive_config, denied
):
    handler = share_order(drive_config, config=planfix_config(denied=[denied]))

    assert_folder_refused(world, order, handler, SERVICE_FOLDER)


def test_folder_with_subfolders_is_refused(world, order, drive_config):
    world.subfolders[(ORDER, "drive")] = True

    answer = translate("ru", "share_folder_has_subfolders")
    assert_folder_refused(world, order, share_order(drive_config), answer)


@pytest.mark.parametrize("role", ["commenter", "writer"])
def test_open_order_folder_is_left_as_is(world, order, drive_config, role):
    world.permissions = [{"type": "anyone", "role": role}]

    handler = share_order(drive_config)

    assert handler.answer == f"Папка уже открыта по ссылке с ролью {role}"
    assert world.created == []
    assert shares(order) == []


def test_folder_stays_closed_when_the_list_cannot_be_written(
    world, order, drive_config
):
    drive_config.output_dir = str(order / "missing")

    handler = share_order(drive_config)

    assert handler.answer == translate("ru", "internal_server_error")
    assert world.created == []


def test_list_of_opened_folders_closes_them(monkeypatch, world, order, drive_config):
    share_order(drive_config)
    world.requests.clear()
    share_order(drive_config)
    deleted = []
    monkeypatch.setitem(
        remove_access.__globals__,
        "delete_permission",
        lambda service, file_id, permission_id: deleted.append((file_id, permission_id))
        or "deleted",
    )

    remove_access(object(), drive_config, csv_file=order / "shared_folders.csv")

    assert deleted == [(ORDER, "anyoneWithLink")] * 2


def test_folder_stays_closed_when_subfolders_cannot_be_listed(
    monkeypatch, world, order, drive_config
):
    def fail(*args):
        raise HttpError(SimpleNamespace(status=500, reason="Backend error"), b"no")

    monkeypatch.setattr("drive_audit.access_service.has_subfolders", fail)

    answer = translate("ru", "internal_server_error")
    assert_folder_refused(world, order, share_order(drive_config), answer)


def test_folder_open_for_viewing_is_raised_to_commenting(world, order, drive_config):
    world.permissions = [{"type": "anyone", "role": "reader"}]

    handler = share_order(drive_config)

    assert handler.answer == FOLDER_SHARED
    assert [created[:3] for created in world.created] == [(ORDER, "commenter", None)]
    assert [row["role"] for row in shares(order)] == ["commenter"]


# --- the folder of translations may hold subfolders ---

MEMBER = {"type": "user", "permissionDetails": [{"inherited": True}]}
DIRECT = {"type": "user", "permissionDetails": [{"inherited": False}]}
LINK = {"type": "anyone", "role": "reader"}
COMMENT_LINK = {"type": "anyone", "role": "commenter"}


@pytest.fixture
def translations(monkeypatch, world, order, drive_config):
    """Folders with subfolders, by name; `grants` are those of each folder."""
    nodes = {
        FOLDER: ("Client", "drive"),
        "tr": ("Переводы", FOLDER),
        "tr555": ("555", "tr"),
        "notes": ("Черновики", "tr"),
        "articles": ("Научные статьи", FOLDER),
        "nested": ("Переводы", "articles"),
        "nested555": ("555", "nested"),
        "year": ("2026", FOLDER),
    }

    def metadata(service, item_id):
        name, parent = nodes[item_id]
        return {
            "driveId": "drive",
            "name": name,
            "mimeType": FOLDER_MIME,
            "parents": [parent],
        }

    grants = {"tr": [MEMBER]}
    for module in ("access_service", "http.share_file"):
        monkeypatch.setattr(f"drive_audit.{module}.get_file_metadata", metadata)
    monkeypatch.setattr(
        "drive_audit.access_service.get_file_permissions",
        lambda service, file_id: grants.get(file_id, [MEMBER]),
    )
    monkeypatch.setattr(
        "drive_audit.http.share_file.get_file_permissions", lambda *args: []
    )
    for node in nodes:
        world.subfolders[(node, "drive")] = True
    return grants


@pytest.mark.parametrize("folder_id", ["tr", "tr555"])
@pytest.mark.parametrize("grants", [[MEMBER], [MEMBER, LINK], [MEMBER, COMMENT_LINK]])
def test_translation_folder_with_subfolders_is_opened(
    world, translations, drive_config, folder_id, grants
):
    translations["tr"] = grants

    handler = share_order(drive_config, folder_id=folder_id)

    assert handler.answer == FOLDER_SHARED
    assert [created[:2] for created in world.created] == [(folder_id, "commenter")]


@pytest.mark.parametrize(
    "folder_id", ["articles", "notes", "nested", "nested555", "year"]
)
def test_other_folder_with_subfolders_is_refused(
    world, order, translations, drive_config, folder_id
):
    handler = share_order(drive_config, folder_id=folder_id)

    answer = translate("ru", "share_folder_has_subfolders")
    assert_folder_refused(world, order, handler, answer)


@pytest.mark.parametrize("folder_id", ["tr", "tr555"])
@pytest.mark.parametrize(
    "grants",
    [
        [MEMBER, DIRECT],
        [MEMBER, {"type": "anyone", "role": "writer"}],
        [{"type": "user"}],
        [],  # the permission list failed
    ],
)
def test_renamed_folder_is_not_taken_for_translations(
    world, order, translations, drive_config, folder_id, grants
):
    # Whoever may rename another first-level folder holds a grant on it.
    translations["tr"] = grants

    handler = share_order(drive_config, folder_id=folder_id)

    answer = translate("ru", "share_folder_has_subfolders")
    assert_folder_refused(world, order, handler, answer)


def test_translation_folder_of_another_client_is_refused(
    world, order, translations, drive_config
):
    world.pages = [page(contact(2, FOLDER_URL))]

    handler = share_order(drive_config, folder_id="tr555")

    assert_folder_refused(world, order, handler, FILE_OF_2)
