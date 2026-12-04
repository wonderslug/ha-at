"""The at/* websocket commands."""

from datetime import UTC, datetime
from typing import Any

from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_mock_service
from pytest_homeassistant_custom_component.typing import WebSocketGenerator

from custom_components.at.core.manager import JobManager
from custom_components.at.core.models import IntentSpec, JobKind, JobStatus, Via
from homeassistant.auth.models import User
from homeassistant.components.homeassistant.exposed_entities import async_expose_entity
from homeassistant.const import ATTR_FRIENDLY_NAME
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from tests.assist import ASSISTANT, Assist  # noqa: TID251  (plain module; see tests/assist.py)
from tests.test_services import ACTION, make_job  # noqa: TID251

pytestmark = [
    pytest.mark.real_dependencies,
    pytest.mark.filterwarnings("ignore::aiohttp.web_exceptions.NotAppKeyWarning"),
]

RAW_ACTION = [{"action": "light.turn_on", "target": {"entity_id": "light.porch"}, "data": {"brightness": "{{ 5 }}"}}]
DUE = datetime(2026, 11, 19, 10, 0, tzinfo=UTC)

type Client = Any


@pytest.fixture
async def manager(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    assist: Assist,
    entity_registry: er.EntityRegistry,
    config_entry: MockConfigEntry,
) -> JobManager:
    """Freeze now at 22:22 Chicago, expose a porch light, and load the integration."""
    await hass.config.async_set_time_zone("America/Chicago")
    freezer.move_to("2026-11-18 04:22:00+00:00")
    entry = entity_registry.async_get_or_create(
        "light", "test", "porch", suggested_object_id="porch", original_name="Porch Light"
    )
    hass.states.async_set(entry.entity_id, "off", {ATTR_FRIENDLY_NAME: "Porch Light"})
    async_expose_entity(hass, ASSISTANT, entry.entity_id, True)
    async_mock_service(hass, "light", "turn_on")
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    return config_entry.runtime_data.manager


@pytest.fixture
async def admin_client(hass: HomeAssistant, manager: JobManager, hass_ws_client: WebSocketGenerator) -> Client:
    """A websocket client for an administrator."""
    return await hass_ws_client(hass)


@pytest.fixture
async def user_client(
    hass: HomeAssistant, manager: JobManager, hass_ws_client: WebSocketGenerator, hass_read_only_user: User
) -> Client:
    """A websocket client for a non-administrator."""
    from pytest_homeassistant_custom_component.common import MockUser  # noqa: PLC0415

    assert isinstance(hass_read_only_user, MockUser)
    token = await hass.auth.async_create_refresh_token(hass_read_only_user, "https://example.com")
    access = hass.auth.async_create_access_token(token)
    return await hass_ws_client(hass, access)


async def send(client: Client, command: str, **fields: Any) -> dict[str, Any]:
    await client.send_json_auto_id({"type": f"at/{command}", **fields})
    return await client.receive_json()


async def test_subscribe_snapshot_then_changes(hass: HomeAssistant, manager: JobManager, admin_client: Client) -> None:
    """Subscribing sends the snapshot, then one event per change."""
    pending = make_job(DUE)
    await manager.async_add(pending)
    await admin_client.send_json_auto_id({"type": "at/subscribe"})
    result = await admin_client.receive_json()
    assert result["success"]
    snapshot = (await admin_client.receive_json())["event"]["snapshot"]
    assert [j["id"] for j in snapshot["pending"]] == [pending.id]
    assert snapshot["history"] == []
    assert snapshot["running"] == []

    await manager.async_cancel_many([pending.id], "test")
    event = (await admin_client.receive_json())["event"]
    assert event["change"]["kind"] == "updated"
    assert event["change"]["job"]["id"] == pending.id
    assert event["change"]["job"]["status"] == "cancelled"


async def test_subscribe_unsubscribes_on_unsubscribe(
    hass: HomeAssistant, manager: JobManager, admin_client: Client
) -> None:
    """Unsubscribing removes the manager subscription."""
    before = manager.subscriber_count
    await admin_client.send_json_auto_id({"type": "at/subscribe"})
    sub_id = (await admin_client.receive_json())["id"]
    await admin_client.receive_json()
    assert manager.subscriber_count == before + 1
    await admin_client.send_json_auto_id({"type": "unsubscribe_events", "subscription": sub_id})
    assert (await admin_client.receive_json())["success"]
    assert manager.subscriber_count == before


async def test_subscribe_dropped_on_close(hass: HomeAssistant, manager: JobManager, admin_client: Client) -> None:
    """Closing the connection drops the manager subscription."""
    before = manager.subscriber_count
    await admin_client.send_json_auto_id({"type": "at/subscribe"})
    await admin_client.receive_json()
    await admin_client.receive_json()
    assert manager.subscriber_count == before + 1
    await admin_client.close()
    await hass.async_block_till_done()
    assert manager.subscriber_count == before


async def test_subscribe_stopped_on_unload_then_resubscribe(
    hass: HomeAssistant, manager: JobManager, config_entry: MockConfigEntry, admin_client: Client
) -> None:
    """Unloading sends {stopped: true}; after a reload the client can subscribe again."""
    await admin_client.send_json_auto_id({"type": "at/subscribe"})
    await admin_client.receive_json()
    await admin_client.receive_json()
    assert await hass.config_entries.async_unload(config_entry.entry_id)
    await hass.async_block_till_done()
    assert (await admin_client.receive_json())["event"] == {"stopped": True}
    assert manager.subscriber_count == 0

    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    new_manager = config_entry.runtime_data.manager
    baseline = new_manager.subscriber_count
    await admin_client.send_json_auto_id({"type": "at/subscribe"})
    assert (await admin_client.receive_json())["success"]
    assert "snapshot" in (await admin_client.receive_json())["event"]
    assert new_manager.subscriber_count == baseline + 1


async def test_past_due_invalid(hass: HomeAssistant, manager: JobManager, admin_client: Client) -> None:
    """A due time in the past is invalid for schedule and reschedule."""
    response = await send(admin_client, "schedule", action=ACTION, due="2026-11-17T10:00:00+00:00")
    assert response["error"]["code"] == "invalid"
    job = await manager.async_add(make_job(DUE))
    response = await send(admin_client, "reschedule", job_id=job.id, due="2026-11-17T10:00:00+00:00")
    assert response["error"]["code"] == "invalid"
    assert len(manager.pending()) == 1


async def test_parse_preview_no_job(hass: HomeAssistant, manager: JobManager, admin_client: Client) -> None:
    """Parsing previews a command and stores nothing."""
    response = await send(admin_client, "parse", text="turn on the porch light at 11 pm")
    assert response["success"]
    assert response["result"] == {"ok": True, "summary": "Turn on Porch Light", "due": "2026-11-18T05:00:00+00:00"}
    assert not manager.pending()


async def test_parse_refusal_message(hass: HomeAssistant, manager: JobManager, admin_client: Client) -> None:
    """A refusal is a normal result with ok false."""
    response = await send(admin_client, "parse", text="turn on the porch light at gibberish")
    assert response["success"]
    assert response["result"]["ok"] is False
    assert response["result"]["message"]


async def test_schedule_text(hass: HomeAssistant, manager: JobManager, admin_client: Client) -> None:
    """Text is scheduled as a panel job."""
    response = await send(admin_client, "schedule", text="turn on the porch light at 11 pm")
    assert response["success"]
    job = response["result"]["job"]
    assert job["summary"] == "Turn on Porch Light"
    assert job["source"]["via"] == "panel"
    assert manager.get(job["id"]).status is JobStatus.PENDING


async def test_schedule_text_refused(hass: HomeAssistant, manager: JobManager, admin_client: Client) -> None:
    """A refused command is a refused error."""
    response = await send(admin_client, "schedule", text="turn on the porch light at gibberish")
    assert not response["success"]
    assert response["error"]["code"] == "refused"
    assert not manager.pending()


async def test_schedule_picked_action_non_admin_ok(
    hass: HomeAssistant, manager: JobManager, user_client: Client
) -> None:
    """A non-admin may schedule an action that passes the allowlist."""
    response = await send(user_client, "schedule", action=ACTION, delay_seconds=3600)
    assert response["success"], response
    job = response["result"]["job"]
    assert job["raw_action"] is False
    assert job["kind"] == str(JobKind.ACTION)
    assert job["due"] == "2026-11-18T05:22:00+00:00"
    assert job["source"]["via"] == str(Via.PANEL)


async def test_schedule_raw_action_non_admin_unauthorized(
    hass: HomeAssistant, manager: JobManager, user_client: Client
) -> None:
    """A non-admin may not schedule an action outside the allowlist."""
    response = await send(user_client, "schedule", action=RAW_ACTION, delay_seconds=60)
    assert not response["success"]
    assert response["error"]["code"] == "unauthorized"
    assert not manager.pending()


@pytest.mark.parametrize(
    "action",
    [
        RAW_ACTION,
        [{"action": "{{ 'light.turn_on' }}", "target": {"entity_id": "light.porch"}}],
        [{"action": "light.turn_on", "target": {"entity_id": "light.porch"}, "data": {"{{ 'brightness' }}": 5}}],
    ],
)
async def test_schedule_template_non_admin_says_why(
    hass: HomeAssistant, manager: JobManager, user_client: Client, action: list[dict[str, Any]]
) -> None:
    """A non-admin's template anywhere is refused as unauthorized, with the reason, and nothing is queued."""
    response = await send(user_client, "schedule", action=action, delay_seconds=60)
    assert not response["success"]
    assert response["error"]["code"] == "unauthorized"
    assert response["error"]["message"] == "Templates are only available to administrators"
    assert not manager.pending()


async def test_schedule_raw_action_admin_ok_sets_raw_flag(
    hass: HomeAssistant, manager: JobManager, admin_client: Client
) -> None:
    """An admin's off-allowlist action is saved with raw_action set."""
    response = await send(admin_client, "schedule", action=RAW_ACTION, due="2026-11-19T10:00:00+00:00")
    assert response["success"], response
    assert response["result"]["job"]["raw_action"] is True
    assert response["result"]["job"]["due"] == "2026-11-19T10:00:00+00:00"


async def test_schedule_single_action_admin_sets_raw_flag(
    hass: HomeAssistant, manager: JobManager, admin_client: Client
) -> None:
    """A job an administrator schedules is admin-only even when its action is plain."""
    action = [{"action": "light.turn_on", "target": {"entity_id": "light.a"}}]
    response = await send(admin_client, "schedule", action=action, delay_seconds=60)
    assert response["success"], response
    assert manager.get(response["result"]["job"]["id"]).raw_action is True


async def test_schedule_any_single_action_non_admin_ok(
    hass: HomeAssistant, manager: JobManager, user_client: Client
) -> None:
    """A non-admin may schedule any single literal action."""
    action = [{"action": "climate.set_temperature", "target": {"entity_id": "climate.a"}, "data": {"temperature": 21}}]
    response = await send(user_client, "schedule", action=action, delay_seconds=60)
    assert response["success"], response
    assert manager.get(response["result"]["job"]["id"]).raw_action is False


async def test_schedule_two_steps_non_admin_unauthorized(
    hass: HomeAssistant, manager: JobManager, user_client: Client
) -> None:
    """A non-admin may not schedule more than one step."""
    action = [
        {"action": "light.turn_on", "target": {"entity_id": "light.a"}},
        {"action": "light.turn_off", "target": {"entity_id": "light.a"}},
    ]
    response = await send(user_client, "schedule", action=action, delay_seconds=60)
    assert response["error"]["code"] == "unauthorized"
    assert not manager.pending()


async def test_schedule_malformed_action_invalid_for_admin(
    hass: HomeAssistant, manager: JobManager, admin_client: Client
) -> None:
    """An admin's action that is not a valid script sequence is rejected at creation."""
    response = await send(admin_client, "schedule", action=[{"delay": "not a time"}], delay_seconds=60)
    assert not response["success"]
    assert response["error"]["code"] == "invalid"
    assert not manager.pending()


async def test_schedule_malformed_action_invalid_for_non_admin(
    hass: HomeAssistant, manager: JobManager, user_client: Client
) -> None:
    """A non-admin's malformed action is invalid, not unauthorized."""
    response = await send(user_client, "schedule", action=[{"delay": "not a time"}], delay_seconds=60)
    assert not response["success"]
    assert response["error"]["code"] == "invalid"
    assert not manager.pending()


async def test_schedule_misshapen_picked_action_non_admin_invalid(
    hass: HomeAssistant, manager: JobManager, user_client: Client
) -> None:
    """A non-admin's picked action with a bad shape is invalid, not unauthorized."""
    action = [{"action": "script.turn_on", "target": {"entity_id": "script.bedtime"}, "data": "x"}]
    response = await send(user_client, "schedule", action=action, delay_seconds=60)
    assert not response["success"]
    assert response["error"]["code"] == "invalid"
    assert response["error"]["message"] == "script.turn_on data must be a mapping"
    assert not manager.pending()


async def test_schedule_invalid_combination(hass: HomeAssistant, manager: JobManager, admin_client: Client) -> None:
    """An action without a time is invalid."""
    response = await send(admin_client, "schedule", action=ACTION)
    assert not response["success"]
    assert response["error"]["code"] == "invalid"


async def test_cancel_any_users_job(
    hass: HomeAssistant, manager: JobManager, user_client: Client, hass_read_only_user: User
) -> None:
    """A job created by someone else can be cancelled by a non-admin, who is recorded."""
    job = await manager.async_add(make_job(DUE))
    response = await send(user_client, "cancel", job_ids=[job.id])
    assert response["success"]
    assert response["result"] == {"cancelled": [job.id]}
    assert manager.get(job.id).result.cancelled_user_id == hass_read_only_user.id


async def test_cancel_raw_action_non_admin_unauthorized(
    hass: HomeAssistant, manager: JobManager, user_client: Client
) -> None:
    """A non-admin can't cancel a raw action, and one among several refuses the whole request."""
    raw = await manager.async_add(make_job(DUE, raw_action=True))
    picked = await manager.async_add(make_job(DUE))
    response = await send(user_client, "cancel", job_ids=[picked.id, raw.id])
    assert response["error"]["code"] == "unauthorized"
    assert len(manager.pending()) == 2


async def test_cancel_finished_raw_action_non_admin_unauthorized(
    hass: HomeAssistant, manager: JobManager, user_client: Client
) -> None:
    """A non-admin is refused for a raw action before its status is checked."""
    job = await manager.async_add(make_job(DUE, raw_action=True))
    await manager.async_cancel(job.id, "voice")
    response = await send(user_client, "cancel", job_ids=[job.id])
    assert response["error"]["code"] == "unauthorized"


async def test_cancel_raw_action_admin(hass: HomeAssistant, manager: JobManager, admin_client: Client) -> None:
    """An administrator can cancel a raw action."""
    job = await manager.async_add(make_job(DUE, raw_action=True))
    response = await send(admin_client, "cancel", job_ids=[job.id])
    assert response["result"] == {"cancelled": [job.id]}


async def test_cancel_errors(hass: HomeAssistant, manager: JobManager, admin_client: Client) -> None:
    """Unknown and finished jobs get stable error codes."""
    response = await send(admin_client, "cancel", job_ids=["nope"])
    assert response["error"]["code"] == "not_found"
    job = await manager.async_add(make_job(DUE))
    await manager.async_cancel_many([job.id], "test")
    response = await send(admin_client, "cancel", job_ids=[job.id])
    assert response["error"]["code"] == "not_pending"


async def test_run_now_raw_action_non_admin_unauthorized(
    hass: HomeAssistant, manager: JobManager, user_client: Client
) -> None:
    """A non-admin can't run a raw action."""
    job = await manager.async_add(make_job(DUE, raw_action=True))
    response = await send(user_client, "run_now", job_id=job.id)
    assert response["error"]["code"] == "unauthorized"
    assert manager.get(job.id).status is JobStatus.PENDING


async def test_run_now_finished_raw_action_non_admin_unauthorized(
    hass: HomeAssistant, manager: JobManager, user_client: Client
) -> None:
    """A non-admin is refused for a raw action before its status is checked."""
    job = await manager.async_add(make_job(DUE, raw_action=True))
    await manager.async_cancel(job.id, "voice")
    response = await send(user_client, "run_now", job_id=job.id)
    assert response["error"]["code"] == "unauthorized"


async def test_run_now_picked_action(hass: HomeAssistant, manager: JobManager, user_client: Client) -> None:
    """A non-admin can run an allowlisted job now."""
    job = await manager.async_add(make_job(DUE))
    response = await send(user_client, "run_now", job_id=job.id)
    assert response["success"], response
    assert response["result"]["job"]["id"] == job.id


async def test_reschedule_copy(
    hass: HomeAssistant, manager: JobManager, user_client: Client, hass_read_only_user: User
) -> None:
    """Rescheduling queues a new copy, created through the panel by the user who asked."""
    job = await manager.async_add(make_job(DUE))
    job.source.user_id = "someone-else"
    response = await send(user_client, "reschedule", job_id=job.id, due="2026-11-20T10:00:00+00:00")
    assert response["success"], response
    copy = response["result"]["job"]
    assert copy["id"] != job.id
    assert copy["due"] == "2026-11-20T10:00:00+00:00"
    assert copy["source"]["via"] == "reschedule"
    assert copy["source"]["user_id"] == hass_read_only_user.id
    assert manager.get(job.id).source.user_id == "someone-else"
    assert len(manager.pending()) == 2


async def test_reschedule_by_admin_flags_copy(
    hass: HomeAssistant, manager: JobManager, admin_client: Client, hass_admin_user: User
) -> None:
    """An administrator rescheduling a plain job makes the copy admin-only, run as the administrator."""
    job = await manager.async_add(make_job(DUE))
    response = await send(admin_client, "reschedule", job_id=job.id, due="2026-11-20T10:00:00+00:00")
    assert response["success"], response
    copy = manager.get(response["result"]["job"]["id"])
    assert copy.raw_action is True
    assert copy.source.user_id == hass_admin_user.id
    assert manager.get(job.id).raw_action is False


async def test_reschedule_intent_job_by_admin_not_flagged(
    hass: HomeAssistant, manager: JobManager, admin_client: Client
) -> None:
    """An administrator rescheduling an intent job leaves the flag off."""
    intent_job = make_job(DUE)
    intent_job.kind = JobKind.INTENT
    intent_job.action = None
    intent_job.intent = IntentSpec(type="HassTurnOn", slots={}, language="en")
    job = await manager.async_add(intent_job)
    response = await send(admin_client, "reschedule", job_id=job.id, due="2026-11-20T10:00:00+00:00")
    assert response["success"], response
    assert manager.get(response["result"]["job"]["id"]).raw_action is False


async def test_reschedule_non_admin_keeps_flag(hass: HomeAssistant, manager: JobManager, user_client: Client) -> None:
    """A non-admin's copy of a plain job stays plain."""
    job = await manager.async_add(make_job(DUE))
    response = await send(user_client, "reschedule", job_id=job.id, due="2026-11-20T10:00:00+00:00")
    assert response["success"], response
    assert manager.get(response["result"]["job"]["id"]).raw_action is False


async def test_reschedule_raw_action_non_admin_unauthorized(
    hass: HomeAssistant, manager: JobManager, user_client: Client
) -> None:
    """A non-admin can't copy a raw action."""
    job = await manager.async_add(make_job(DUE, raw_action=True))
    response = await send(user_client, "reschedule", job_id=job.id, due="2026-11-20T10:00:00+00:00")
    assert response["error"]["code"] == "unauthorized"
    assert len(manager.pending()) == 1


async def test_clear_history(hass: HomeAssistant, manager: JobManager, admin_client: Client) -> None:
    """An administrator can clear the history."""
    job = await manager.async_add(make_job(DUE))
    await manager.async_cancel_many([job.id], "test")
    response = await send(admin_client, "clear_history")
    assert response["result"] == {"removed": 1}


async def test_clear_history_non_admin_unauthorized(
    hass: HomeAssistant, manager: JobManager, user_client: Client
) -> None:
    """A non-admin can't clear the history, and nothing is removed."""
    job = await manager.async_add(make_job(DUE))
    await manager.async_cancel_many([job.id], "test")
    response = await send(user_client, "clear_history")
    assert response["error"]["code"] == "unauthorized"
    assert len(manager.history()) == 1


@pytest.mark.parametrize(
    ("config_entry", "expected"), [({}, False), ({"panel_admin_only": True}, True)], indirect=["config_entry"]
)
async def test_info_flags(
    hass: HomeAssistant,
    manager: JobManager,
    admin_client: Client,
    user_client: Client,
    expected: bool,
) -> None:
    """Info reports the caller's admin flag and the entry options."""
    assert (await send(admin_client, "info"))["result"] == {
        "is_admin": True,
        "panel_admin_only": expected,
        "language_supported": True,
    }
    assert (await send(user_client, "info"))["result"]["is_admin"] is False


async def test_not_loaded(hass: HomeAssistant, hass_ws_client: WebSocketGenerator) -> None:
    """Without a loaded entry every command says not_loaded."""
    from custom_components.at import async_setup  # noqa: PLC0415

    await async_setup(hass, {})
    client = await hass_ws_client(hass)
    response = await send(client, "info")
    assert response["error"]["code"] == "not_loaded"


async def test_schedule_naive_due_in_spring_forward_gap(
    hass: HomeAssistant, manager: JobManager, admin_client: Client
) -> None:
    """A naive due time inside the DST gap moves to the first valid minute after it."""
    response = await send(admin_client, "schedule", action=ACTION, due="2027-03-14T02:30")
    assert response["success"], response
    assert response["result"]["job"]["due"] == "2027-03-14T08:00:00+00:00"
