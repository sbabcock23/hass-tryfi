"""The TryFi client against the fake cloud: one test per upstream failure.

Each reproduces a report on sbabcock23/hass-tryfi that traced back to the
library rather than the integration, or a finding from review.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from traceback import format_exception

import aiohttp
import pytest
from fakes import BASE_ID, MODULE_ID, PET_ID, FakeCloud, FakeResponse, FakeSession

from custom_components.tryfi.client import (
    Collar,
    TryFiAuthError,
    TryFiClient,
    TryFiCommandError,
    TryFiConnectionError,
    TryFiError,
)
from custom_components.tryfi.client import client as client_module
from custom_components.tryfi.client.models import CompletedWalk

COLLARLESS = {"id": "pet-nano", "name": "Whiskers", "device": None}


def _client(cloud: FakeCloud, password: str | None = None) -> TryFiClient:
    return TryFiClient(
        FakeSession(cloud),  # type: ignore[arg-type]
        "someone@example.com",
        cloud.password if password is None else password,
    )


async def _signed_in(cloud: FakeCloud) -> TryFiClient:
    client = _client(cloud)
    await client.async_login()
    await client.async_refresh()
    return client


# ---------------------------------------------------------------- signing in
async def test_a_good_sign_in_reads_the_whole_account(cloud: FakeCloud) -> None:
    client = await _signed_in(cloud)
    assert client.user_id == "user-0001"
    assert [pet.pet_id for pet in client.pets] == [PET_ID]
    assert [base.name for base in client.bases] == ["Kitchen Base"]
    # Only what the integration uses: no separate query for the user's
    # profile, which pytryfi made and nothing read.
    assert cloud.requests == [
        "login",
        "households",
        "location",
        "stats",
        "rest",
    ]


async def test_signing_in_starts_from_a_clean_cookie_jar(cloud: FakeCloud) -> None:
    client = _client(cloud)
    await client.async_login()
    await client.async_login()
    assert cloud.sessions[0].cookie_jar.cleared == 2


@pytest.mark.parametrize(
    ("mode", "password", "error"),
    [
        ("ok", "wrong", TryFiAuthError),
        # TryFi's 200 with an error body, pytryfi's TryFiLoginError path.
        ("reject_body", None, TryFiAuthError),
        ("reject_401", None, TryFiAuthError),
        ("unreachable", None, TryFiConnectionError),
        ("timeout", None, TryFiConnectionError),
        ("error_500", None, TryFiConnectionError),
    ],
)
async def test_a_failed_sign_in_says_why(
    cloud: FakeCloud, mode: str, password: str | None, error: type[Exception]
) -> None:
    cloud.login_mode = mode
    with pytest.raises(error):
        await _client(cloud, password).async_login()


async def test_a_sign_in_answer_that_is_not_json(cloud: FakeCloud) -> None:
    original = cloud.login

    def garbage(data: dict[str, str]):  # type: ignore[no-untyped-def]
        response = original(data)
        response._body = ValueError("not json")
        return response

    cloud.login = garbage  # type: ignore[method-assign]
    with pytest.raises(TryFiConnectionError):
        await _client(cloud).async_login()


@pytest.mark.parametrize("body", [[], {}, {"userId": None}])
async def test_a_sign_in_answer_without_a_user(cloud: FakeCloud, body: object) -> None:
    original = cloud.login

    def odd(data: dict[str, str]):  # type: ignore[no-untyped-def]
        response = original(data)
        response._body = body
        return response

    cloud.login = odd  # type: ignore[method-assign]
    with pytest.raises(TryFiConnectionError):
        await _client(cloud).async_login()


# ----------------------------------------------------------------- reading
@pytest.mark.parametrize(
    "extra",
    [COLLARLESS, {"id": "pet-shared", "name": "Owl"}],
)
async def test_a_pet_without_a_collar_does_not_hide_the_others(
    cloud: FakeCloud, extra: dict[str, object]
) -> None:
    # #61, #62, #67, #87, #96, #99, #102: "only the bases show up". Upstream
    # compared the device with the string "None" while TryFi sends null.
    cloud.extra_pets = [extra]
    client = await _signed_in(cloud)
    assert [pet.pet_id for pet in client.pets] == [PET_ID]
    # Listed, so not taken for a pet that left the account.
    assert client.listed_pet_ids == {PET_ID, extra["id"]}


async def test_a_pet_that_cannot_be_read_does_not_hide_the_others(
    cloud: FakeCloud,
) -> None:
    # A device with no id is no collar; a pet with no id cannot be read at all.
    cloud.extra_pets = [
        {"id": "pet-odd", "name": "Odd", "device": {"moduleId": "m"}},
        {"name": "Nameless", "device": {"id": "d"}},
    ]
    client = await _signed_in(cloud)
    assert [pet.pet_id for pet in client.pets] == [PET_ID]


@pytest.mark.parametrize(
    "overrides",
    [
        {"weight": None},
        {"breed": None, "photos": None, "name": None},
        {"breed": "not an object", "photos": {"first": None}},
    ],
)
async def test_optional_profile_fields_cannot_hide_a_pet(
    cloud: FakeCloud, overrides: dict[str, object]
) -> None:
    cloud.pet_overrides = overrides
    client = await _signed_in(cloud)
    assert len(client.pets) == 1


@pytest.mark.parametrize(
    "missing",
    [
        "operationParams",
        "ledColor",
        "info",
        "availableLedColors",
        "lastConnectionState",
    ],
)
async def test_a_collar_reporting_less_still_reads(
    cloud: FakeCloud, missing: str
) -> None:
    # #69 `_ledOn`, #100 `_mode`: the first missing field left every later
    # attribute undefined.
    cloud.device_missing = {missing}
    collar = (await _signed_in(cloud)).pets[0].collar
    assert collar.module_id == MODULE_ID
    if missing == "info":
        assert collar.battery_percent is None
    else:
        assert collar.battery_percent == 87


async def test_a_partial_answer_keeps_what_it_leaves_out(cloud: FakeCloud) -> None:
    collar = (await _signed_in(cloud)).pets[0].collar
    collar.update({"moduleId": MODULE_ID})
    assert collar.battery_percent == 87
    assert collar.mode == "NORMAL"


def test_led_state_follows_its_off_time() -> None:
    collar = Collar("device")
    assert collar.led_on is None
    collar.led_enabled = True
    # TryFi still reports an LED it has switched off itself as enabled.
    collar.led_off_at = datetime.now(UTC) - timedelta(minutes=1)
    assert collar.led_on is False
    collar.led_off_at = datetime.now(UTC) + timedelta(minutes=1)
    assert collar.led_on is True
    collar.led_off_at = None
    assert collar.led_on is False
    collar.led_enabled = False
    assert collar.led_on is False
    assert collar.is_lost is None


async def test_a_base_missing_fields_still_loads(cloud: FakeCloud) -> None:
    # #93: a base without infoLastUpdated failed the whole sensor platform.
    cloud.base_missing = {"infoLastUpdated", "position", "name", "networkName"}
    base = (await _signed_in(cloud)).bases[0]
    assert base.base_id == BASE_ID
    assert base.name == BASE_ID
    assert base.latitude is None


async def test_a_base_without_an_id_is_skipped(
    cloud: FakeCloud, caplog: pytest.LogCaptureFixture
) -> None:
    cloud.base_missing = {"baseId"}
    client = await _signed_in(cloud)
    assert client.bases == []
    assert client.listed_base_ids == set()


async def test_resting_somewhere_unsaved(cloud: FakeCloud) -> None:
    cloud.location_mode = "rest_unsaved_place"
    pet = (await _signed_in(cloud)).pets[0]
    assert pet.latitude == pytest.approx(10.001)
    assert pet.place_name is None
    assert pet.activity_start is not None


async def test_a_walk_reads_its_latest_position(cloud: FakeCloud) -> None:
    cloud.location_mode = "walk"
    pet = (await _signed_in(cloud)).pets[0]
    assert pet.activity_type == "OngoingWalk"
    assert pet.latitude == pytest.approx(10.101)
    assert pet.place_name is None


async def test_a_walk_with_no_positions_yet_uses_its_path(cloud: FakeCloud) -> None:
    cloud.location_mode = "walk_no_positions"
    pet = (await _signed_in(cloud)).pets[0]
    assert pet.latitude == pytest.approx(10.101)
    assert pet.position_timestamp == datetime(2026, 11, 10, 7, 32, tzinfo=UTC)
    assert pet.position_timestamp_source == "last_report"


async def test_an_undated_fix_has_no_timestamp(cloud: FakeCloud) -> None:
    cloud.location_mode = "walk"
    original = cloud.location

    def location():
        activity = original()
        activity["positions"][-1]["date"] = "invalid"
        activity["lastReportTimestamp"] = "2026-11-10T07:32:00"
        return activity

    cloud.location = location
    pet = (await _signed_in(cloud)).pets[0]
    assert pet.latitude == pytest.approx(10.101)
    assert pet.position_timestamp is None
    assert pet.position_timestamp_source is None


async def test_no_fix_yet_is_no_position(cloud: FakeCloud) -> None:
    cloud.has_location = False
    pet = (await _signed_in(cloud)).pets[0]
    assert pet.activity_type == "OngoingRest"
    assert pet.latitude is None


async def test_a_failed_location_keeps_the_last_one(cloud: FakeCloud) -> None:
    client = await _signed_in(cloud)
    cloud.location_fails = True
    cloud.daily_steps = 9999
    await client.async_refresh()
    pet = client.pets[0]
    assert pet.latitude == pytest.approx(10.001)
    assert pet.place_name == "Home"
    assert pet.position_timestamp == datetime(2026, 11, 10, 7, 18, tzinfo=UTC)
    assert pet.position_timestamp_source == "last_report"
    # Only the failed group is carried over; the rest is fresh.
    assert pet.steps["daily"] == 9999


async def test_a_partial_location_answer_keeps_its_fresh_fix(
    cloud: FakeCloud,
) -> None:
    # An error on place.address alone froze the tracker at the old fix
    # (review of #125); master published the new one.
    client = await _signed_in(cloud)
    cloud.here = {"latitude": 11.5, "longitude": 21.5}
    cloud.location_partial = "address"
    await client.async_refresh()
    pet = client.pets[0]
    assert pet.latitude == pytest.approx(11.5)
    assert pet.longitude == pytest.approx(21.5)
    assert pet.place_name == "Home"
    assert pet.place_address is None
    assert pet.position_timestamp == datetime(2026, 11, 10, 7, 18, tzinfo=UTC)


async def test_a_partial_location_answer_without_a_fix_keeps_the_last(
    cloud: FakeCloud,
) -> None:
    client = await _signed_in(cloud)
    cloud.location_partial = "position"
    cloud.location_mode = "rest_unsaved_place"
    await client.async_refresh()
    pet = client.pets[0]
    # The old fix and the time it was taken, together.
    assert pet.latitude == pytest.approx(10.001)
    assert pet.longitude == pytest.approx(20.002)
    assert pet.position_timestamp == datetime(2026, 11, 10, 7, 18, tzinfo=UTC)
    assert pet.position_timestamp_source == "last_report"
    # The rest of the answer is still taken.
    assert pet.place_name is None


async def test_a_partial_location_answer_on_a_new_pet_has_no_fix(
    cloud: FakeCloud,
) -> None:
    cloud.location_partial = "position"
    pet = (await _signed_in(cloud)).pets[0]
    assert pet.latitude is None
    assert pet.position_timestamp is None


async def test_a_failed_group_on_a_new_pet_is_simply_absent(cloud: FakeCloud) -> None:
    cloud.location_fails = True
    pet = (await _signed_in(cloud)).pets[0]
    assert pet.latitude is None
    assert pet.steps["daily"] == 4321


async def test_a_refresh_does_not_wait_for_walk_history(cloud: FakeCloud) -> None:
    # In series inside the refresh, one slow feed held back every pet's
    # location and steps (review of #125).
    client = await _signed_in(cloud)
    assert "walk_history" not in cloud.requests
    await client.async_refresh()
    assert "walk_history" not in cloud.requests


async def test_walk_history_is_throttled_and_isolated(
    cloud: FakeCloud, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 0
    monkeypatch.setattr(client_module, "monotonic", lambda: now)
    cloud.walk_history_fails = True
    client = await _signed_in(cloud)
    await client.async_refresh_walk_history()
    pet = client.pets[0]
    assert pet.last_walk is None
    assert pet.walk_history_status == "unavailable"
    cloud.walk_history_fails = False
    cloud.walk_activities = [
        {"__typename": "Walk", "end": "2026-11-10T03:40:00-05:00", "distance": 780},
        {"__typename": "Walk", "end": "2026-11-10T07:50:00Z"},
        {"__typename": "Walk", "end": None},
        {"__typename": "Travel", "end": "2026-11-10T09:00:00Z"},
    ]
    now += 899
    await client.async_refresh()
    await client.async_refresh_walk_history()
    assert cloud.requests.count("walk_history") == 1
    now += 1
    await client.async_refresh()
    await client.async_refresh_walk_history()
    assert cloud.requests.count("walk_history") == 2
    walk = client.pets[0].last_walk
    assert walk is not None
    assert walk.ended_at == datetime(2026, 11, 10, 8, 40, tzinfo=UTC)
    assert walk.distance_m == 780
    assert client.pets[0].walk_history_status == "current"

    # A refresh carries the walk over to the pet it builds.
    cloud.daily_steps += 10
    await client.async_refresh()
    pet = client.pets[0]
    assert pet.last_walk == walk
    assert pet.walk_history_status == "current"
    assert pet.steps["daily"] == cloud.daily_steps

    now += 900
    cloud.walk_history_fails = True
    await client.async_refresh_walk_history()
    assert client.pets[0].last_walk == walk
    assert client.pets[0].walk_history_status == "retained"

    now += 900
    cloud.walk_history_fails = False
    cloud.walk_activities = []
    await client.async_refresh_walk_history()
    assert client.pets[0].last_walk == walk
    assert client.pets[0].walk_history_status == "retained"


async def test_walk_history_lands_on_the_pet_a_refresh_replaced(
    cloud: FakeCloud,
) -> None:
    client = await _signed_in(cloud)
    cloud.walk_activities = [{"__typename": "Walk", "end": "2026-11-10T07:50:00Z"}]
    original = cloud.query

    def query(text: str) -> FakeResponse:
        if "activityFeed" in text:
            # A refresh finishing while the feed is answered.
            client.pets = [replace(client.pets[0])]
        return original(text)

    cloud.query = query  # type: ignore[method-assign]
    stale = client.pets[0]
    await client.async_refresh_walk_history()
    assert client.pets[0] is not stale
    assert client.pets[0].last_walk is not None
    assert stale.last_walk is None


async def test_a_refresh_keeps_a_walk_read_while_it_ran(cloud: FakeCloud) -> None:
    # Copied from the pets as they were when the refresh started, the first
    # pet's walk was put back to the old one when the history read landed
    # while the second pet was still being read (review of #127).
    cloud.extra_pets = [{"id": "pet-0002", "name": "Pepper", "device": cloud.device()}]
    client = await _signed_in(cloud)
    walk = CompletedWalk(None, datetime(2026, 11, 10, 7, 50, tzinfo=UTC), None)
    original = cloud.query
    locations = 0

    def query(text: str) -> FakeResponse:
        nonlocal locations
        if "ongoingActivity" in text:
            locations += 1
            if locations == 2:  # The second pet's location.
                pet = client.get_pet(PET_ID)
                assert pet is not None
                pet.last_walk = walk
                pet.walk_history_status = "current"
        return original(text)

    cloud.query = query  # type: ignore[method-assign]
    await client.async_refresh()
    pet = client.get_pet(PET_ID)
    assert pet is not None
    assert pet.last_walk == walk
    assert pet.walk_history_status == "current"


async def test_walk_history_says_whether_anything_changed(
    cloud: FakeCloud, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 0
    monkeypatch.setattr(client_module, "monotonic", lambda: now)
    cloud.walk_activities = [{"__typename": "Walk", "end": "2026-11-10T07:50:00Z"}]
    client = await _signed_in(cloud)
    assert await client.async_refresh_walk_history()
    # Not due: nothing read, nothing changed.
    assert not await client.async_refresh_walk_history()
    now += 900
    # Read again, the same walk.
    assert not await client.async_refresh_walk_history()
    assert cloud.requests.count("walk_history") == 2


@pytest.mark.parametrize("fails", [False, True])
async def test_walk_history_for_a_pet_gone_meanwhile_is_dropped(
    cloud: FakeCloud, fails: bool
) -> None:
    client = await _signed_in(cloud)
    cloud.walk_history_fails = fails
    original = cloud.query

    def query(text: str) -> FakeResponse:
        if "activityFeed" in text:
            client.pets = []  # A refresh that no longer lists the pet.
        return original(text)

    cloud.query = query  # type: ignore[method-assign]
    await client.async_refresh_walk_history()
    assert client.pets == []


async def test_rest_missing_is_unknown_and_zero_totals_are_zero(
    cloud: FakeCloud,
) -> None:
    # A false 0 for a missing summary made total_increasing count a reset.
    cloud.has_rest_stats = False
    pet = (await _signed_in(cloud)).pets[0]
    assert pet.sleep_s == {"daily": None, "weekly": None, "monthly": None}
    original = cloud.rest

    def zero_daily():  # type: ignore[no-untyped-def]
        body = original()
        body["dailyStat"]["restSummary"]["sleepSecondsTotal"] = 0
        return body

    cloud.has_rest_stats = True
    cloud.rest = zero_daily  # type: ignore[method-assign]
    client = await _signed_in(cloud)
    assert client.pets[0].sleep_s["daily"] == 0
    assert client.pets[0].nap_s["weekly"] == 20000


async def test_an_infinite_number_costs_only_its_own_group(cloud: FakeCloud) -> None:
    # JSON can carry Infinity, which int() refuses with OverflowError rather
    # than ValueError. Like any other malformed field, it must cost only its
    # own group, not the whole refresh (review of 28b06df).
    client = await _signed_in(cloud)
    original = cloud.rest

    def infinite_sleep():  # type: ignore[no-untyped-def]
        body = original()
        body["dailyStat"]["restSummary"]["sleepSecondsTotal"] = float("inf")
        return body

    cloud.rest = infinite_sleep  # type: ignore[method-assign]
    cloud.battery = float("inf")  # type: ignore[assignment]
    cloud.daily_steps = 5555
    await client.async_refresh()
    pet = client.pets[0]
    assert pet.steps["daily"] == 5555
    assert pet.sleep_s["daily"] == 30000
    assert pet.collar.battery_percent is None


async def test_a_failed_account_fetch_raises_and_keeps_the_last_data(
    cloud: FakeCloud,
) -> None:
    # #56, #91: upstream swallowed this and the data silently went stale.
    client = await _signed_in(cloud)
    cloud.graphql_down = True
    with pytest.raises(TryFiConnectionError, match="HTTP request failed"):
        await client.async_refresh()
    assert [pet.pet_id for pet in client.pets] == [PET_ID]


async def test_a_graphql_error_omits_the_response_message(cloud: FakeCloud) -> None:
    client = await _signed_in(cloud)
    message = "synthetic private account detail"
    cloud.query = lambda text: FakeResponse(200, {"errors": [{"message": message}]})
    with pytest.raises(TryFiError, match="error for the data request") as error:
        await client.async_refresh()
    assert message not in "".join(format_exception(error.value))


async def test_transport_error_hides_request_details_in_tracebacks(
    cloud: FakeCloud,
) -> None:
    client = await _signed_in(cloud)
    private_value = "synthetic-credential"

    def query(text: str) -> FakeResponse:
        raise aiohttp.InvalidURL(f"https://example.com/?credential={private_value}")

    cloud.query = query
    with pytest.raises(TryFiConnectionError, match="HTTP request failed") as error:
        await client.async_refresh()
    assert private_value not in "".join(format_exception(error.value))


async def test_invalid_pet_readings_do_not_log_payloads_or_ids(
    cloud: FakeCloud, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="custom_components.tryfi")
    private_value = "synthetic-private-payload"
    cloud.battery = private_value
    cloud.daily_steps = private_value
    await _signed_in(cloud)

    assert "TryFi activity readings could not be refreshed" in caplog.text
    assert private_value not in caplog.text
    assert PET_ID not in caplog.text
    assert cloud.device()["id"] not in caplog.text


@pytest.mark.parametrize("body", [[], {"data": None}, {"data": []}])
async def test_an_answer_that_is_not_graphql_raises(
    cloud: FakeCloud, body: object
) -> None:
    client = await _signed_in(cloud)
    cloud.query = lambda text: FakeResponse(200, body)  # type: ignore[method-assign]
    with pytest.raises(TryFiError):
        await client.async_refresh()


async def test_an_expired_session_is_an_auth_error(cloud: FakeCloud) -> None:
    client = await _signed_in(cloud)
    cloud.query = lambda text: FakeResponse(401, {})  # type: ignore[method-assign]
    with pytest.raises(TryFiAuthError):
        await client.async_refresh()


async def test_one_households_query_per_refresh(cloud: FakeCloud) -> None:
    client = await _signed_in(cloud)
    cloud.requests.clear()
    await client.async_refresh()
    assert cloud.requests.count("households") == 1


@pytest.mark.parametrize(
    ("typename", "base", "person", "signal"),
    [
        ("ConnectedToBase", BASE_ID, None, None),
        ("ConnectedToUser", None, "Sam", None),
        ("ConnectedToCellular", None, None, 70),
        ("ConnectedToWifi", None, None, None),
        ("UnknownConnectivity", None, None, None),
    ],
)
async def test_connection_detail(
    cloud: FakeCloud,
    typename: str,
    base: str | None,
    person: str | None,
    signal: int | None,
) -> None:
    cloud.connection = typename
    collar = (await _signed_in(cloud)).pets[0].collar
    assert collar.connection_type == typename
    assert collar.connected_base_id == base
    assert collar.connected_person == person
    assert collar.signal_strength == signal


async def test_a_pet_that_left_is_not_an_error(
    cloud: FakeCloud, caplog: pytest.LogCaptureFixture
) -> None:
    client = await _signed_in(cloud)
    assert client.get_pet("gone") is None
    assert client.get_base("gone") is None
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


# ---------------------------------------------------------------- changing
async def test_commands_send_what_upstream_sent(cloud: FakeCloud) -> None:
    client = await _signed_in(cloud)
    pet = client.pets[0]
    await client.async_set_led(pet, True)
    await client.async_set_led_color(pet, 3)
    await client.async_set_lost_mode(pet, True)
    await client.async_set_lost_mode(pet, False)
    assert cloud.mutations == [
        {"input": {"moduleId": MODULE_ID, "ledEnabled": True}},
        {"moduleId": MODULE_ID, "ledColorCode": 3},
        {"input": {"moduleId": MODULE_ID, "mode": "LOST_DOG"}},
        {"input": {"moduleId": MODULE_ID, "mode": "NORMAL"}},
    ]
    # Each answer's collar state was taken.
    assert pet.collar.led_on is True
    assert pet.collar.led_color_hex == "#0000FF"
    assert pet.collar.is_lost is False


async def test_a_refused_command_raises(cloud: FakeCloud) -> None:
    client = await _signed_in(cloud)
    cloud.mutations_rejected = True
    with pytest.raises(TryFiCommandError, match="refused the collar change") as error:
        await client.async_set_lost_mode(client.pets[0], True)
    assert "Not allowed" not in "".join(format_exception(error.value))
    assert client.pets[0].collar.is_lost is False


async def test_an_unreachable_command_raises(cloud: FakeCloud) -> None:
    client = await _signed_in(cloud)
    cloud.mutations_fail = True
    with pytest.raises(TryFiConnectionError):
        await client.async_set_led(client.pets[0], True)


async def test_an_empty_answer_changes_nothing_yet(cloud: FakeCloud) -> None:
    client = await _signed_in(cloud)
    cloud.mutations_answer_empty = True
    await client.async_set_led(client.pets[0], True)
    assert client.pets[0].collar.led_on is False


async def test_a_command_to_a_collar_without_a_module(cloud: FakeCloud) -> None:
    cloud.device_missing = {"moduleId"}
    client = await _signed_in(cloud)
    with pytest.raises(TryFiCommandError):
        await client.async_set_led(client.pets[0], True)
    assert cloud.mutations == []


async def test_detaching_lets_go_of_the_session(cloud: FakeCloud) -> None:
    client = await _signed_in(cloud)
    client.detach()
    assert cloud.sessions[0].detached


@pytest.mark.parametrize("pet_id", [None, "", "  ", True, [], {}])
def test_a_pet_needs_a_usable_id(pet_id: object) -> None:
    from custom_components.tryfi.client import Pet

    with pytest.raises(TypeError):
        Pet.from_profile({"id": pet_id, "device": {"id": "device"}})


@pytest.mark.parametrize(("raw", "expected"), [(42, "42"), ("pet-1", "pet-1")])
def test_ids_are_compared_as_text(raw: object, expected: str) -> None:
    from custom_components.tryfi.client import Pet

    assert Pet.from_profile({"id": raw, "device": {"id": raw}}).pet_id == expected
