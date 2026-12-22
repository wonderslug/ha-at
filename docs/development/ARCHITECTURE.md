# Architecture Overview

This document describes the technical architecture of the at: Scheduled Jobs custom integration for Home Assistant.

`at` talks to no device and polls nothing (`iot_class: calculated`, `integration_type: service`). It keeps a queue of
jobs, each a command to run once at a set time, persists them in Home Assistant's storage, and runs each one when it is
due. Everything else — voice, Assist text, LLM tools, the sidebar panel, the to-do list and the service actions — is an
entry point into that queue.

## Directory Structure

```text
custom_components/at/
├── __init__.py              # Setup: builds the job manager, registers intents, voice, panel; PLATFORMS
├── config_flow.py           # Discovery shim; the flow lives in config_flow_handler/
├── const.py                 # Option keys, defaults, storage key and version, event names
├── data.py                  # AtRuntimeData on entry.runtime_data: the manager and the voice unregister callback
├── diagnostics.py           # Redacted diagnostics
├── llm.py                   # LLM platform: the at intents as tools (at__AtSchedule, at__AtList, at__AtCancel)
├── logbook.py               # Logbook descriptions for the job events
├── panel.py                 # Registers the Scheduled Jobs sidebar panel
├── repairs.py               # Repairs platform
├── websocket_api.py         # at/* websocket commands the panel uses
├── services.yaml            # Service action definitions (legacy filename)
├── manifest.json, icons.json, brand/, translations/
├── core/                    # The job queue: models, storage, timers, execution
├── ha_internal/             # Adapters over Home Assistant internals; every private import lives here
├── lang/                    # Language packs: time words, sentence templates, responses
├── voice/                   # Intents and sentence triggers: every spoken and typed entry point
├── frontend/at-panel.js     # The panel, a single-file web component
├── config_flow_handler/     # Single-instance confirm step and the options flow
├── entity/                  # AtEntity, the base for every entity
├── sensor/                  # sensor.at_next_job, sensor.at_pending_jobs
├── todo/                    # todo.at_scheduled
└── service_actions/         # at.schedule, at.list, at.cancel, at.run_now, at.clear_history
```

There is no `api/` and no `coordinator/`: the job manager is the one source the entities read, and nothing is fetched.

## Core Components

### Job model

**Module:** `core/models.py` (no Home Assistant imports)

A `Job` is what is persisted. Its `kind` is one of two:

- **`intent`** — a Home Assistant intent with its slots (`IntentSpec`), captured from a spoken or typed command and
  replayed when the job is due. Voice, Assist text and LLM jobs are intent jobs.
- **`action`** — a list of actions in script syntax, from the `at.schedule` action, the panel's **Pick it** and
  **Sequence** modes, or an automation.

`status` runs `pending` → `running` → `done`, `failed`, `cancelled` or `missed`. `Source` records where the job came
from (`via`: voice, LLM, panel, reschedule, to-do or service) and who scheduled it; `Targets` holds the entities,
areas, floors and names used for listing and cancelling by name.

### Job manager

**Module:** `core/manager.py` — **key class:** `JobManager`

The single owner of the queue, created in `async_setup_entry` and kept on `entry.runtime_data.manager`.

- One timer per pending job (`async_track_point_in_utc_time`), plus a once-a-minute sweep (`SWEEP_INTERVAL`) that
  catches anything a timer missed.
- **Restart recovery** in `async_start()`: a job stored as `running` becomes `failed` ("Interrupted by restart"); a
  pending job that came due while Home Assistant was down runs if it is within the grace window, and becomes `missed`
  otherwise. A job never fires hours late by surprise.
- Fires `at_job_scheduled`, `at_job_executed`, `at_job_failed`, `at_job_cancelled` and `at_job_missed` on the bus
  (`core/events.py`), and prunes history by age and count.
- `subscribe()` notifies listeners of every `JobChange`; the entities and the panel's `at/subscribe` command use it.
- Options apply in place through `update_options()`, so saving the options never reloads the entry or interrupts a
  running job.

### Storage

**Module:** `core/store.py` — **key class:** `JobStore`

A versioned `Store` under the key `at.jobs` (`STORAGE_VERSION` / `STORAGE_MINOR_VERSION` in `const.py`). Changing the
job record's shape requires a version bump and a migration in `_JobStorage`. Removing the integration deletes the file
(`async_remove_entry`).

### Executor

**Module:** `core/executor.py` — **key class:** `JobExecutor`

Runs a due job under the scheduling user's context; a job whose user no longer exists fails. An intent job is replayed
through `ha_internal/intents.py`, which checks again that its targets are exposed to Assist. An action job checks that
its entities still exist, validates the actions and runs them as a `Script`. Every failure becomes a
`JobExecutionError` with a translated message, which the manager records on the job and in `at_job_failed`.

`core/actions.py` holds the rules for what a stored action may contain and how it is described; `core/context.py`
resolves the automation or script that issued a call, the way the logbook attributes it.

### Time parsing

**Module:** `core/timeparse.py` (no Home Assistant imports)

A deterministic parser that splits a sentence into a time phrase and a command, before or after it, and resolves the
phrase to a moment: clock times, words, 24-hour times, days and relative times. The words and patterns come from the
language pack, so the parser itself holds no language.

### Language packs

**Package:** `lang/` — **key class:** `LanguagePack`

Everything language specific: time words and patterns for the parser, sentence templates for the triggers, and the
responses `at` speaks. `lang/en.py` is the only pack today; adding a language means adding a pack and its sentence
templates. See [`TRANSLATING.md`](../user/TRANSLATING.md#languages).

### Home Assistant internals

**Package:** `ha_internal/`

The voice design depends on behaviour of the `conversation`, `intent`, `llm`, `assist_pipeline` and `panel_custom`
components that is not all public API. Every private or semi-private import is confined to this package, so a Home
Assistant upgrade that changes one has a single place to break:

- `recognize.py` — recognize a command with the built-in agent without running it, and check its targets are exposed
- `intent_checks.py` — the target check an intent's own handler will apply when the job fires
- `intents.py` — replay a stored intent later
- `sentence_triggers.py` — register sentence triggers on the built-in agent programmatically
- `fallthrough.py` — hand a sentence `at` matched but cannot schedule back to the agent it was meant for

`tests/spike/test_ha_internals.py` proves each of these assumptions against the real components;
[`SPIKE-FINDINGS.md`](SPIKE-FINDINGS.md) records what each one relies on.

## Entry points

Every way of scheduling ends at `JobManager.async_add()`. The text entry points share one path, so a sentence is
understood the same way wherever it was typed or spoken.

| Entry point            | Where                                      | Path to the queue                                                      |
| ---------------------- | ------------------------------------------ | ---------------------------------------------------------------------- |
| Voice and Assist text  | `voice/triggers.py`                        | sentence trigger → `AtSchedule` intent → `voice/scheduling.py`         |
| LLM conversation agent | `llm.py`                                   | `at__AtSchedule` tool → the same intent handler, recorded as `Via.LLM` |
| Sidebar panel          | `frontend/at-panel.js`, `websocket_api.py` | `at/parse` and `at/schedule` → `voice/scheduling.py` or an action job  |
| To-do list             | `todo/scheduled.py`                        | a new item's text → `voice/scheduling.py`                              |
| Automations, scripts   | `service_actions/schedule.py`              | `at.schedule` → a sentence via `voice/scheduling.py`, or an action job |

`voice/scheduling.py` splits off the time, asks `ha_internal/recognize.py` whether the built-in agent understands the
command and its targets are exposed, and either schedules an intent job or refuses with `ScheduleRefused`, whose speech
says why. A refused sentence from a voice or text trigger is handed back to the conversation agent by
`ha_internal/fallthrough.py`, so ordinary conversation keeps working.

`voice/intents.py` defines `AtSchedule`, `AtList` and `AtCancel`, the one code path for scheduling, listing and
cancelling by voice, text or LLM. `voice/queries.py` selects the jobs a list or cancel sentence means;
`voice/announce.py` and `voice/automation.py` add announcements to satellites by area or floor and triggering an
exposed automation.

## Entities

Both platforms subclass `AtEntity` (`entity/base.py`). Each entity sits on the entry's single service device, does not
poll, and writes its state whenever the manager reports a `JobChange`.

| Entity                   | Class                 | Shows                                                                   |
| ------------------------ | --------------------- | ----------------------------------------------------------------------- |
| `sensor.at_next_job`     | `AtNextJobSensor`     | When the next pending job is due                                        |
| `sensor.at_pending_jobs` | `AtPendingJobsSensor` | How many jobs are pending                                               |
| `todo.at_scheduled`      | `AtScheduledTodo`     | Every pending job; adding, moving and checking off items edit the queue |

## Data Flow

```text
 voice / Assist text   LLM tool   panel (websocket)   to-do item   at.schedule
          │               │              │                │             │
          └───────────────┴──────┬───────┴────────────────┴─────────────┘
                                 ▼
                 voice/scheduling.py  ── ha_internal/recognize.py
                                 │         (understood? exposed?)
                                 ▼
                ┌──────────────────────────────────┐
                │ JobManager (core/manager.py)     │ ⇄ JobStore (.storage/at.jobs)
                │ timers · sweep · restart recovery│
                └───────┬──────────────────┬───────┘
                        │ due              │ JobChange / bus events
                        ▼                  ▼
          JobExecutor (core/executor.py)   sensors · to-do · panel · logbook
          intent → ha_internal/intents.py
          action → Script
```

## Configuration

`config_flow_handler/config_flow.py` is a single confirm step; `single_config_entry` allows one instance. The options
flow (`options_flow.py`, schema in `schemas/options.py`) sets the grace window, history retention by days and count,
whether the panel is for administrators only, and whether relative-time sentences ("in 20 minutes") are left to Home
Assistant's own delayed commands. Options apply without a reload: `_async_options_updated` in `__init__.py` passes them to the manager and
re-registers the voice sentences and the panel.

## Permissions

Anyone signed in can schedule a single action. A job with several steps or templates, or one an administrator or an
automation scheduled, needs an administrator to run early, change or cancel, and only an administrator can clear the
history. The service actions and the to-do list check this through `service_actions/common.py`; the websocket
commands check `connection.user.is_admin` themselves.

## AI Agent Context

Agent-facing content is layered so each piece is loaded only when it is relevant:

| Layer                             | Loaded                      | Contains                                          |
| --------------------------------- | --------------------------- | ------------------------------------------------- |
| `AGENTS.md`                       | always                      | project identity, workflow rules, validation loop |
| `.agents/instructions/*.md`       | per touched file            | passive style rules for one file type             |
| `.agents/skills/*/SKILL.md`       | when a task matches         | active procedures for a specific kind of work     |
| `docs/development/`, `docs/user/` | when a human or agent reads | explanations, decisions, guides — this document   |

Style rules belong in `.agents/instructions/`, procedures belong in a skill, explanations belong in `docs/`.

One copy of each instruction file serves two agents: GitHub Copilot and VS Code match its `applyTo` glob string,
Claude Code matches the same patterns via `paths` (a YAML list, one pattern per item) and reaches the same files
through the `.claude/rules/instructions` symlink. Codex and OpenCode have no comparable file-triggered mechanism —
their nested `AGENTS.md` support keys off the working directory or the files read, not on file-type patterns — so
they rely on the root `AGENTS.md` plus the pointers each skill carries.

The skill catalogue, the symlink layout that makes one directory work for every agent vendor, and the rules for writing
a new skill are documented in [`.agents/README.md`](../../.agents/README.md).

For working with AI coding agents in this repository, see [`AI_AGENTS.md`](./AI_AGENTS.md).

## Key Design Decisions

See the [decision records](./decisions/README.md) for architectural and design decisions made during development.

## Extension Points

### Adding a language

1. Add a pack in `lang/<language>.py` with the time words, patterns, sentence templates and responses.
2. Register it in `lang/__init__.py` so `language_packs()` returns it.
3. Add tests for its time phrases and sentences under `tests/voice/` and `tests/core/`.

### Adding a service action

1. Create the handler in `service_actions/<action_name>.py`.
2. Define the action in `services.yaml` (legacy filename) and its strings in `translations/en.json`.
3. Register it in `service_actions/__init__.py`, which `async_setup()` calls (not `async_setup_entry`).

### Adding an entity

1. Add the entity class under its platform directory, inheriting from the platform base and `AtEntity`.
2. Read from the manager (`self._manager`); never keep a copy of the jobs.
3. Add the platform to `PLATFORMS` in `__init__.py` if it is new.

### Changing the job record

1. Update `core/models.py` and its serialization.
2. Bump `STORAGE_VERSION` or `STORAGE_MINOR_VERSION` in `const.py` and migrate in `core/store.py`.

### Depending on a new Home Assistant internal

Put the import in `ha_internal/`, never elsewhere, and add a contract test to `tests/spike/test_ha_internals.py`.

## Testing Strategy

Tests mirror the source structure under `tests/`:

- `tests/core/` — the manager, store, executor, time parser and models, mostly without a running instance
- `tests/voice/` — the intents, sentence triggers, scheduling path, announcements and LLM tools
- `tests/ha_internal/` — the adapters
- `tests/spike/` — contract tests for the Home Assistant internals; a failure after an upgrade points at an adapter
- Top level — config flow, platforms, service actions, websocket API, panel, logbook, diagnostics and translations

Checks on the running development instance: the [`at-live-test`](../../.agents/skills/at-live-test/SKILL.md) skill.

## Dependencies

`manifest.json` lists no PyPI requirements. `at` depends on the `conversation`, `intent`, `http`, `frontend` and
`panel_custom` components, and loads after `logbook` and `todo`. The minimum Home Assistant version is in `hacs.json`.

Development dependencies: `requirements_dev.txt`, `requirements_test.txt`.
