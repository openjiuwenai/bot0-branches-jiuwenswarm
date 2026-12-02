"""External CLI path history writes must serialize under the config write lock.

``update_external_cli_path_histories_in_config`` (AgentServer-side, config
panel saves) and the gateway-side prune both read-modify-write config.yaml
across two processes. Each function's RMW section must hold the shared write
boundary; concurrent writers otherwise interleave load/dump and lose updates.
"""

import threading
from pathlib import Path

import pytest
import yaml

from jiuwenswarm.common import config as config_module
from jiuwenswarm.common.config import (
    prune_external_cli_path_histories_in_config,
    update_external_cli_path_histories_in_config,
)


def _write_history(path: Path, entries: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump({"modes": {"team": {"jiuwen_team": {"external_cli_path_histories": {"codex": entries}}}}}),
        encoding="utf-8",
    )


def _load_history(path: Path) -> list[str]:
    saved = yaml.safe_load(path.read_text(encoding="utf-8"))
    return saved["modes"]["team"]["jiuwen_team"]["external_cli_path_histories"].get("codex", [])


def test_concurrent_updates_serialize_last_write_wins_whole(
    monkeypatch: pytest.MonkeyPatch,
    temp_config_file: Path,
) -> None:
    """Interleaved full-history updates must never persist a partial list.

    Outcome-level "the file is one writer's payload" cannot discriminate
    locked from unlocked implementations (dump is an atomic whole-file
    replace, so that holds either way). The discriminating check is the
    probe: every load and every dump of both concurrent writers must run
    with the write lock held — a second thread can then never acquire the
    lock between one update's load and its dump, which is exactly the
    stale-snapshot rollback the lock exists to prevent.
    """
    monkeypatch.setattr(config_module, "CONFIG_YAML_PATH", temp_config_file)
    _write_history(temp_config_file, ["p0"])

    rounds = 12
    errors: list[BaseException] = []
    probe_lock = threading.Lock()
    observed: list[bool] = []
    real_load = config_module.load_yaml_round_trip
    real_dump = config_module.dump_yaml_round_trip

    def probe_held() -> None:
        acquired = config_module._CONFIG_WRITE_LOCK.acquire(blocking=False)  # pylint: disable=protected-access
        if acquired:
            # The lock was free: the code under test ran unlocked. Release
            # what we grabbed so the leaked state does not poison later
            # writers/tests (a probe must never leak the global lock).
            config_module._CONFIG_WRITE_LOCK.release()  # pylint: disable=protected-access
        with probe_lock:
            observed.append(not acquired)

    def probing_load(path):
        probe_held()
        return real_load(path)

    def probing_dump(path, data):
        probe_held()
        return real_dump(path, data)

    monkeypatch.setattr(config_module, "load_yaml_round_trip", probing_load)
    monkeypatch.setattr(config_module, "dump_yaml_round_trip", probing_dump)

    def writer(seed: int) -> None:
        try:
            for i in range(rounds):
                payload = [f"p{seed}-{j}" for j in range(i + 1)]
                update_external_cli_path_histories_in_config({"codex": payload})
        except BaseException as exc:  # noqa: BLE001 - surface thread failures in the assert
            with probe_lock:
                errors.append(exc)

    t1 = threading.Thread(target=writer, args=(1,))
    t2 = threading.Thread(target=writer, args=(2,))
    t1.start()
    t2.start()
    t1.join(timeout=60)
    t2.join(timeout=60)

    assert not errors, f"writer threads failed: {errors}"
    # Every load/dump of both writers ran under the lock.
    assert observed and all(held is True for held in observed), (
        f"{observed.count(False)} of {len(observed)} load/dump calls ran outside the write lock"
    )

    final = _load_history(temp_config_file)
    # Sanity: the file still holds one writer's complete payload (the last
    # serialized write), never a torn merge of two in-flight lists.
    assert len(final) > 0 and all(entry.startswith(("p1-", "p2-")) for entry in final), (
        f"persisted history is not a writer payload: {final}"
    )


def test_prune_waits_for_inflight_update(
    monkeypatch: pytest.MonkeyPatch,
    temp_config_file: Path,
) -> None:
    """A prune that runs concurrently with an update must not tear the file.

    Both hold the write lock across load-dump, so the final file reflects one
    complete serialized outcome: either the update's full list, or the prune's
    survivors computed from a state that already includes the update.
    """
    monkeypatch.setattr(config_module, "CONFIG_YAML_PATH", temp_config_file)
    _write_history(temp_config_file, ["/seed", "/stale"])

    update_started = threading.Event()
    prune_done = threading.Event()
    errors: list[BaseException] = []

    def concurrent_update() -> None:
        try:
            update_started.wait()
            update_external_cli_path_histories_in_config(
                {"codex": ["/seed", "/stale", "/just-replaced"]}
            )
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    def prune() -> None:
        update_started.set()
        try:
            prune_external_cli_path_histories_in_config("codex", ["/stale"])
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            prune_done.set()

    updater = threading.Thread(target=concurrent_update)
    updater.start()
    prune_thread = threading.Thread(target=prune)
    prune_thread.start()
    updater.join(timeout=30)
    prune_done.wait(timeout=30)

    assert not errors, f"concurrent writer/prune thread failed: {errors}"
    final = _load_history(temp_config_file)
    # Complete serialized outcomes (update-then-prune, prune-then-update,
    # or the update alone if the prune saw nothing to drop):
    valid = (
        ["/seed", "/just-replaced"],           # update first, then prune
        ["/seed", "/stale", "/just-replaced"],  # prune saw pre-update state
    )
    assert final in valid, f"torn or interleaved result: {final}"


def test_write_lock_held_during_load_and_dump(
    monkeypatch: pytest.MonkeyPatch,
    temp_config_file: Path,
) -> None:
    """The RMW section must hold the global threading lock end-to-end.

    If the load and dump were outside the lock, a second thread could acquire
    the lock between them; assert the lock stays held across the whole write.
    """
    monkeypatch.setattr(config_module, "CONFIG_YAML_PATH", temp_config_file)
    _write_history(temp_config_file, ["p0"])

    observations: list[bool] = []
    real_load = config_module.load_yaml_round_trip
    real_dump = config_module.dump_yaml_round_trip

    def probing_load(path):
        observations.append(config_module._CONFIG_WRITE_LOCK.acquire(blocking=False))  # pylint: disable=protected-access
        if observations[-1]:
            config_module._CONFIG_WRITE_LOCK.release()  # pylint: disable=protected-access
        return real_load(path)

    def probing_dump(path, data):
        observations.append(config_module._CONFIG_WRITE_LOCK.acquire(blocking=False))  # pylint: disable=protected-access
        if observations[-1]:
            config_module._CONFIG_WRITE_LOCK.release()  # pylint: disable=protected-access
        return real_dump(path, data)

    monkeypatch.setattr(config_module, "load_yaml_round_trip", probing_load)
    monkeypatch.setattr(config_module, "dump_yaml_round_trip", probing_dump)

    update_external_cli_path_histories_in_config({"codex": ["p0", "p1"]})

    # Both the load and the dump ran while another thread could NOT grab the lock.
    assert observations and all(held is False for held in observations), (
        "load/dump executed outside the write lock"
    )
    assert _load_history(temp_config_file) == ["p0", "p1"]


def test_sibling_writers_also_hold_the_lock(
    monkeypatch: pytest.MonkeyPatch,
    temp_config_file: Path,
) -> None:
    """Review SF-1 (PR 10313): the sibling writers in one panel save must lock too.

    One config panel save calls update_external_cli_agents_in_config, then the
    history update, then refresh_external_cli_builtin_models -> the builtin
    models updater. If any sibling loads-dumps outside the lock, a gateway
    prune landing between its load and dump is rolled back by the stale
    snapshot — the same lost update this PR fixes for the history functions.
    """
    from jiuwenswarm.common.config import (
        update_external_cli_agents_in_config,
        update_external_cli_builtin_models_in_config,
    )

    monkeypatch.setattr(config_module, "CONFIG_YAML_PATH", temp_config_file)
    _write_history(temp_config_file, ["p0"])
    temp_config_file.write_text(
        yaml.safe_dump(
            {
                "modes": {
                    "team": {
                        "jiuwen_team": {
                            "external_cli_agents": [
                                {"cli_agent": "codex", "enabled": True},
                            ],
                        }
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    observations: list[bool] = []
    real_load = config_module.load_yaml_round_trip
    real_dump = config_module.dump_yaml_round_trip

    def probe_held() -> None:
        observations.append(config_module._CONFIG_WRITE_LOCK.acquire(blocking=False))  # pylint: disable=protected-access
        if observations[-1]:
            config_module._CONFIG_WRITE_LOCK.release()  # pylint: disable=protected-access

    def probing_load(path):
        probe_held()
        return real_load(path)

    def probing_dump(path, data):
        probe_held()
        return real_dump(path, data)

    monkeypatch.setattr(config_module, "load_yaml_round_trip", probing_load)
    monkeypatch.setattr(config_module, "dump_yaml_round_trip", probing_dump)

    update_external_cli_agents_in_config(
        [{"cli_agent": "codex", "enabled": True}], publish_url="ws://127.0.0.1:19000/ws"
    )
    update_external_cli_builtin_models_in_config({"codex": [{"name": "gpt-4"}]})

    # Every load/dump in both sibling writers ran under the lock.
    assert observations and all(held is False for held in observations), (
        f"sibling writer executed load/dump outside the write lock: {observations}"
    )


def test_replace_teams_in_config_holds_the_write_lock(
    monkeypatch: pytest.MonkeyPatch,
    temp_config_file: Path,
) -> None:
    """Review SF-2 (PR 11047): replace_teams_in_config must lock too.

    One config panel save calls replace_teams_in_config before the external
    CLI writers; it does its own load-mutate-dump (twice: web_config_panel
    first, then the reloaded modes.team replace). Both RMW sections must hold
    the shared write boundary, or a gateway prune landing between its load and
    dump is rolled back by the stale snapshot — the same lost update this PR
    fixes for the history functions.
    """
    from jiuwenswarm.common.config import replace_teams_in_config

    monkeypatch.setattr(config_module, "CONFIG_YAML_PATH", temp_config_file)
    # replace_teams_in_config reads through the module-level underscore
    # alias first — redirect it too, or the first load would hit the real
    # ~/.jiuwenswarm/config/config.yaml (FileNotFoundError on clean CI).
    monkeypatch.setattr(config_module, "_CONFIG_YAML_PATH", temp_config_file)
    temp_config_file.write_text(
        yaml.safe_dump({"modes": {"team": {"jiuwen_team": {"agents": []}}}}),
        encoding="utf-8",
    )

    observations: list[bool] = []
    real_load = config_module.load_yaml_round_trip
    real_dump = config_module.dump_yaml_round_trip

    def probe_held() -> None:
        observations.append(config_module._CONFIG_WRITE_LOCK.acquire(blocking=False))  # pylint: disable=protected-access
        if observations[-1]:
            config_module._CONFIG_WRITE_LOCK.release()  # pylint: disable=protected-access

    def probing_load(path):
        probe_held()
        return real_load(path)

    def probing_dump(path, data):
        probe_held()
        return real_dump(path, data)

    monkeypatch.setattr(config_module, "load_yaml_round_trip", probing_load)
    monkeypatch.setattr(config_module, "dump_yaml_round_trip", probing_dump)
    # The underscore aliases must probe too — replace_teams_in_config calls them.
    monkeypatch.setattr(config_module, "_load_yaml_round_trip", probing_load)
    monkeypatch.setattr(config_module, "_dump_yaml_round_trip", probing_dump)

    replace_teams_in_config(
        {
            "agents": {
                "agent_1": {
                    "model": {
                        "provider": "OpenAI",
                        "model": "gpt-4.1",
                        "api_base": "https://api.example.com/v1",
                        "api_key": "test-key",
                    },
                },
            },
            "team": [
                {
                    "team_name": "jiuwen_team",
                    "lifecycle": "persistent",
                    "leader": {
                        "member_name": "jiuwen_team_leader",
                        "display_name": "leader",
                        "persona": "Lead",
                        "agent_key": "agent_1",
                    },
                },
            ],
        }
    )

    # Every load/dump (both RMW sections) ran under the lock.
    assert observations and all(held is False for held in observations), (
        f"replace_teams_in_config executed load/dump outside the write lock: {observations}"
    )
    saved = yaml.safe_load(temp_config_file.read_text(encoding="utf-8"))
    assert "jiuwen_team" in saved["modes"]["team"]


def test_update_swarmflow_budget_holds_the_write_lock(
    monkeypatch: pytest.MonkeyPatch,
    temp_config_file: Path,
) -> None:
    """Review SF-2 (PR 11047): the swarmflow budget writer must lock too.

    It writes modes.team.jiuwen_team.swarmflow_budget — the same subtree the
    gateway prune touches — with a bare load-mutate-dump, so it must serialize
    under the shared write boundary like every sibling writer.
    """
    from jiuwenswarm.common.config import update_swarmflow_budget_in_config

    monkeypatch.setattr(config_module, "CONFIG_YAML_PATH", temp_config_file)
    temp_config_file.write_text(
        yaml.safe_dump({"modes": {"team": {"jiuwen_team": {}}}}),
        encoding="utf-8",
    )

    observations: list[bool] = []
    real_load = config_module.load_yaml_round_trip
    real_dump = config_module.dump_yaml_round_trip

    def probe_held() -> None:
        observations.append(config_module._CONFIG_WRITE_LOCK.acquire(blocking=False))  # pylint: disable=protected-access
        if observations[-1]:
            config_module._CONFIG_WRITE_LOCK.release()  # pylint: disable=protected-access

    def probing_load(path):
        probe_held()
        return real_load(path)

    def probing_dump(path, data):
        probe_held()
        return real_dump(path, data)

    monkeypatch.setattr(config_module, "load_yaml_round_trip", probing_load)
    monkeypatch.setattr(config_module, "dump_yaml_round_trip", probing_dump)

    update_swarmflow_budget_in_config("42")
    update_swarmflow_budget_in_config("")

    assert observations and all(held is False for held in observations), (
        f"update_swarmflow_budget_in_config executed load/dump outside the write lock: {observations}"
    )
    saved = yaml.safe_load(temp_config_file.read_text(encoding="utf-8"))
    assert "swarmflow_budget" not in saved["modes"]["team"]["jiuwen_team"]
