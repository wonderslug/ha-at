"""The at.* service actions."""

from datetime import UTC, datetime, timedelta
from typing import Any

from freezegun.api import FrozenDateTimeFactory
import probatio
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed, async_mock_service

from custom_components.at.const import DOMAIN, STORAGE_KEY
from custom_components.at.core.manager import JobManager
from custom_components.at.core.models import Job, JobKind, JobStatus, Result, Source, Targets, Via, new_job_id
from homeassistant.auth.models import User
from homeassistant.components.homeassistant.exposed_entities import async_expose_entity
from homeassistant.const import ATTR_FRIENDLY_NAME
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import ServiceValidationError, Unauthorized
from homeassistant.helpers import entity_registry as er
from tests.assist import ASSISTANT, Assist  # noqa: TID251  (plain module; see tests/assist.py)

pytestmark = [
    pytest.mark.real_dependencies,
    pytest.mark.filterwarnings("ignore::aiohttp.web_exceptions.NotAppKeyWarning"),
]

ACTION = [{"action": "light.turn_on", "target": {"entity_id": "light.porch"}}]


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


async def call(hass: HomeAssistant, service: str, data: dict, user: User | None = None):
    return await hass.services.async_call(
        DOMAIN,
        service,
        data,
        blocking=True,
        return_response=service != "run_now",
        context=Context(user_id=user.id if user else None),
    )


def make_job(due: datetime, *, status: JobStatus = JobStatus.PENDING, raw_action: bool = False, via: Via = Via.VOICE):
    return Job(
        id=new_job_id(),
        kind=JobKind.ACTION,
        status=status,
        due=due,
        created_at=due,
        finished_at=None if status is JobStatus.PENDING else due,
        summary="Turn on Porch Light",
        original_text=None,
        intent=None,
        action=ACTION,
        raw_action=raw_action,
        targets=Targets(),
        source=Source(via=via),
        result=Result(),
    )


async def test_schedule_command_with_when(hass: HomeAssistant, manager: JobManager) -> None:
    """A command with a `when` phrase becomes a service-sourced intent job."""
    response = await call(hass, "schedule", {"command": "turn on the porch light", "when": "at 11 pm"})
    assert response["summary"] == "Turn on Porch Light"
    assert response["due"] == "2026-11-18T05:00:00+00:00"
    job = manager.get(response["job_id"])
    assert job.kind is JobKind.INTENT
    assert job.source.via is Via.SERVICE


async def test_schedule_command_name_overrides_summary(hass: HomeAssistant, manager: JobManager) -> None:
    """`name` replaces the generated summary."""
    response = await call(
        hass, "schedule", {"command": "turn on the porch light", "delay": {"minutes": 5}, "name": "Porch"}
    )
    assert response["summary"] == "Porch"
    assert manager.get(response["job_id"]).summary == "Porch"
    assert response["due"] == "2026-11-18T04:27:00+00:00"


@pytest.mark.parametrize(
    "data",
    [
        {"command": "turn on the porch light", "delay": {"minutes": 5}},
        {"action": ACTION, "delay": {"hours": 1}},
    ],
)
async def test_schedule_records_calling_automation(
    hass: HomeAssistant, manager: JobManager, hass_admin_user: User, data: dict
) -> None:
    """A call made from an automation's run records that automation."""
    run = Context(user_id=hass_admin_user.id)
    hass.states.async_set("automation.bedtime", "on", context=run)
    response = await hass.services.async_call(
        DOMAIN, "schedule", data, blocking=True, return_response=True, context=run
    )
    assert manager.get(response["job_id"]).source.origin == "automation.bedtime"


async def test_schedule_from_script_called_by_automation_records_script(
    hass: HomeAssistant, manager: JobManager
) -> None:
    """A script started by an automation is the closer origin."""
    run = Context()
    hass.states.async_set("automation.bedtime", "on", context=run)
    hass.states.async_set("script.tidy_up", "on", context=run)
    response = await hass.services.async_call(
        DOMAIN,
        "schedule",
        {"command": "turn on the porch light", "delay": {"minutes": 5}},
        blocking=True,
        return_response=True,
        context=run,
    )
    assert manager.get(response["job_id"]).source.origin == "script.tidy_up"


async def test_schedule_without_automation_has_no_origin(hass: HomeAssistant, manager: JobManager) -> None:
    """A call from outside any automation or script records no origin."""
    response = await call(hass, "schedule", {"command": "turn on the porch light", "delay": {"minutes": 5}})
    assert manager.get(response["job_id"]).source.origin is None


async def test_schedule_command_refused(hass: HomeAssistant, manager: JobManager) -> None:
    """A command that can't be scheduled raises a validation error carrying the speech."""
    with pytest.raises(ServiceValidationError, match="Sorry"):
        await call(hass, "schedule", {"command": "turn on the porch light", "when": "gibberish"})
    assert not manager.pending()


async def test_schedule_action_with_delay(hass: HomeAssistant, manager: JobManager) -> None:
    """A raw action with a delay is stored as a raw_action job."""
    response = await call(hass, "schedule", {"action": ACTION, "delay": {"hours": 1}})
    assert response["due"] == "2026-11-18T05:22:00+00:00"
    assert response["summary"] == "Turn on Porch Light"
    job = manager.get(response["job_id"])
    assert job.kind is JobKind.ACTION
    assert job.raw_action is True
    assert job.targets.entity_ids == ["light.porch"]
    assert job.source.via is Via.SERVICE


async def test_schedule_action_with_at_and_name(hass: HomeAssistant, manager: JobManager) -> None:
    """`at` is taken as given and `name` is the summary."""
    response = await call(
        hass, "schedule", {"action": ACTION, "at": "2026-11-19T10:00:00+00:00", "name": "Morning light"}
    )
    assert response["due"] == "2026-11-19T10:00:00+00:00"
    assert response["summary"] == "Morning light"


async def test_schedule_action_with_when(hass: HomeAssistant, manager: JobManager) -> None:
    """`when` is parsed in the Home Assistant time zone."""
    response = await call(hass, "schedule", {"action": ACTION, "when": "at 11 pm"})
    assert response["due"] == "2026-11-18T05:00:00+00:00"


async def test_schedule_action_bad_when(hass: HomeAssistant, manager: JobManager) -> None:
    """An unparsable `when` is a validation error."""
    with pytest.raises(ServiceValidationError):
        await call(hass, "schedule", {"action": ACTION, "when": "someday"})


@pytest.mark.parametrize(
    "data",
    [
        {"command": "x", "action": ACTION, "delay": {"minutes": 1}},
        {"command": "turn on the porch light"},
        {"command": "x", "at": "2026-11-19T10:00:00+00:00", "delay": {"minutes": 1}},
        {"action": ACTION, "delay": {"minutes": 1}, "when": "in 5 minutes"},
        {"action": ACTION},
        {},
    ],
)
async def test_schedule_requires_exactly_one_time_field(hass: HomeAssistant, manager: JobManager, data: dict) -> None:
    """Both-or-neither of the exclusive field groups fails validation."""
    with pytest.raises(probatio.Invalid):
        await call(hass, "schedule", data)


async def test_schedule_raw_action_non_admin_unauthorized(
    hass: HomeAssistant, manager: JobManager, hass_read_only_user: User
) -> None:
    """A non-admin user can't schedule a raw action."""
    with pytest.raises(Unauthorized):
        await call(hass, "schedule", {"action": [*ACTION, *ACTION], "delay": {"minutes": 1}}, hass_read_only_user)
    assert not manager.pending()


async def test_schedule_single_action_non_admin_ok(
    hass: HomeAssistant, manager: JobManager, hass_read_only_user: User
) -> None:
    """Any user can schedule one literal action, stored as a checked job."""
    response = await call(hass, "schedule", {"action": ACTION, "delay": {"minutes": 1}}, hass_read_only_user)
    assert manager.get(response["job_id"]).raw_action is False


async def test_schedule_single_action_admin_sets_raw_flag(
    hass: HomeAssistant, manager: JobManager, hass_admin_user: User
) -> None:
    """An administrator's action is stored as a raw action."""
    response = await call(hass, "schedule", {"action": ACTION, "delay": {"minutes": 1}}, hass_admin_user)
    assert manager.get(response["job_id"]).raw_action is True


async def test_schedule_action_unknown_user_unauthorized(hass: HomeAssistant, manager: JobManager) -> None:
    """A user id that no longer resolves to a user is refused, not treated as an automation."""
    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN,
            "schedule",
            {"action": ACTION, "delay": {"minutes": 1}},
            blocking=True,
            return_response=True,
            context=Context(user_id="gone"),
        )
    assert not manager.pending()


async def test_schedule_two_steps_non_admin_unauthorized(
    hass: HomeAssistant, manager: JobManager, hass_read_only_user: User
) -> None:
    """Several steps need an administrator."""
    with pytest.raises(Unauthorized):
        await call(hass, "schedule", {"action": [*ACTION, *ACTION], "delay": {"minutes": 1}}, hass_read_only_user)
    assert not manager.pending()


@pytest.mark.parametrize(
    "action",
    [
        [{"action": "light.turn_on", "target": {"entity_id": "light.porch"}, "data": {"brightness": "{{ 5 }}"}}],
        [{"action": "{{ 'light.turn_on' }}", "target": {"entity_id": "light.porch"}}],
        [{"action": "light.turn_on", "target": {"entity_id": "light.porch"}, "data": {"{{ 'brightness' }}": 5}}],
    ],
)
async def test_schedule_template_non_admin_unauthorized(
    hass: HomeAssistant, manager: JobManager, hass_read_only_user: User, action: list[dict[str, Any]]
) -> None:
    """A template anywhere needs an administrator, and the refusal says so."""
    with pytest.raises(Unauthorized, match="^Templates are only available to administrators$"):
        await call(hass, "schedule", {"action": action, "delay": {"minutes": 1}}, hass_read_only_user)
    assert not manager.pending()


async def test_schedule_misshapen_action_non_admin_invalid(
    hass: HomeAssistant, manager: JobManager, hass_read_only_user: User
) -> None:
    """A shape the picker never produces is reported to a non-admin as a validation error."""
    action = [{"action": "light.turn_on", "target": {}}]
    with pytest.raises(ServiceValidationError):
        await call(hass, "schedule", {"action": action, "delay": {"minutes": 1}}, hass_read_only_user)
    assert not manager.pending()


async def test_schedule_device_action_for_missing_device_invalid(hass: HomeAssistant, manager: JobManager) -> None:
    """A device action is checked by its platform when scheduled, so one for a missing device is refused."""
    action = [{"device_id": "gone", "domain": "light", "entity_id": "light.porch", "type": "turn_on"}]
    with pytest.raises(ServiceValidationError, match="Unknown device 'gone'"):
        await call(hass, "schedule", {"action": action, "delay": {"minutes": 1}})
    assert not manager.pending()


async def test_schedule_raw_action_admin_ok(hass: HomeAssistant, manager: JobManager, hass_admin_user: User) -> None:
    """An admin can."""
    response = await call(hass, "schedule", {"action": ACTION, "delay": {"minutes": 1}}, hass_admin_user)
    assert manager.get(response["job_id"]).source.user_id == hass_admin_user.id


async def test_schedule_raw_action_from_automation_context_ok(hass: HomeAssistant, manager: JobManager) -> None:
    """A call with no user (an automation) is allowed."""
    response = await call(hass, "schedule", {"action": ACTION, "delay": {"minutes": 1}})
    assert manager.get(response["job_id"]).raw_action is True


async def test_schedule_without_entry(hass: HomeAssistant) -> None:
    """With no entry loaded the action explains why instead of failing obscurely."""
    from custom_components.at.service_actions import async_setup_services  # noqa: PLC0415

    async_setup_services(hass)
    with pytest.raises(ServiceValidationError):
        await call(hass, "clear_history", {})


async def test_list_response(hass: HomeAssistant, manager: JobManager) -> None:
    """Pending and history come back as job dicts, filtered by status and range."""
    now = datetime(2026, 11, 18, 4, 22, tzinfo=UTC)
    soon = await manager.async_add(make_job(now + timedelta(hours=1)))
    later = await manager.async_add(make_job(now + timedelta(days=2)))
    done = await manager.async_add(make_job(now + timedelta(hours=2)))
    await manager.async_cancel(done.id, "voice")

    response = await call(hass, "list", {})
    assert [j["id"] for j in response["pending"]] == [soon.id, later.id]
    assert [j["id"] for j in response["history"]] == [done.id]
    assert response["pending"][0]["due"] == "2026-11-18T05:22:00+00:00"

    response = await call(hass, "list", {"status": ["cancelled"]})
    assert response["pending"] == []
    assert [j["id"] for j in response["history"]] == [done.id]

    response = await call(hass, "list", {"end": "2026-11-19T00:00:00+00:00"})
    assert [j["id"] for j in response["pending"]] == [soon.id]


async def test_cancel_by_id_and_all(hass: HomeAssistant, manager: JobManager, hass_admin_user: User) -> None:
    """Cancel by one id or a list, then `all` takes service-created jobs too."""
    now = datetime(2026, 11, 18, 4, 22, tzinfo=UTC)
    one = await manager.async_add(make_job(now + timedelta(hours=1)))
    two = await manager.async_add(make_job(now + timedelta(hours=2)))
    three = await manager.async_add(make_job(now + timedelta(hours=3), via=Via.SERVICE))
    four = await manager.async_add(make_job(now + timedelta(hours=4)))

    assert await call(hass, "cancel", {"job_id": one.id}, user=hass_admin_user) == {
        "cancelled": [one.id],
        "skipped": [],
    }
    assert manager.get(one.id).result.cancelled_user_id == hass_admin_user.id
    assert await call(hass, "cancel", {"job_id": [two.id]}) == {"cancelled": [two.id], "skipped": []}
    response = await call(hass, "cancel", {"all": True})
    assert sorted(response["cancelled"]) == sorted([three.id, four.id])
    assert response["skipped"] == []
    assert not manager.pending()


async def test_cancel_raw_action_non_admin_unauthorized(
    hass: HomeAssistant, manager: JobManager, hass_read_only_user: User
) -> None:
    """A non-admin can't cancel a raw action by id, and one among several cancels nothing."""
    now = datetime(2026, 11, 18, 4, 22, tzinfo=UTC)
    raw = await manager.async_add(make_job(now + timedelta(hours=1), raw_action=True))
    picked = await manager.async_add(make_job(now + timedelta(hours=2)))
    with pytest.raises(Unauthorized):
        await call(hass, "cancel", {"job_id": [picked.id, raw.id]}, hass_read_only_user)
    assert len(manager.pending()) == 2


async def test_cancel_raw_action_admin_and_automation(
    hass: HomeAssistant, manager: JobManager, hass_admin_user: User
) -> None:
    """An administrator, and a call with no user, can cancel a raw action."""
    now = datetime(2026, 11, 18, 4, 22, tzinfo=UTC)
    one = await manager.async_add(make_job(now + timedelta(hours=1), raw_action=True))
    two = await manager.async_add(make_job(now + timedelta(hours=2), raw_action=True))
    assert (await call(hass, "cancel", {"job_id": one.id}, hass_admin_user))["cancelled"] == [one.id]
    assert (await call(hass, "cancel", {"job_id": two.id}))["cancelled"] == [two.id]


async def test_cancel_all_non_admin_skips_raw_actions(
    hass: HomeAssistant, manager: JobManager, hass_read_only_user: User
) -> None:
    """A non-admin's `all` cancels what it may and reports the raw actions it left."""
    now = datetime(2026, 11, 18, 4, 22, tzinfo=UTC)
    raw = await manager.async_add(make_job(now + timedelta(hours=1), raw_action=True))
    picked = await manager.async_add(make_job(now + timedelta(hours=2)))
    response = await call(hass, "cancel", {"all": True}, hass_read_only_user)
    assert response == {"cancelled": [picked.id], "skipped": [raw.id]}
    assert [job.id for job in manager.pending()] == [raw.id]


async def test_cancel_requires_one_selector(hass: HomeAssistant, manager: JobManager) -> None:
    """Neither or both of job_id and all is invalid."""
    with pytest.raises(probatio.Invalid):
        await call(hass, "cancel", {})
    with pytest.raises(probatio.Invalid):
        await call(hass, "cancel", {"job_id": "abc", "all": True})


async def test_run_now(hass: HomeAssistant, manager: JobManager) -> None:
    """run_now launches a pending job."""
    job = await manager.async_add(make_job(datetime(2026, 11, 19, tzinfo=UTC)))
    await call(hass, "run_now", {"job_id": job.id})
    await hass.async_block_till_done()
    assert manager.get(job.id).status is not JobStatus.PENDING


async def test_run_now_raw_action_non_admin_unauthorized(
    hass: HomeAssistant, manager: JobManager, hass_read_only_user: User
) -> None:
    """A non-admin can't run a raw action early."""
    job = await manager.async_add(make_job(datetime(2026, 11, 19, tzinfo=UTC), raw_action=True))
    with pytest.raises(Unauthorized):
        await call(hass, "run_now", {"job_id": job.id}, hass_read_only_user)
    assert manager.get(job.id).status is JobStatus.PENDING


async def test_run_now_finished_raw_action_non_admin_unauthorized(
    hass: HomeAssistant, manager: JobManager, hass_read_only_user: User
) -> None:
    """A non-admin is refused for a raw action before learning whether it is still pending."""
    job = await manager.async_add(make_job(datetime(2026, 11, 19, tzinfo=UTC), raw_action=True))
    await manager.async_cancel(job.id, "voice")
    with pytest.raises(Unauthorized):
        await call(hass, "run_now", {"job_id": job.id}, hass_read_only_user)


async def test_clear_history(hass: HomeAssistant, manager: JobManager) -> None:
    """clear_history removes finished jobs and reports how many."""
    now = datetime(2026, 11, 18, 4, 22, tzinfo=UTC)
    job = await manager.async_add(make_job(now + timedelta(hours=1)))
    await manager.async_cancel(job.id, "voice")
    assert await call(hass, "clear_history", {}) == {"removed": 1}
    assert manager.history() == []


async def test_clear_history_non_admin_unauthorized(
    hass: HomeAssistant, manager: JobManager, hass_read_only_user: User, hass_admin_user: User
) -> None:
    """A non-admin can't clear the history; an administrator can."""
    job = await manager.async_add(make_job(datetime(2026, 11, 18, 5, 22, tzinfo=UTC)))
    await manager.async_cancel(job.id, "voice")
    with pytest.raises(Unauthorized):
        await call(hass, "clear_history", {}, hass_read_only_user)
    assert len(manager.history()) == 1
    assert await call(hass, "clear_history", {}, hass_admin_user) == {"removed": 1}


@pytest.mark.parametrize("service", ["cancel", "run_now"])
async def test_unknown_job_is_translated(hass: HomeAssistant, manager: JobManager, service: str) -> None:
    """An unknown id is a translated validation error."""
    with pytest.raises(ServiceValidationError) as err:
        await call(hass, service, {"job_id": "nope"})
    assert err.value.translation_key == "job_not_found"
    assert err.value.translation_placeholders == {"job_id": "nope"}


@pytest.mark.parametrize("service", ["cancel", "run_now"])
async def test_finished_job_is_translated(hass: HomeAssistant, manager: JobManager, service: str) -> None:
    """A job that is no longer pending is a translated validation error."""
    job = await manager.async_add(make_job(datetime(2026, 11, 19, tzinfo=UTC)))
    await manager.async_cancel(job.id, "voice")
    with pytest.raises(ServiceValidationError) as err:
        await call(hass, service, {"job_id": job.id})
    assert err.value.translation_key == "job_not_pending"


TEMPLATED_ACTION = [
    {"action": "light.turn_on", "target": {"entity_id": "light.porch"}, "data": {"color_name": "{{ 'red' }}"}},
    {"delay": {"seconds": 1}},
]


async def test_schedule_templated_action_persists_and_runs(
    hass: HomeAssistant,
    manager: JobManager,
    config_entry: MockConfigEntry,
    hass_storage: dict,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A template and a delay step are stored as given, survive a reload, and run."""
    response = await call(hass, "schedule", {"action": TEMPLATED_ACTION, "delay": {"minutes": 1}})
    stored = hass_storage[STORAGE_KEY]["data"]["jobs"]
    assert [job["action"] for job in stored] == [TEMPLATED_ACTION]

    assert await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done()
    manager = config_entry.runtime_data.manager
    assert manager.get(response["job_id"]).action == TEMPLATED_ACTION

    calls = async_mock_service(hass, "light", "turn_on")
    freezer.tick(timedelta(minutes=1, seconds=1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    freezer.tick(timedelta(seconds=2))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert [c.data["color_name"] for c in calls] == ["red"]
    assert manager.get(response["job_id"]).status is JobStatus.DONE


async def test_list_naive_bounds_are_local(hass: HomeAssistant, manager: JobManager) -> None:
    """Naive start and end, as the UI's datetime selector sends them, are read as local time."""
    now = datetime(2026, 11, 18, 4, 22, tzinfo=UTC)
    soon = await manager.async_add(make_job(now + timedelta(hours=1)))
    await manager.async_add(make_job(now + timedelta(days=2)))

    response = await call(hass, "list", {"start": "2026-11-17 22:00:00", "end": "2026-11-17 23:59:00"})
    assert [j["id"] for j in response["pending"]] == [soon.id]


async def test_schedule_naive_at_in_spring_forward_gap(hass: HomeAssistant, manager: JobManager) -> None:
    """A naive `at` inside the DST gap moves to the first valid minute after it, as the parser does."""
    response = await call(hass, "schedule", {"action": ACTION, "at": "2027-03-14 02:30:00"})
    assert response["due"] == "2027-03-14T08:00:00+00:00"
