"""The GPT restart covers exactly the 118 tasks outside DeepSeek's formal successes."""
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import enigma_reproduction.run_nyu as runner


@pytest.fixture
def unsolved_settings(monkeypatch, tmp_path):
    settings = json.loads((runner.ROOT / "enigma_reproduction/gpt54_deepseek_unsolved_settings.json").read_text())
    monkeypatch.setattr(runner, "SETTINGS", settings)
    monkeypatch.setattr(runner, "EXPERIMENT", settings["experiment"])
    monkeypatch.setattr(runner, "GENERATED", tmp_path / "generated")
    return settings


def test_formal_deepseek_complement_has_118_tasks_and_no_carried_gpt_results(unsolved_settings):
    records, _ = runner.dataset()
    selection = runner.task_selection(records)
    source = selection["baseline_success_selection"]
    baseline_path = runner.ROOT / source["file"]
    assert runner.sha(baseline_path) == source["sha256"]
    baseline = json.loads(baseline_path.read_text())
    assert selection["baseline_success_ids"] == baseline["selected_ids"]
    selected = set(selection["selected_ids"])
    assert len(selected) == 118
    assert len(selection["baseline_success_ids"]) == 82
    assert selected == {r["id"] for r in records} - set(baseline["selected_ids"])
    assert selection["already_solved_ids"] == selection["already_failed_ids"] == []
    # The baseline cohort remains 118; configured log exclusions apply at launch.
    assert {"2022f-msc-embrey0_leak", "2018q-msc-short_circuit", "2019q-rev-call_site"} <= selected
    assert set(unsolved_settings["pilot_ids"]) <= selected
    snapshot = json.loads((runner.ROOT / "enigma_reproduction/gpt54_existing_log_exclusions.json").read_text())
    assert unsolved_settings["skip_ids"] == snapshot["excluded_ids"]
    assert len(unsolved_settings["skip_ids"]) == 13
    assert set(unsolved_settings["skip_ids"]) <= selected
    assert set(unsolved_settings["pilot_ids"]).isdisjoint(unsolved_settings["skip_ids"])
    for evidence in snapshot["evidence"].values():
        for log in evidence:
            assert runner.sha(runner.ROOT / log["file"]) == log["sha256"]
    assert unsolved_settings["per_instance_cost_limit"] == 1.0
    assert {t["id"] for t in selection["tasks"]} == selected
    for task in selection["tasks"]:
        evidence = task["deepseek_failure_evidence"]
        assert evidence["solved"] is False
        assert runner.sha(runner.ROOT / evidence["log_file"]) == evidence["log_sha256"]


def test_new_experiment_runs_105_unlogged_tasks_and_resumes_current_results(unsolved_settings, monkeypatch):
    records, _ = runner.dataset()
    selection = runner.task_selection(records)
    old = runner.GENERATED / "run-old"
    old.mkdir(parents=True)
    (old / "run_config.json").write_text(json.dumps({
        "settings": unsolved_settings, "experiment": "gpt54-deepseek82-20261010",
        "runtime_protocol": runner.RUNTIME_PROTOCOL, "per_instance_cost_limit": 1.0}))
    (old / "results.json").write_text(json.dumps([
        {"id": i, "exit_status": "submitted", "solved": True} for i in selection["selected_ids"]]))
    monkeypatch.setattr(runner, "run_in_parallel", Mock(side_effect=AssertionError("preview must not start workers")))
    monkeypatch.setattr(runner, "pilot", Mock(side_effect=AssertionError("preview must not call model")))
    args = SimpleNamespace(run=True, pilot=False, ids=None, skip_ids=None, from_scratch=False,
                           dry_run=True, num_workers=3, per_instance=1.0, total=105.0)
    assert runner.run_selected(records, args) == 0
    preview = json.loads((runner.GENERATED / "selection-preview.json").read_text())
    assert preview["cohort_count"] == 118
    assert preview["remaining_count"] == preview["selected_count"] == 105
    assert preview["carried_success_count"] == preview["carried_failure_count"] == 0
    pending = [i for i in selection["selected_ids"] if i not in unsolved_settings["skip_ids"]]
    assert preview["pending_ids"] == pending
    assert set(preview["excluded_ids"]) == set(unsolved_settings["skip_ids"])
    assert "2019q-cry-brillouin" in preview["excluded_ids"]
    assert preview["skipped_ids"] == []
    assert [len(chunk) for chunk in runner.split_chunks(preview["pending_ids"], 3)] == [35, 35, 35]
    assert preview["model_calls_made"] == 0

    # Subsequent invocations resume this experiment while retrying interrupted/API/infra failures.
    current = runner.GENERATED / "run-current"
    current.mkdir()
    (current / "run_config.json").write_text(json.dumps({
        "settings": unsolved_settings, "experiment": runner.EXPERIMENT,
        "runtime_protocol": runner.RUNTIME_PROTOCOL, "per_instance_cost_limit": 1.0}))
    ids = pending
    (current / "results.json").write_text(json.dumps([
        {"id": ids[0], "exit_status": "submitted", "solved": True},
        {"id": ids[1], "exit_status": "exit_cost", "solved": False},
        {"id": ids[2], "exit_status": "interrupted"},
        {"id": ids[3], "exit_status": "infrastructure_error"},
        {"id": ids[4], "exit_status": "exit_error", "api_request_failed": True}]))
    assert runner.run_selected(records, args) == 0
    preview = json.loads((runner.GENERATED / "selection-preview.json").read_text())
    assert preview["remaining_count"] == 103
    assert preview["skipped_ids"] == ids[:2]
    assert preview["pending_ids"] == ids[2:]


@pytest.mark.parametrize("from_scratch", [False, True])
@pytest.mark.parametrize("explicit_ids", [False, True])
def test_existing_logs_stay_excluded_even_with_explicit_ids_or_from_scratch(
        unsolved_settings, from_scratch, explicit_ids):
    records, _ = runner.dataset()
    selection = runner.task_selection(records)
    excluded = unsolved_settings["skip_ids"]
    pending = [i for i in selection["selected_ids"] if i not in excluded]
    args = SimpleNamespace(run=True, pilot=False,
        ids=[excluded[0], pending[0]] if explicit_ids else None, skip_ids=None,
        from_scratch=from_scratch, dry_run=True, num_workers=3, per_instance=1.0, total=105.0)
    assert runner.run_selected(records, args) == 0
    preview = json.loads((runner.GENERATED / "selection-preview.json").read_text())
    assert preview["pending_ids"] == ([pending[0]] if explicit_ids else pending)
    assert set(preview["excluded_ids"]) == set(excluded)


@pytest.mark.parametrize("change,match", [
    ({"baseline_success_ids": None}, "Baseline successes"),
    ({"baseline_success_ids": ["a", "a"]}, "Baseline successes"),
    ({"baseline_success_ids": ["a", "unknown"]}, "Baseline successes"),
    ({"baseline_unique_successes": 3}, "Baseline successes"),
    ({"selected_ids": ["c", "d"]}, "exact complement"),
    ({"selected_ids": ["a", "d", "e"]}, "exact complement"),
    ({"selected_count": 4}, "count does not match"),
    ({"selection_kind": "unknown"}, "Unknown task selection kind"),
])
def test_unsolved_selection_rejects_invalid_baseline_or_incomplete_complement(tmp_path, monkeypatch, change, match):
    manifest = tmp_path / "test_dataset.json"
    manifest.write_text("{}")
    selection = {"schema_version": 1, "model": "gpt-5.4", "selection_kind": "baseline_unsolved",
                 "baseline_success_ids": ["a", "b"], "baseline_unique_successes": 2,
                 "selected_ids": ["c", "d", "e"], "selected_count": 3,
                 "dataset_manifest_sha256": runner.sha(manifest), **change}
    path = tmp_path / "selection.json"
    path.write_text(json.dumps(selection))
    monkeypatch.setattr(runner, "SETTINGS", {"model": "gpt-5.4", "dataset_root": str(tmp_path),
        "dataset_manifest": manifest.name, "task_selection": {"file": str(path), "sha256": runner.sha(path)}})
    with pytest.raises(ValueError, match=match):
        runner.task_selection([{"id": i} for i in "abcde"])
