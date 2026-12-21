import argparse
import concurrent.futures
import datetime as dt
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock
import urllib.error
import urllib.request
import uuid
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import provider_runner as runner


class CoverageContractTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(__file__).resolve().parent.parent / ".llm-output" / str(uuid.uuid4())
        self.root.mkdir(parents=True)
        self.task_path = self.root / "task.json"
        self.config_path = self.root / "config.json"
        self.task = {"objective": "Coverage contract", "acceptance_criteria": ["Compatible"],
                     "owned_paths": [], "validation": [], "instructions_files": []}
        self.config = {"providers": {
            "gemini": {"executable": "not-a-real-program", "model": "gemini-4-hydrogen-medium"},
            "claude": {"executable": "not-a-real-program", "model": "claude-opus-5-6"}}}

    def item(self, **updates):
        return {"invariant": "A plan is not execution evidence",
                "cases": ["unsettled zero with conflicting currency and remaining reservation"],
                "check": "Focused test asserts reservation remains while process is unsettled",
                "status": "planned", **updates}

    def execute(self, role="implement", dry_run=True):
        runner.write_json(self.task_path, self.task)
        runner.write_json(self.config_path, self.config)
        return runner.execute(argparse.Namespace(
            role=role, workspace=str(self.root), task_file=str(self.task_path),
            config=str(self.config_path), state_dir=str(self.root / "state"), dry_run=dry_run))

    def prompt(self):
        return runner.prompt_for(self.root, self.task_path, self.task)

    def test_legacy_contract_without_coverage_remains_usable_for_both_roles(self):
        for role in ("implement", "review"):
            with self.subTest(role=role):
                result, code = self.execute(role)
                self.assertEqual((result["status"], code), ("dry_run", 0))
                self.assertNotIn("coverage", self.task)

    def test_optional_empty_coverage_is_usable(self):
        for coverage in ({"items": []}, {"required": False, "items": []}):
            with self.subTest(coverage=coverage):
                self.task["coverage"] = coverage
                self.assertIn('"items": []', self.prompt())

    def test_required_planned_coverage_is_accepted_without_promoting_it(self):
        self.task["coverage"] = {"required": True, "items": [self.item()]}
        original = json.dumps(self.task, sort_keys=True)
        for role in ("implement", "review"):
            with self.subTest(role=role):
                result, code = self.execute(role)
                self.assertEqual((result["status"], code), ("dry_run", 0))
                self.assertIn('"status": "planned"', self.prompt())
                self.assertEqual(json.dumps(self.task, sort_keys=True), original)
                self.assertNotIn("coverage_proved", result)

    def test_required_and_supplied_structure_is_validated(self):
        malformed = [None, False, [], "coverage", {}, {"required": True},
                     {"required": True, "items": []}, {"items": None}, {"items": {}},
                     {"items": "cases"}, {"items": [None]}, {"items": [[]]}, {"items": [{}]}]
        malformed.extend({"required": value, "items": [self.item()]}
                         for value in (None, "true", 0, 1, []))
        for coverage in malformed:
            with self.subTest(coverage=coverage):
                self.task["coverage"] = coverage
                with self.assertRaisesRegex(ValueError, "coverage"):
                    self.prompt()

    def test_item_fields_and_cases_reject_missing_empty_or_malformed_values(self):
        for field in ("invariant", "check", "cases", "status"):
            bad_items = []
            missing = self.item()
            del missing[field]
            bad_items.append(missing)
            bad_items.extend(self.item(**{field: value}) for value in (None, "", "  ", 1, {}, []))
            if field == "cases":
                bad_items.extend(self.item(cases=value) for value in ("one", [""], [" "], [1], ["valid", None]))
            if field == "status":
                bad_items.extend(self.item(status=value) for value in ("passed", "complete", "Planned"))
            for item in bad_items:
                with self.subTest(field=field, item=item):
                    self.task["coverage"] = {"items": [item]}
                    with self.assertRaisesRegex(ValueError, "coverage"):
                        self.prompt()

    def test_proved_requires_evidence_and_unproved_requires_explicit_limitation(self):
        for status, field in (("proved", "evidence"), ("unproved", "limitation")):
            for updates in ({}, *({field: value} for value in (None, "", " ", 1, []))):
                with self.subTest(status=status, updates=updates):
                    self.task["coverage"] = {"items": [self.item(status=status, **updates)]}
                    with self.assertRaisesRegex(ValueError, "coverage"):
                        self.prompt()

    def test_optional_evidence_and_limitations_must_be_nonempty_strings(self):
        for field in ("evidence", "limitation"):
            for value in (None, "", " ", False, [], {}):
                with self.subTest(field=field, value=value):
                    self.task["coverage"] = {"items": [self.item(**{
                        "status": "unproved", "limitation": "Missing environment", field: value})]}
                    with self.assertRaisesRegex(ValueError, "coverage"):
                        self.prompt()

    def test_planned_case_cannot_claim_execution_evidence(self):
        self.task["coverage"] = {"items": [self.item(evidence="Claimed pass without running it")]}
        with self.assertRaisesRegex(ValueError, "coverage"):
            self.prompt()

    def test_mixed_statuses_and_failed_check_evidence_are_preserved(self):
        self.task["coverage"] = {"required": True, "items": [
            self.item(),
            self.item(cases=["settled zero with matching currency and no reservation"],
                      status="proved", evidence="test_settled_zero: passed on candidate abc"),
            self.item(status="unproved", evidence="focused check failed on candidate abc",
                      limitation="Unsettled transition still fails; remaining reservation unproved")
        ]}
        prompt = self.prompt()
        serialized = prompt.split("TASK CONTRACT\n", 1)[1].split("\nREPOSITORY INSTRUCTIONS\n", 1)[0]
        self.assertEqual(json.loads(serialized), self.task)
        self.assertIn("missing or unproved cases", prompt)

    def test_evidence_claim_is_not_read_executed_or_semantically_certified(self):
        self.task["coverage"] = {"items": [self.item(
            status="proved", evidence="claimed pass; missing.log; unrelated candidate") ]}
        # Structural validation cannot determine whether this claim proves the cases.
        with mock.patch.object(runner.subprocess, "Popen", side_effect=AssertionError("must not execute")):
            self.assertIn("does not prove semantic completeness", self.prompt())

    def test_invalid_coverage_fails_before_launch_logs_or_state_changes(self):
        self.task["coverage"] = {"required": True, "items": []}
        for role in ("implement", "review"):
            for dry_run in (False, True):
                with self.subTest(role=role, dry_run=dry_run):
                    with mock.patch.object(runner.subprocess, "Popen") as launch:
                        with self.assertRaisesRegex(ValueError, "coverage"):
                            self.execute(role, dry_run)
                        launch.assert_not_called()
                    self.assertFalse((self.root / "state").exists())
                    self.assertFalse((self.root / ".llm-output").exists())

    def test_valid_coverage_does_not_waive_jev_ownership_or_provider_controls(self):
        self.task["coverage"] = {"required": True, "items": [self.item()]}
        self.config["workflow"] = {"require_jev_evidence": True}
        for role in ("implement", "review"):
            with self.subTest(role=role):
                with self.assertRaisesRegex(ValueError, "jev"):
                    self.execute(role)
        self.config["workflow"]["require_jev_evidence"] = False
        self.task["owned_paths"] = ["../outside.py"]
        with self.assertRaisesRegex(ValueError, "[Oo]wned paths"):
            self.execute()
        self.task["owned_paths"] = []
        result, code = self.execute("review")
        self.assertEqual(code, 0)
        command = result["command"]
        self.assertEqual(command[command.index("--model") + 1], "claude-opus-5-6")
        self.assertEqual(command[command.index("--tools") + 1], "Read,Glob,Grep")
        self.assertIn("--strict-mcp-config", command)
        self.assertIn("--dangerously-skip-permissions", command)
        self.config["providers"]["claude"]["model"] = "sonnet"
        with self.assertRaisesRegex(ValueError, "pinned model"):
            self.execute("review")


class AntigravityQuotaTests(unittest.TestCase):
    """Persisted offline evidence, including old caches, drives every decision."""
    MODELS = {"flash": ([f"gemini-3.8-flash-{e}" for e in ("low", "medium", "high")]
                        + [f"gemini-helium-{e}" for e in ("low", "medium", "high", "xhigh")]
                        + [f"gemini-4-hydrogen-{e}" for e in ("low", "medium", "high", "xhigh")]
                        + [f"gemini-4-neon-{e}" for e in ("low", "medium", "high", "xhigh")]
                        + ["gemini-pro-orchestrator-neon"]),
              "claude": [f"claude-{m}-5-5-{e}" for m in ("opus", "sonnet") for e in ("low", "medium", "high")],
              "argon": [f"gemini-4-argon-{e}" for e in ("low", "medium", "high")]}
    ERROR = {"code": "QUOTA_EXHAUSTED", "message": "Individual quota reached. Please upgrade your subscription to increase your limits. Resets in 94h6m29s."}

    def setUp(self):
        self.root = Path(__file__).resolve().parent.parent / ".llm-output" / str(uuid.uuid4())
        self.root.mkdir(parents=True)
        self.config = {"providers": {"gemini": {"model": runner.GEMINI_IMPLEMENT_MODEL}}}

    def record(self, model, error=None, logs="offline-terminal"):
        with runner.provider_lock(self.root, 5, "quota.lock"):
            return runner.quota_record("gemini", error or self.ERROR, self.root, logs, self.config, model=model)

    def test_all_known_families_and_effort_variants_are_isolated(self):
        for family, models in self.MODELS.items():
            for model in models:
                with self.subTest(model=model):
                    state = self.record(model)
                    self.assertEqual((state["quota_scope"], state["model_family"]), ("model_family", family))
                    for other, variants in self.MODELS.items():
                        # Only this family's evidence exists in this fixture.
                        for variant in variants:
                            found, error = runner.quota_state(self.root, "gemini", variant)
                            self.assertIsNone(error)
                            self.assertEqual(found is not None, other == family)
                    self.assertEqual(runner.quota_state(self.root, "claude", "claude-opus-5-6"), (None, None))
            # Remove only this test's generated fixture before the next family.
            runner.quota_path(self.root, "gemini", family).unlink()

    def test_legacy_individual_cache_is_read_only_and_coexists_with_new_scopes(self):
        path = self.root / "gemini-quota.json"
        legacy = {"model": self.MODELS["flash"][1], "retry_at": time.time() + 400000,
                  "confirmed_error": self.ERROR, "error": self.ERROR, "reset_at": "2099-01-01T00:00:00Z"}
        path.write_text(json.dumps(legacy, indent=3))
        before = path.read_bytes()
        self.record(self.MODELS["claude"][0])
        self.assertIsNone(runner.quota_state(self.root, "gemini", self.MODELS["argon"][0])[0])
        # A manual report remains account-wide even if its message looks individual.
        account = self.record(self.MODELS["argon"][0], logs="operator")
        self.assertEqual(account["quota_scope"], "account")
        self.assertTrue((self.root / "gemini-account-quota.json").exists())
        for models in self.MODELS.values():
            for model in models:
                self.assertIsNotNone(runner.quota_state(self.root, "gemini", model)[0])
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(json.loads(path.read_bytes())["reset_at"], legacy["reset_at"])

    def test_legacy_unknown_generic_operator_and_conflicting_evidence_are_account_wide(self):
        base = {"model": self.MODELS["flash"][1], "retry_at": time.time() + 1000,
                "confirmed_error": self.ERROR}
        variants = [{"model": "gemini-future"}, {"confirmed_error": {"message": "Daily quota exhausted"}},
                    {"confirmed_error": "Individual quota reached"}, {"quota_scope": "account"},
                    {"provenance": "operator_report"}, {"error": {"message": "Weekly limit reached"}},
                    {"scope": "account"}, {"scope": "unknown"}, {"source_logs": "operator"},
                    {"confirmed_error": {**self.ERROR, "scope": "account"}},
                    {"confirmed_error": {**self.ERROR, "model": self.MODELS["argon"][0]}},
                    {"confirmed_error": {**self.ERROR, "code": "UNKNOWN_SCOPE"}},
                    {"confirmed_error": {"message": "Individual quota reached. Resets in 2h for the whole account"}},
                    {"confirmed_error": {"message": "Individual quota reached. Resets in an unknown time"}}]
        path = self.root / "gemini-quota.json"
        for change in variants:
            with self.subTest(change=change):
                path.write_text(json.dumps({**base, **change}))
                before = path.read_bytes()
                for models in self.MODELS.values():
                    state, error = runner.quota_state(self.root, "gemini", models[0])
                    self.assertIsNone(error)
                    self.assertEqual(state["quota_scope"], "account")
                self.assertEqual(path.read_bytes(), before)

    def test_direct_claude_subscription_limit_does_not_block_antigravity(self):
        path = self.root / "claude-quota.json"
        runner.write_json(path, {"model": "claude-opus-5-6", "retry_at": time.time()+1000})
        before = path.read_bytes()
        for models in self.MODELS.values():
            for model in models:
                self.assertEqual(runner.quota_state(self.root, "gemini", model), (None, None))
        self.record("claude-sonnet-5-5-medium")
        self.assertEqual(path.read_bytes(), before)

    def test_unknown_model_and_generic_terminal_record_account_wide(self):
        for model, error in (("unknown", self.ERROR), (self.MODELS["claude"][0], {"message": "Weekly limit reached"}),
                             (self.MODELS["argon"][0], {**self.ERROR, "quota_scope": "account"})):
            with self.subTest(model=model, error=error):
                state = self.record(model, error)
                self.assertEqual(state["quota_scope"], "account")
                for models in self.MODELS.values():
                    self.assertIsNotNone(runner.quota_state(self.root, "gemini", models[0])[0])

    def test_unlisted_gemini_ids_still_honor_other_family_limits(self):
        self.record(self.MODELS["argon"][0])
        for model in ("gemini-4-hydrogen", "gemini-4-hydrogen-max", "gemini-4-hydrogen-high-preview",
                      "gemini-helium", "gemini-helium-minimal", "gemini-helium-high-preview",
                      "gemini-4-helium-medium", "gemini-helium-max",
                      "gemini-4-neon", "gemini-4-neon-max", "gemini-4-neon-high-preview",
                      "gemini-pro-orchestrator-neon-high", "gemini-pro-orchestrator-neon-preview"):
            with self.subTest(model=model):
                self.assertIsNone(runner.individual_quota_family(model, self.ERROR))
                state, error = runner.quota_state(self.root, "gemini", model)
                self.assertIsNone(error)
                self.assertEqual(state["model_family"], "argon")
                recorded = self.record(model)
                self.assertEqual(recorded["quota_scope"], "account")
                runner.quota_path(self.root, "gemini").unlink()

    def test_corrupt_or_mismatched_scope_blocks_all_and_is_never_overwritten(self):
        cases = [("gemini-quota.json", '{"retry_at": NaN}'),
                 ("gemini-account-quota.json", "[]"),
                 ("gemini-claude-quota.json", "{"),
                 ("gemini-argon-quota.json", json.dumps({"retry_at": time.time()+1000, "quota_scope": "model_family",
                     "model_family": "argon", "model": self.MODELS["flash"][0], "error": self.ERROR})),
                 ("gemini-quota.json", json.dumps({"retry_at": time.time()+1000, "quota_scope": "unknown"}))]
        cases.append(("gemini-quota.json", json.dumps({"retry_at": time.time()+1000,
            "model": self.MODELS["flash"][0], "model_family": "argon", "error": self.ERROR})))
        for name, content in cases:
            with self.subTest(name=name, content=content):
                path = self.root / name
                path.write_text(content)
                for models in self.MODELS.values():
                    state, error = runner.quota_state(self.root, "gemini", models[0])
                    self.assertIsNone(state)
                    self.assertTrue(error)
                with self.assertRaisesRegex(ValueError, "Refusing to overwrite"):
                    self.record(self.MODELS["argon"][0])
                self.assertEqual(path.read_text(), content)
                path.unlink()

    def test_concurrent_family_updates_preserve_latest_retry_and_account_evidence(self):
        observed = time.time()
        legacy = self.root / "gemini-quota.json"
        runner.write_json(legacy, {"retry_at": observed+2000, "quota_scope": "account"})
        before = legacy.read_bytes()
        jobs = [(model, observed+seconds) for models in self.MODELS.values()
                for model, seconds in zip(models[:2], (3000, 5000))]
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(lambda job: self.record(job[0], {**self.ERROR, "reset_at": job[1]}), jobs))
        self.assertEqual(len(results), 6)
        for family, models in self.MODELS.items():
            state, error = runner.quota_state(self.root, "gemini", models[0])
            self.assertIsNone(error)
            self.assertEqual((state["retry_at"], state["reason"]), (observed+5000, "provider_reset"))
            retained = self.record(models[0], {**self.ERROR, "reset_at": observed+1000})
            self.assertEqual(retained["retry_at"], observed+5000)
        self.assertEqual(legacy.read_bytes(), before)

    def test_retained_longer_quota_reports_its_actual_path_and_scope(self):
        legacy = self.root / "gemini-quota.json"
        runner.write_json(legacy, {"model": self.MODELS["flash"][1], "retry_at": time.time()+400000,
                                   "error": self.ERROR})
        legacy_bytes = legacy.read_bytes()
        short = {"message": "Individual quota reached. Resets in 2h."}
        retained = self.record(self.MODELS["flash"][0], short)
        self.assertEqual((retained["quota_path"], retained["quota_scope"], retained["model_family"]),
                         (str(legacy), "model_family", "flash"))
        self.assertEqual(legacy.read_bytes(), legacy_bytes)

        family = self.record(self.MODELS["claude"][0])
        family_bytes = Path(family["quota_path"]).read_bytes()
        retained = self.record(self.MODELS["claude"][1], short)
        self.assertEqual((retained["quota_path"], retained["model_family"]),
                         (family["quota_path"], "claude"))
        self.assertEqual(Path(family["quota_path"]).read_bytes(), family_bytes)

        account = self.record(self.MODELS["argon"][0], logs="operator")
        account_path = self.root / "gemini-account-quota.json"
        self.assertEqual(account["quota_path"], str(account_path))
        account_bytes = account_path.read_bytes()
        config_path = self.root / "routing.json"
        runner.write_json(config_path, self.config)
        args = argparse.Namespace(provider="gemini", config=str(config_path), state_dir=str(self.root),
                                  reason="Operator observed account limit", reset_at=None)
        result, code = runner.cli_quota_set(args)
        self.assertEqual((code, result["quota_path"], result["quota"]["quota_scope"],
                          result["quota"]["model_family"]), (0, str(account_path), "account", None))
        self.assertEqual(account_path.read_bytes(), account_bytes)

    def test_expired_family_evidence_probes_without_clearing_other_scopes(self):
        state = self.record(self.MODELS["flash"][0])
        state["retry_at"] = time.time()-1
        path = runner.quota_path(self.root, "gemini", "flash")
        runner.write_json(path, state)
        before = path.read_bytes()
        found, error = runner.quota_state(self.root, "gemini", self.MODELS["flash"][2])
        self.assertIsNone(error)
        self.assertLess(found["retry_at"], time.time())
        self.record(self.MODELS["claude"][0])
        self.assertEqual(path.read_bytes(), before)
        # Unknown requested models cannot bypass any existing family evidence.
        self.assertIsNotNone(runner.quota_state(self.root, "gemini", "unknown")[0])


class ProviderTests(unittest.TestCase):
    def setUp(self):
        # Scratch is retained for inspection; never delete repository scratch files.
        self.root = Path(__file__).resolve().parent.parent / ".llm-output" / str(uuid.uuid4())
        self.root.mkdir(parents=True)
        self.task = self.root / "task.json"
        runner.write_json(self.task, {"objective": "Test", "acceptance_criteria": ["Done"],
                                     "owned_paths": [], "validation": [], "instructions_files": []})
        self.fake = self.root / "fake.py"
        self.fake.write_text("print('{\"status\":\"SUCCESS\",\"response\":\"Done\"}')", encoding="utf-8")
        self.config = self.root / "config.json"
        self.settings = {"providers": {
            "gemini": {"executable": [sys.executable, str(self.fake)], "model": "gemini-4-hydrogen-medium", "heartbeat_seconds": 0},
            "claude": {"executable": [sys.executable, str(self.fake)], "model": "claude-opus-5-6"}},
            "timeout_seconds": 5,
            "heartbeat_seconds": 0}
        self.args = argparse.Namespace(role="implement", workspace=str(self.root), task_file=str(self.task),
                                       config=str(self.config), state_dir=str(self.root / "state"), dry_run=False)

    def run_provider(self):
        runner.write_json(self.config, self.settings)
        return runner.execute(self.args)

    @property
    def pending_path(self):
        records = list((runner.workspace_state_dir(Path(self.args.state_dir), self.root) / "gemini-pending").glob("*.json"))
        return records[0] if records else runner.workspace_state_dir(Path(self.args.state_dir), self.root) / "gemini-pending.json"

    def task_for(self, name, owned_paths):
        path = self.root / (name + ".json")
        runner.write_json(path, {"objective": name, "acceptance_criteria": ["Done"],
                                 "owned_paths": owned_paths, "validation": [], "instructions_files": []})
        return path

    def require_london_zone(self):
        try:
            ZoneInfo("Europe/London")
        except ZoneInfoNotFoundError:
            self.skipTest("IANA timezone data unavailable; cooldown behavior is tested separately")

    def test_parallel_workspaces_for_both_providers(self):
        for role in ("implement", "review"):
            with self.subTest(role=role):
                workspaces = [self.root / (role + str(i)) for i in range(2)]
                for workspace in workspaces:
                    workspace.mkdir()
                markers = [workspace / "started" for workspace in workspaces]
                payload = ({"status": "SUCCESS", "response": "Done"} if role == "implement"
                           else {"type": "result", "subtype": "success", "is_error": False})
                self.fake.write_text(
                    "from pathlib import Path\nimport time\n"
                    "Path('started').touch()\n"
                    f"markers = {list(map(str, markers))!r}\n"
                    "deadline = time.monotonic() + 4\n"
                    "while not all(Path(p).exists() for p in markers):\n"
                    "    assert time.monotonic() < deadline, 'providers did not overlap'\n"
                    "    time.sleep(0.02)\n"
                    f"print({json.dumps(payload)!r})\n", encoding="utf-8")
                runner.write_json(self.config, self.settings)
                arguments = [argparse.Namespace(**{**vars(self.args), "role": role, "workspace": str(w)})
                             for w in workspaces]
                with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                    results = list(pool.map(runner.execute, arguments))
                self.assertEqual([(r["status"], code) for r, code in results],
                                 [("completed", 0), ("completed", 0)])

    def test_same_workspace_disjoint_claims_run_concurrently(self):
        self.fake.write_text(
            "from pathlib import Path\nimport os, time\n"
            "Path('started-'+str(os.getpid())).touch()\n"
            "deadline=time.monotonic()+4\n"
            "while len(list(Path('.').glob('started-*'))) < 2:\n"
            "    assert time.monotonic() < deadline, 'claims did not run concurrently'\n"
            "    time.sleep(.02)\n"
            "print('{\"status\":\"SUCCESS\",\"response\":\"Done\"}')", encoding="utf-8")
        runner.write_json(self.config, self.settings)
        first = argparse.Namespace(**{**vars(self.args), "task_file": str(self.task_for("one", ["src/a.py"]))})
        second = argparse.Namespace(**{**vars(self.args), "task_file": str(self.task_for("two", ["src/b.py"]))})
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(runner.execute, [first, second]))
        self.assertEqual([(result["status"], code) for result, code in results], [("completed", 0), ("completed", 0)])

    def test_overlapping_and_directory_claims_block(self):
        state = runner.workspace_state_dir(Path(self.args.state_dir), self.root) / "gemini-pending"
        state.mkdir(parents=True)
        runner.write_json(state / "running.json", {"status": "running", "workspace": str(self.root),
                                                    "owned_paths": ["src"], "logs": "old"})
        for paths in (["src/a.py"], ["src"]):
            with self.subTest(paths=paths):
                self.args.task_file = str(self.task_for("overlap" + str(len(paths)), paths))
                result, code = self.run_provider()
                self.assertEqual((result["status"], code), ("blocked_pending_run", 1))

    def test_malformed_legacy_pending_state_fails_closed(self):
        legacy = Path(self.args.state_dir) / "gemini-pending.json"
        legacy.parent.mkdir(parents=True)
        legacy.write_text("{", encoding="utf-8")

        result, code = self.run_provider()

        self.assertEqual((result["status"], code), ("blocked_pending_run", 1))
        self.assertEqual(result["pending"]["status"], "unreadable")
        self.assertFalse(result["fallback_authorized"])
        self.assertTrue(result["fallback_blocked_by_pending"])
        self.assertFalse((self.root / "started").exists())

    def test_pending_inventory_enumeration_failure_fails_closed(self):
        inventory = Path(self.args.state_dir) / "workspaces"
        inventory.mkdir(parents=True)
        real_iterdir = Path.iterdir

        def fail_inventory(path):
            if path == inventory:
                raise PermissionError("injected inventory failure")
            return real_iterdir(path)

        with mock.patch.object(Path, "iterdir", new=fail_inventory):
            result, code = self.run_provider()

        self.assertEqual((result["status"], code), ("blocked_pending_run", 1))
        self.assertEqual(result["pending"]["status"], "unreadable")
        self.assertFalse(result["fallback_authorized"])
        self.assertTrue(result["fallback_blocked_by_pending"])

    def test_unresolved_file_claim_allows_disjoint_file_and_blocks_same_file(self):
        state = runner.workspace_state_dir(Path(self.args.state_dir), self.root) / "gemini-pending"
        state.mkdir(parents=True)
        runner.write_json(state / "running.json", {"status": "running", "workspace": str(self.root),
                                                    "owned_paths": ["src/a.py"], "logs": "old"})
        self.args.task_file = str(self.task_for("disjoint", ["src/b.py"]))
        self.assertEqual(self.run_provider()[1], 0)
        self.args.task_file = str(self.task_for("same", ["src/a.py"]))
        self.assertEqual(self.run_provider()[0]["status"], "blocked_pending_run")

    def test_active_same_file_claim_blocks_second_run(self):
        self.fake.write_text(
            "from pathlib import Path\nimport time\nPath('started').touch()\n"
            "deadline = time.monotonic() + 4\n"
            "while not Path('release').exists():\n"
            "    assert time.monotonic() < deadline\n"
            "    time.sleep(.01)\n"
            "print('{\"status\":\"SUCCESS\",\"response\":\"Done\"}')", encoding="utf-8")
        runner.write_json(self.config, self.settings)
        task = self.task_for("same-active", ["src/a.py"])
        first = argparse.Namespace(**{**vars(self.args), "task_file": str(task)})
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            running = pool.submit(runner.execute, first)
            deadline = time.monotonic() + 3
            while not (self.root / "started").exists():
                self.assertLess(time.monotonic(), deadline)
                time.sleep(.01)
            second, code = runner.execute(first)
            (self.root / "release").touch()
            self.assertEqual((second["status"], code), ("blocked_pending_run", 1))
            self.assertEqual(running.result()[1], 0)

    def test_blocked_evidence_does_not_hold_claim_lock(self):
        state = runner.workspace_state_dir(Path(self.args.state_dir), self.root) / "gemini-pending"
        runner.write_json(state / "running.json", {"status": "running", "workspace": str(self.root),
                                                   "owned_paths": ["src/a.py"]})
        self.settings["lock_timeout_seconds"] = .1
        runner.write_json(self.config, self.settings)
        blocked_args = argparse.Namespace(**{**vars(self.args), "task_file": str(self.task_for("blocked", ["src/a.py"]))})
        free_args = argparse.Namespace(**{**vars(self.args), "task_file": str(self.task_for("free", ["src/b.py"]))})
        collecting, release = threading.Event(), threading.Event()
        real_finish = runner.finish

        def slow_finish(result, *args, **kwargs):
            if result.get("status") == "blocked_pending_run":
                collecting.set()
                self.assertTrue(release.wait(5))
            return real_finish(result, *args, **kwargs)

        with mock.patch.object(runner, "finish", side_effect=slow_finish):
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                blocked = pool.submit(runner.execute, blocked_args)
                try:
                    self.assertTrue(collecting.wait(3))
                    result, code = runner.execute(free_args)
                    self.assertEqual((result["status"], code), ("completed", 0))
                finally:
                    release.set()
                self.assertEqual(blocked.result()[0]["status"], "blocked_pending_run")

    def test_whole_workspace_claim_conflicts_with_parent_directory_both_directions(self):
        parent = self.root.parent
        self.assertTrue(runner.claims_overlap(self.root, [], parent, [str(parent)]))
        self.assertTrue(runner.claims_overlap(parent, [str(parent)], self.root, []))

    def test_glob_owned_path_rejected(self):
        for path in ("src/*.py", "src/?.py"):
            with self.subTest(path=path):
                self.args.task_file = str(self.task_for("glob", [path]))
                with self.assertRaisesRegex(ValueError, "literal paths"):
                    self.run_provider()

    def test_literal_bracketed_route_path_supported(self):
        self.args.task_file = str(self.task_for("route", ["app/[id]/page.tsx"]))
        result, code = self.run_provider()
        self.assertEqual((result["status"], code), ("completed", 0))

    def test_nested_workspace_same_file_claim_blocks(self):
        nested = self.root / "nested"
        nested.mkdir()
        state = runner.workspace_state_dir(Path(self.args.state_dir), self.root) / "gemini-pending"
        state.mkdir(parents=True)
        runner.write_json(state / "running.json", {"status": "running", "workspace": str(self.root),
                                                    "owned_paths": ["nested/file.py"], "logs": "old"})
        nested_task = self.task_for("nested", ["file.py"])
        runner.write_json(self.config, self.settings)
        result, code = runner.execute(argparse.Namespace(**{**vars(self.args), "workspace": str(nested), "task_file": str(nested_task)}))
        self.assertEqual((result["status"], code), ("blocked_pending_run", 1))

    def test_same_workspace_lock_blocks_second_run(self):
        self.settings["lock_timeout_seconds"] = 0.1
        with runner.provider_lock(Path(self.args.state_dir), 1):
            result, code = self.run_provider()
        self.assertEqual((result["status"], code), ("setup_error", 1))
        self.assertIn("lock is busy", result["error"])
        self.assertFalse(self.pending_path.exists())

    def test_claude_same_workspace_ignores_gemini_gates(self):
        self.args.role = "review"
        legacy = Path(self.args.state_dir) / "gemini-pending.json"
        legacy.parent.mkdir(parents=True)
        runner.write_json(legacy, {"status": "running"})
        self.fake.write_text(
            "from pathlib import Path\nimport time, uuid\n"
            "Path(str(uuid.uuid4()) + '.started').touch()\n"
            "deadline = time.monotonic() + 4\n"
            "while len(list(Path('.').glob('*.started'))) < 2:\n"
            "    assert time.monotonic() < deadline, 'reviews did not overlap'\n"
            "    time.sleep(0.02)\n"
            "print('{\"type\":\"result\",\"subtype\":\"success\",\"is_error\":false}')\n",
            encoding="utf-8")
        runner.write_json(self.config, self.settings)
        with runner.provider_lock(Path(self.args.state_dir), 1):
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(runner.execute, [self.args, self.args]))
        self.assertEqual([(r["status"], code) for r, code in results],
                         [("completed", 0), ("completed", 0)])

    def test_workspace_identity_normalizes_alias(self):
        self.assertEqual(runner.workspace_state_dir(Path(self.args.state_dir), self.root),
                         runner.workspace_state_dir(Path(self.args.state_dir), self.root / "child" / ".."))

    def test_unresolved_other_workspace_does_not_block(self):
        other = self.root.parent / ("other-" + uuid.uuid4().hex)
        pending = runner.workspace_state_dir(Path(self.args.state_dir), other) / "gemini-pending.json"
        pending.parent.mkdir(parents=True)
        runner.write_json(pending, {"status": "running", "workspace": str(other)})
        result, code = self.run_provider()
        self.assertEqual((result["status"], code), ("completed", 0))
        self.assertEqual(runner.read_json(pending)["status"], "running")

    def test_legacy_pending_scoped_and_preserved(self):
        legacy = Path(self.args.state_dir) / "gemini-pending.json"
        legacy.parent.mkdir(parents=True)
        for owner, expected in ((self.root.parent / ("other-" + uuid.uuid4().hex), "completed"), (self.root, "blocked_pending_run")):
            record = {"status": "running", "logs": str(owner / ".llm-output" / "agent-framework" / "old-run")}
            runner.write_json(legacy, record)
            result, code = self.run_provider()
            self.assertEqual(result["status"], expected)
            self.assertEqual(runner.read_json(legacy), record)
        for unknown in ({"status": "running"}, {}):
            runner.write_json(legacy, unknown)
            result, code = self.run_provider()
            self.assertEqual(result["status"], "blocked_pending_run")

    def test_quota_cache_shared_across_workspaces(self):
        self.fake_result({"error": {"code": "QUOTA_EXHAUSTED", "message": "Daily quota exhausted"}})
        self.assertEqual(self.run_provider()[1], 20)
        other = self.root / "other"
        other.mkdir()
        self.args.workspace = str(other)
        self.settings["providers"]["gemini"]["executable"] = "not-a-real-program"
        result, code = self.run_provider()
        self.assertEqual(code, 20)
        self.assertTrue(result["cached"])

    def fake_result(self, payload, code=1):
        self.fake.write_text(f"import sys\nprint({json.dumps(json.dumps(payload))})\nsys.exit({code})", encoding="utf-8")

    def test_success_and_evidence(self):
        result, code = self.run_provider()
        self.assertEqual((result["status"], code), ("completed", 0))
        self.assertTrue(Path(result["evidence"]["status"]).exists())

    def test_gemini_stream_progress_is_compact_and_terminal_result_completes(self):
        events = [
            {"event": "init", "conversation_id": "conversation-1",
             "init": {"model": "gemini-4-hydrogen-medium", "tools": ["view_file"]}},
            {"event": "step_update", "step_update": {"conversation_id": "conversation-1",
             "step_index": 1, "state": "ACTIVE", "step_type": "tool", "tool_name": "view_file",
             "tool_info": {"parameters": {"AbsolutePath": "secret-path"}}}},
            {"event": "step_update", "step_update": {"conversation_id": "conversation-1",
             "step_index": 1, "state": "DONE", "step_type": "tool", "tool_name": "view_file",
             "duration_seconds": .01, "tool_info": {"output": "secret-output"}}},
            {"event": "result", "result": {"conversation_id": "conversation-1", "status": "SUCCESS",
             "response": "Done", "duration_seconds": .1,
             "usage": {"input_tokens": 10, "output_tokens": 2, "thinking_tokens": 1,
                       "cache_read_tokens": 0, "total_tokens": 13}}},
        ]
        self.fake.write_text(
            "import json, time\n"
            f"events = {events!r}\n"
            "for event in events:\n"
            "    print(json.dumps(event), flush=True)\n"
            "    time.sleep(.025)\n",
            encoding="utf-8")
        self.settings["providers"]["gemini"]["heartbeat_seconds"] = .01

        result, code = self.run_provider()

        self.assertEqual((result["status"], code), ("completed", 0))
        self.assertTrue(result["stream_terminal_seen"])
        progress = runner.read_json(result["progress_path"])
        self.assertEqual(progress["adapter_state"], "finished")
        self.assertEqual(progress["stream_event_count"], 4)
        self.assertEqual(progress["completed_step_count"], 1)
        self.assertEqual(progress["terminal"]["status"], "SUCCESS")
        self.assertEqual(progress["usage"]["total_tokens"], 13)
        compact = json.dumps(progress)
        self.assertNotIn("secret-path", compact)
        self.assertNotIn("secret-output", compact)
        self.assertNotIn('"response"', compact)
        heartbeat = runner.read_json(Path(result["logs"]) / "heartbeat.json")
        self.assertEqual(heartbeat["progress"]["stream_event_count"], 4)

    def test_gemini_stream_intermediate_error_does_not_override_terminal_success(self):
        events = [
            {"event": "error", "error": {"code": "TRANSIENT", "message": "recovered"}},
            {"event": "result", "result": {"status": "SUCCESS", "response": "Done"}},
        ]
        self.fake.write_text(
            "import json\n"
            f"events = {events!r}\n"
            "for event in events: print(json.dumps(event), flush=True)\n",
            encoding="utf-8")
        result, code = self.run_provider()
        self.assertEqual((result["status"], code), ("completed", 0))

    def test_gemini_stream_intermediate_quota_does_not_override_other_terminal_error(self):
        events = [
            {"event": "error", "error": {"code": "QUOTA_EXHAUSTED", "message": "Daily quota exhausted"}},
            {"event": "result", "result": {"status": "ERROR", "response": "Invalid model"}},
        ]
        self.fake.write_text(
            "import json\n"
            f"events = {events!r}\n"
            "for event in events: print(json.dumps(event), flush=True)\n",
            encoding="utf-8")
        result, code = self.run_provider()
        self.assertEqual((result["status"], code), ("provider_error", 1))
        self.assertFalse((self.root / "state" / "gemini-quota.json").exists())

    def test_gemini_stream_without_terminal_result_stays_uncertain(self):
        event = {"event": "step_update", "step_update": {
            "step_index": 1, "state": "DONE", "step_type": "tool", "tool_name": "view_file"}}
        self.fake.write_text(f"import json\nprint(json.dumps({event!r}), flush=True)\n", encoding="utf-8")
        result, code = self.run_provider()
        self.assertEqual((result["status"], code), ("uncertain_exit", 1))
        self.assertFalse(result["fallback_authorized"])
        self.assertTrue(result["fallback_blocked_by_pending"])
        self.assertEqual(runner.read_json(self.pending_path)["status"], "uncertain_exit")

    def test_gemini_stream_non_event_json_is_not_terminal(self):
        lines = [
            {"event": "init", "conversation_id": "conversation-1", "init": {"model": "gemini-4-hydrogen-medium"}},
            {"error": {"code": "TRANSIENT", "message": "not a terminal event"}},
        ]
        self.fake.write_text(
            "import json\n"
            f"lines = {lines!r}\n"
            "for line in lines: print(json.dumps(line), flush=True)\n",
            encoding="utf-8")
        result, code = self.run_provider()
        self.assertEqual((result["status"], code), ("uncertain_exit", 1))
        self.assertFalse(result["fallback_authorized"])

    def test_gemini_stream_non_event_json_after_result_cannot_replace_terminal(self):
        lines = [
            {"event": "result", "result": {"status": "SUCCESS", "response": "Done"}},
            {"status": "ERROR", "response": "late diagnostic"},
        ]
        self.fake.write_text(
            "import json\n"
            f"lines = {lines!r}\n"
            "for line in lines: print(json.dumps(line), flush=True)\n",
            encoding="utf-8")
        result, code = self.run_provider()
        self.assertEqual((result["status"], code), ("completed", 0))
        progress = runner.read_json(result["progress_path"])
        self.assertEqual(progress["last_event"]["event"], "unknown")
        self.assertEqual(progress["terminal"]["status"], "SUCCESS")

    def test_gemini_stream_malformed_result_with_stderr_stays_uncertain(self):
        event = {"event": "result", "result": None}
        self.fake.write_text(
            "import json, sys\n"
            f"print(json.dumps({event!r}), flush=True)\n"
            "print('Error: Daily quota exhausted', file=sys.stderr, flush=True)\n"
            "sys.exit(1)\n",
            encoding="utf-8")
        result, code = self.run_provider()
        self.assertEqual((result["status"], code), ("uncertain_exit", 1))
        self.assertTrue(result["stream_terminal_seen"])
        self.assertFalse(result["fallback_authorized"])
        self.assertTrue(result["fallback_blocked_by_pending"])
        self.assertEqual(runner.read_json(self.pending_path)["status"], "uncertain_exit")
        self.assertFalse((self.root / "state" / "gemini-quota.json").exists())

    def test_gemini_progress_rejects_untyped_or_content_like_labels(self):
        state = runner.new_gemini_progress_state()
        event = {"event": "step_update", "conversation_id": {"secret": "conversation-secret"},
                 "step_update": {"step_index": 2, "step_type": {"secret": "type-secret"},
                                 "state": ["state-secret"],
                                 "tool_name": "tool name containing output-secret"}}
        runner.update_gemini_progress(state, event, "2026-09-16T00:00:00Z")
        compact = json.dumps(runner.gemini_progress_snapshot(
            state, time.time(), time.monotonic(), "running"))
        self.assertNotIn("secret", compact)
        self.assertNotIn("tool_name", compact)
        self.assertEqual(state["last_event"]["step_type"], "unknown")
        self.assertEqual(state["last_event"]["step_state"], "unknown")
        unknown_event = runner.compact_gemini_event({"event": {"secret": "event-secret"}})
        unknown_status = runner.compact_gemini_event(
            {"event": "result", "result": {"status": {"secret": "status-secret"}}})
        self.assertEqual(unknown_event, {"event": "unknown", "summary": "unknown"})
        self.assertEqual(unknown_status["status"], "unknown")
        self.assertNotIn("secret", json.dumps([unknown_event, unknown_status]))

    def test_gemini_stream_init_then_plain_stderr_quota_is_cached(self):
        init = {"event": "init", "conversation_id": "conversation-1", "init": {"model": "gemini-4-hydrogen-medium"}}
        self.fake.write_text(
            "import json, sys\n"
            f"print(json.dumps({init!r}), flush=True)\n"
            "print('Error: Daily quota exhausted', file=sys.stderr, flush=True)\n"
            "sys.exit(1)\n",
            encoding="utf-8")
        result, code = self.run_provider()
        self.assertEqual((result["status"], code), ("fallback_required", 20))
        self.assertTrue((self.root / "state" / "gemini-quota.json").exists())

    def test_gemini_stream_init_then_json_stderr_failure_is_terminal(self):
        init = {"event": "init", "conversation_id": "conversation-1", "init": {"model": "gemini-4-hydrogen-medium"}}
        failure = {"status": "ERROR", "response": "Invalid model"}
        self.fake.write_text(
            "import json, sys\n"
            f"print(json.dumps({init!r}), flush=True)\n"
            f"print(json.dumps({failure!r}), file=sys.stderr, flush=True)\n"
            "sys.exit(1)\n",
            encoding="utf-8")
        result, code = self.run_provider()
        self.assertEqual((result["status"], code), ("provider_error", 1))
        self.assertEqual(runner.read_json(self.pending_path)["status"], "resolved")

    def test_gemini_stream_terminal_quota_error_uses_existing_fallback(self):
        event = {"event": "result", "result": {
            "status": "ERROR", "response": "Daily quota exhausted"}}
        self.fake.write_text(f"import json\nprint(json.dumps({event!r}), flush=True)\n", encoding="utf-8")
        result, code = self.run_provider()
        self.assertEqual((result["status"], code), ("fallback_required", 20))
        self.assertTrue(result["stream_terminal_seen"])

    def test_gemini_stream_blocked_is_terminal_failure(self):
        event = {"event": "result", "result": {"status": "BLOCKED", "response": "Needs input"}}
        self.fake.write_text(f"import json\nprint(json.dumps({event!r}), flush=True)\n", encoding="utf-8")
        result, code = self.run_provider()
        self.assertEqual((result["status"], code), ("provider_error", 1))
        self.assertFalse(result.get("fallback_blocked_by_pending", False))
        self.assertEqual(runner.read_json(self.pending_path)["status"], "resolved")

    def test_progress_stderr_failure_does_not_change_provider_outcome(self):
        event = {"event": "result", "result": {"status": "SUCCESS", "response": "Done"}}
        self.fake.write_text(f"import json\nprint(json.dumps({event!r}), flush=True)\n", encoding="utf-8")
        with mock.patch.object(runner, "emit_gemini_progress", side_effect=OSError("stderr closed")):
            result, code = self.run_provider()
        self.assertEqual((result["status"], code), ("completed", 0))
        self.assertEqual(result["progress_error"], "stderr closed")

    def test_terminal_progress_is_relayed_when_child_finishes_before_first_read(self):
        event = {"event": "result", "result": {"status": "SUCCESS", "response": "Done"}}
        self.fake.write_text(f"import json\nprint(json.dumps({event!r}), flush=True)\n", encoding="utf-8")
        real_popen = subprocess.Popen

        def finished_popen(*args, **kwargs):
            process = real_popen(*args, **kwargs)
            process.wait(timeout=30)
            return process

        with mock.patch.object(runner.subprocess, "Popen", side_effect=finished_popen), \
                mock.patch.object(runner, "emit_gemini_progress") as emit:
            result, code = self.run_provider()
        self.assertEqual((result["status"], code), ("completed", 0))
        self.assertEqual(emit.call_count, 1)

    def test_progress_relay_is_throttled_but_terminal_is_always_emitted(self):
        state = runner.new_gemini_progress_state()
        active = {"stream_event_count": 1, "completed_step_count": 0,
                  "last_event": {"event": "step_update", "step_state": "ACTIVE", "summary": "tool view_file ACTIVE"}}
        terminal = {"stream_event_count": 2, "completed_step_count": 1,
                    "last_event": {"event": "result", "summary": "terminal SUCCESS"}}
        result = {}
        with mock.patch.object(runner, "emit_gemini_progress") as emit:
            runner.maybe_emit_gemini_progress(result, state, active)
            runner.maybe_emit_gemini_progress(result, state, active)
            runner.maybe_emit_gemini_progress(result, state, terminal)
        self.assertEqual(emit.call_count, 2)

    def test_incremental_progress_handles_utf8_split_across_polls(self):
        output = self.root / "stream-output"
        output.mkdir()
        payload = json.dumps({"event": "result", "result": {
            "status": "SUCCESS", "response": "café"}}, ensure_ascii=False).encode("utf-8") + b"\n"
        split = payload.index("é".encode("utf-8")) + 1
        (output / "stdout.log").write_bytes(payload[:split])
        state = runner.new_gemini_progress_state()
        started_wall, started_monotonic = time.time(), time.monotonic()
        first, count = runner.refresh_gemini_progress(output, state, started_wall, started_monotonic)
        self.assertEqual(count, 0)
        with (output / "stdout.log").open("ab") as stream:
            stream.write(payload[split:])
        final, count = runner.refresh_gemini_progress(
            output, state, started_wall, started_monotonic, adapter_state="finished", final=True)
        self.assertEqual(count, 1)
        self.assertEqual(final["terminal"]["status"], "SUCCESS")

    def test_actual_agy_denied_read_is_not_success(self):
        self.fake_result({"status": "SUCCESS", "response": "", "denied_actions": [{"action": "read_file", "display_name": "ViewFile"}]}, 0)
        result, code = self.run_provider()
        self.assertEqual((result["status"], code), ("permission_denied", 1))
        self.assertFalse((self.root / "state" / "gemini-quota.json").exists())
        self.args.dry_run = True
        result, code = self.run_provider()
        self.assertEqual(result["command"][result["command"].index("--add-dir") + 1], str(self.root))
        self.assertIn("--dangerously-skip-permissions", result["command"])
        self.assertNotIn("--sandbox", result["command"])

    def test_claude_permission_denial_is_not_success(self):
        self.args.role = "review"
        self.fake_result({"type": "result", "subtype": "success", "is_error": False, "permission_denials": [{"tool_name": "Read"}]}, 0)
        result, code = self.run_provider()
        self.assertEqual((result["status"], code), ("permission_denied", 1))

    def test_quota_and_cached_fallback_without_spawn(self):
        self.fake_result({"error": {"code": "QUOTA_EXHAUSTED", "message": "Daily quota exhausted"}})
        first, code = self.run_provider()
        self.assertEqual(code, 20)
        self.assertFalse(first["cached"])
        self.assertEqual(first["fallback"], {"model": "gpt-6.3-astra", "effort": "low"})
        self.settings["providers"]["gemini"]["executable"] = "not-a-real-program"
        second, code = self.run_provider()
        self.assertEqual(code, 20)
        self.assertTrue(second["cached"])

    def test_gemini_quota_fallback_direct_to_luna_with_legacy_deepseek_configurations(self):
        """Gemini quota fallback unconditionally routes directly to gpt-6.3-astra low across enabled, disabled, and missing DeepSeek configs."""
        expected_fallback = {"model": "gpt-6.3-astra", "effort": "low"}

        # 1. Direct unit test of runner.quota_fallback with legacy config variations
        configs = [
            # enabled legacy deepseek
            {"providers": {"gemini": {}, "deepseek": {"enabled": True, "model": "deepseek-flash"}}},
            # disabled legacy deepseek
            {"providers": {"gemini": {}, "deepseek": {"enabled": False, "model": "deepseek-flash"}}},
            # missing deepseek
            {"providers": {"gemini": {}, "claude": {}}},
            # None config
            None,
        ]
        for cfg in configs:
            with self.subTest(config=cfg):
                self.assertEqual(runner.quota_fallback("gemini", cfg), expected_fallback)

        # 2. End-to-end provider run with simulated quota exhaustion across legacy config states
        self.fake_result({"error": {"code": "QUOTA_EXHAUSTED", "message": "Daily quota exhausted"}})

        # 2a. Legacy DeepSeek enabled
        self.settings["providers"]["deepseek"] = {
            "enabled": True,
            "executable": [sys.executable, str(self.fake)],
            "model": "deepseek-flash",
        }
        res_enabled, code_enabled = self.run_provider()
        self.assertEqual(code_enabled, 20)
        self.assertEqual(res_enabled["status"], "fallback_required")
        self.assertEqual(res_enabled["fallback"], expected_fallback)

        # Clear quota file between runs
        quota_file = self.root / "state" / "gemini-quota.json"
        if quota_file.exists():
            quota_file.unlink()

        # 2b. Legacy DeepSeek disabled
        self.settings["providers"]["deepseek"]["enabled"] = False
        res_disabled, code_disabled = self.run_provider()
        self.assertEqual(code_disabled, 20)
        self.assertEqual(res_disabled["status"], "fallback_required")
        self.assertEqual(res_disabled["fallback"], expected_fallback)

        if quota_file.exists():
            quota_file.unlink()

        # 2c. DeepSeek missing
        self.settings["providers"].pop("deepseek", None)
        res_missing, code_missing = self.run_provider()
        self.assertEqual(code_missing, 20)
        self.assertEqual(res_missing["status"], "fallback_required")
        self.assertEqual(res_missing["fallback"], expected_fallback)

    def test_plain_terminal_quota_fallback(self):
        self.fake.write_text("import sys\nprint('Error: daily usage limit reached',file=sys.stderr)\nsys.exit(1)", encoding="utf-8")
        result, code = self.run_provider()
        self.assertEqual((result["status"], code), ("fallback_required", 20))
        self.assertEqual(result["fallback"]["effort"], "low")

    def test_transient_stderr_not_fallback(self):
        self.fake.write_text("import sys\nprint('Error: 429 Too many requests',file=sys.stderr)\nsys.exit(1)", encoding="utf-8")
        result, code = self.run_provider()
        self.assertEqual((result["status"], code), ("uncertain_exit", 1))
        self.assertFalse((self.root / "state" / "gemini-quota.json").exists())

    def test_plain_error_classifier_rejects_ambiguous_output(self):
        self.assertIsNone(runner.plain_terminal_error("Error: quota exhausted", 0))
        self.assertIsNone(runner.plain_terminal_error("Agent says: Error: quota exhausted", 1))
        self.assertIsNone(runner.plain_terminal_error("Session continuing\nError: quota exhausted", 1))
        self.assertIsNone(runner.plain_terminal_error("Error: quota exceeded", 1))
        self.assertIsNone(runner.plain_terminal_error("Error: quota exhausted", 1))

    def test_rate_quota_message_never_falls_back(self):
        for error_code in ("RESOURCE_EXHAUSTED", "429", "QUOTA_EXCEEDED", "QUOTA_EXHAUSTED"):
            with self.subTest(error_code=error_code):
                self.fake_result({"error": {"code": error_code, "message": "quota exceeded for requests per minute"}})
                result, code = self.run_provider()
                self.assertEqual((result["status"], code), ("provider_error", 1))
                self.assertFalse((self.root / "state" / "gemini-quota.json").exists())

    def test_success_with_ancillary_quota_error_does_not_fallback(self):
        self.fake.write_text("import sys\nprint('{\"status\":\"SUCCESS\",\"response\":\"Done\"}')\nprint('{\"error\":{\"code\":\"QUOTA_EXHAUSTED\",\"message\":\"daily quota exhausted\"}}',file=sys.stderr)", encoding="utf-8")
        result, code = self.run_provider()
        self.assertEqual((result["status"], code), ("provider_error", 1))
        self.assertFalse((self.root / "state" / "gemini-quota.json").exists())

    def test_auth_invalid_model_throttling_do_not_fallback(self):
        for payload in ({"is_error": True, "subtype": "success", "result": "Not logged in · Please run /login"},
                        {"error": {"code": "MODEL_NOT_FOUND", "message": "Invalid model"}},
                        {"error": {"code": "RESOURCE_EXHAUSTED", "message": "Too many requests"}}):
            with self.subTest(payload=payload):
                self.fake_result(payload)
                result, code = self.run_provider()
                self.assertEqual((result["status"], code), ("provider_error", 1))
                self.assertFalse((self.root / "state" / "gemini-quota.json").exists())

    def test_success_text_cannot_poison_quota(self):
        self.fake_result({"status": "SUCCESS", "response": "quota exhausted QUOTA_EXHAUSTED"}, 0)
        result, code = self.run_provider()
        self.assertEqual(code, 0)
        self.assertEqual(result["status"], "completed")

    def test_agy_failure_envelope_with_zero_exit(self):
        self.fake_result({"status": "ERROR", "response": "Invalid model"}, 0)
        result, code = self.run_provider()
        self.assertEqual((result["status"], code), ("provider_error", 1))

    def test_timeout(self):
        self.fake.write_text("import time\ntime.sleep(30)", encoding="utf-8")
        self.settings["timeout_seconds"] = 0.2
        self.settings["providers"]["gemini"]["termination_grace_seconds"] = 0
        result, code = self.run_provider()
        self.assertEqual((result["status"], code), ("timeout", 1))
        self.assertEqual(runner.read_json(self.pending_path)["status"], "timeout")
        progress = runner.read_json(Path(result["progress_path"]))
        self.assertEqual(progress["adapter_state"], "timeout")
        self.assertTrue(result["cleanup"]["attempted"])
        result, code = self.run_provider()
        self.assertEqual(result["status"], "blocked_pending_run")

    def test_gemini_command_uses_stream_json_soft_timeout_and_provider_log(self):
        self.settings["providers"]["gemini"].update(timeout_seconds=7, termination_grace_seconds=3)
        self.args.dry_run = True
        result, code = self.run_provider()
        self.assertEqual(code, 0)
        command = result["command"]
        self.assertEqual(command[command.index("--output-format") + 1], "stream-json")
        self.assertEqual(command[command.index("--print-timeout") + 1], "7.0s")
        self.assertEqual(Path(command[command.index("--log-file") + 1]).name, "provider.log")
        self.assertEqual(result["outer_timeout_seconds"], 10)

    def test_nonfinite_provider_timing_rejected(self):
        for key, value in (("timeout_seconds", "NaN"), ("termination_grace_seconds", "Infinity"), ("heartbeat_seconds", "-Infinity")):
            with self.subTest(key=key):
                self.settings["providers"]["gemini"][key] = value
                with self.assertRaises(ValueError):
                    self.run_provider()
                self.settings["providers"]["gemini"].pop(key)
        self.settings["providers"]["gemini"].update(timeout_seconds=1e308, termination_grace_seconds=1e308)
        with self.assertRaises(ValueError):
            self.run_provider()

    def test_provider_timing_default_is_gemini_specific(self):
        config = {"providers": {
            "gemini": {"model": "gemini-4-hydrogen-medium"},
            "claude": {"model": "claude-opus-5-6"},
            "deepseek": {"model": "deepseek-flash"},
        }}
        self.assertEqual(runner.provider_timing(config, "gemini")[0], 3600)
        self.assertEqual(runner.provider_timing(config, "claude")[0], 1800)
        self.assertEqual(runner.provider_timing(config, "deepseek")[0], 1800)
        self.assertEqual(runner.provider_timing(config, "gemini")[2], 60)
        self.assertEqual(runner.provider_timing(config, "claude")[2], 60)
        self.assertEqual(runner.provider_timing(config, "deepseek")[2], 60)

    def test_packaged_global_timeout_remains_authoritative_for_claude_and_deepseek(self):
        config = {"timeout_seconds": 900, "providers": {
            "claude": {"model": "claude-opus-5-6"},
            "deepseek": {"model": "deepseek-flash"},
        }}
        self.assertEqual(runner.provider_timing(config, "claude")[0], 900)
        self.assertEqual(runner.provider_timing(config, "deepseek")[0], 900)

    def test_positive_heartbeat_interval_is_clamped_to_safe_minimum(self):
        config = {"providers": {
            "gemini": {"model": "gemini-4-hydrogen-medium", "heartbeat_seconds": 0.01},
        }}
        self.assertEqual(
            runner.provider_timing(config, "gemini")[2],
            runner.MIN_HEARTBEAT_SECONDS)
        config["providers"]["gemini"]["heartbeat_seconds"] = 0
        self.assertEqual(runner.provider_timing(config, "gemini")[2], 0)

    def test_exit_within_termination_grace_is_not_killed(self):
        self.fake.write_text("import time\ntime.sleep(.16)\nprint('{\\\"status\\\":\\\"SUCCESS\\\",\\\"response\\\":\\\"Done\\\"}')", encoding="utf-8")
        self.settings["providers"]["gemini"].update(timeout_seconds=.05, termination_grace_seconds=.3, heartbeat_seconds=.02)
        result, code = self.run_provider()
        self.assertEqual((result["status"], code), ("completed", 0))
        heartbeat = runner.read_json(Path(result["logs"]) / "heartbeat.json")
        self.assertEqual(heartbeat["state"], "finished")
        self.assertIn("process_alive", heartbeat)

    def test_cleanup_failure_does_not_mask_timeout(self):
        self.fake.write_text("import time\ntime.sleep(30)", encoding="utf-8")
        self.settings["providers"]["gemini"].update(timeout_seconds=.05, termination_grace_seconds=0)
        captured = []
        def fail_without_stopping(process, **kwargs):
            captured.append(process)
            raise OSError("cleanup failed")
        try:
            with mock.patch.object(runner, "stop_process", side_effect=fail_without_stopping):
                result, code = self.run_provider()
        finally:
            for process in captured:
                if process.poll() is None:
                    process.kill()
                process.wait(timeout=1)
        self.assertEqual((result["status"], code), ("timeout", 1))
        self.assertEqual(result["cleanup"]["error"], "cleanup failed")
        self.assertTrue(result["cleanup"]["process_alive_after_cleanup"])
        self.assertFalse(result["cleanup"]["local_process_stopped"])
        self.assertIn("cessation is unconfirmed", result["error"])
        self.assertNotIn("tree stopped", result["error"])

    def test_windows_taskkill_failure_records_descendant_risk_without_claiming_tree_stop(self):
        process = mock.Mock(pid=123)
        process.poll.side_effect = [None, None, None]
        with mock.patch.object(runner.os, "name", "nt"), mock.patch.object(runner.subprocess, "run", side_effect=OSError("taskkill denied")):
            evidence = runner.stop_process(process)
        self.assertTrue(evidence["tree_termination_attempted"])
        self.assertIn("taskkill_error", evidence["tree_termination_outcome"])
        self.assertFalse(evidence["tree_cessation_verified"])
        self.assertFalse(evidence["direct_process_stopped"])

    def test_cli_heartbeat_keeps_stdout_single_json(self):
        self.fake.write_text("import time\ntime.sleep(.12)\nprint('{\\\"status\\\":\\\"SUCCESS\\\",\\\"response\\\":\\\"Done\\\"}')", encoding="utf-8")
        self.settings["providers"]["gemini"].update(timeout_seconds=1, heartbeat_seconds=.02)
        runner.write_json(self.config, self.settings)
        command = [sys.executable, str(Path(runner.__file__).resolve()), "implement", "--workspace", str(self.root),
                   "--task-file", str(self.task), "--config", str(self.config), "--state-dir", str(self.root / "state")]
        run = subprocess.run(command, capture_output=True, text=True, timeout=5)
        self.assertEqual(run.returncode, 0)
        self.assertEqual(json.loads(run.stdout)["status"], "completed")
        self.assertIn("local_process_alive=", run.stderr)
        self.assertNotIn("adapter heartbeat", run.stdout)

    def test_post_launch_state_failure_stops_child_and_blocks_retry(self):
        self.fake.write_text("import time\ntime.sleep(30)", encoding="utf-8")
        self.settings["providers"]["gemini"]["termination_grace_seconds"] = 0
        spawned = []
        real_popen, real_write = runner.subprocess.Popen, runner.write_json

        def track_spawn(*args, **kwargs):
            process = real_popen(*args, **kwargs)
            if str(self.fake) in args[0]:
                spawned.append(process)
            return process

        def fail_running_write(path, data):
            if Path(path).parent.name == "gemini-pending" and data.get("status") == "running":
                raise PermissionError("Injected post-launch write failure")
            return real_write(path, data)

        with mock.patch.object(runner.subprocess, "Popen", side_effect=track_spawn), mock.patch.object(runner, "write_json", side_effect=fail_running_write):
            result, code = self.run_provider()
        self.assertEqual((result["status"], code), ("setup_error", 1))
        self.assertFalse(result["fallback_authorized"])
        self.assertTrue(result["fallback_blocked_by_pending"])
        self.assertEqual(len(spawned), 1)
        self.assertIsNotNone(spawned[0].poll())
        self.assertEqual(runner.read_json(self.pending_path)["status"], "launching")
        result, code = self.run_provider()
        self.assertEqual(result["status"], "blocked_pending_run")

    def test_post_exit_log_read_failure_keeps_fallback_blocked(self):
        real_read_tail = runner.read_text_tail

        def fail_stdout_read(path, *args, **kwargs):
            if Path(path).name == "stdout.log":
                raise OSError("Injected stdout read failure")
            return real_read_tail(path, *args, **kwargs)

        with mock.patch.object(runner, "read_text_tail", new=fail_stdout_read):
            result, code = self.run_provider()
        self.assertEqual((result["status"], code), ("setup_error", 1))
        self.assertFalse(result["fallback_authorized"])
        self.assertTrue(result["fallback_blocked_by_pending"])
        self.assertEqual(runner.read_json(self.pending_path)["status"], "running")
        retry, _ = self.run_provider()
        self.assertEqual(retry["status"], "blocked_pending_run")

    def test_pending_resolution_write_failure_keeps_fallback_blocked(self):
        real_write_json = runner.write_json

        def fail_resolved_write(path, data):
            if Path(path).parent.name == "gemini-pending" and data.get("status") == "resolved":
                raise PermissionError("Injected pending resolution failure")
            return real_write_json(path, data)

        with mock.patch.object(runner, "write_json", side_effect=fail_resolved_write):
            result, code = self.run_provider()
        self.assertEqual((result["status"], code), ("setup_error", 1))
        self.assertFalse(result["fallback_authorized"])
        self.assertTrue(result["fallback_blocked_by_pending"])
        self.assertEqual(runner.read_json(self.pending_path)["status"], "running")
        retry, _ = self.run_provider()
        self.assertEqual(retry["status"], "blocked_pending_run")

    def test_launch_failure_resolves_pending(self):
        self.settings["providers"]["gemini"]["executable"] = "not-a-real-program"
        result, code = self.run_provider()
        self.assertEqual(result["status"], "setup_error")
        self.assertEqual(runner.read_json(self.pending_path)["status"], "resolved")

    def test_malformed_success_rejected(self):
        self.fake.write_text("print('')", encoding="utf-8")
        result, code = self.run_provider()
        self.assertEqual((result["status"], code), ("uncertain_exit", 1))
        self.assertTrue(result["fallback_blocked_by_pending"])
        result, code = self.run_provider()
        self.assertEqual(result["status"], "blocked_pending_run")

    def test_long_prompt_written_to_file(self):
        task = runner.read_json(self.task)
        task["objective"] = "x" * 40000
        runner.write_json(self.task, task)
        self.fake.write_text("import sys\nassert max(map(len,sys.argv)) < 10000\nprint('{\"status\":\"SUCCESS\",\"response\":\"Done\"}')", encoding="utf-8")
        result, code = self.run_provider()
        self.assertEqual(code, 0)
        self.assertGreater((Path(result["logs"]) / "prompt.txt").stat().st_size, 40000)

    def test_review_restricted_tools_and_pinned_model(self):
        self.args.role = "review"
        self.args.dry_run = True
        result, code = self.run_provider()
        command = result["command"]
        self.assertEqual(code, 0)
        self.assertEqual(command[command.index("--tools") + 1], "Read,Glob,Grep")
        self.assertIn("--dangerously-skip-permissions", command)
        self.assertIn("--safe-mode", command)
        self.assertNotIn("--restricted", command)
        self.assertNotIn("--permission-mode", command)
        self.assertNotIn("--permission-prompts", command)
        self.assertIn("--strict-mcp-config", command)
        self.assertNotIn("--fallback-model", command)
        self.assertEqual(command[command.index("--model") + 1], "claude-opus-5-6")
        self.assertEqual(command[command.index("--effort") + 1], "medium")
        self.assertFalse((self.root / "state").exists())
        for forbidden in ("sonnet", "fable", "opus", "claude-opus-5", "claude-opus-5-5", "claude-sonnet-5", "claude-fable-5"):
            self.settings["providers"]["claude"]["model"] = forbidden
            with self.assertRaises(ValueError):
                self.run_provider()

    def test_instruction_escape_rejected(self):
        task = runner.read_json(self.task)
        task["instructions_files"] = ["../outside.md"]
        runner.write_json(self.task, task)
        with self.assertRaises(ValueError):
            self.run_provider()

    def test_reset_timestamp_and_probe_semantics(self):
        stamp, reason = runner.retry_at({"reset_at": "2099-01-01T00:00:00Z"}, 3600)
        self.assertEqual(reason, "provider_reset")
        stamp, reason = runner.retry_at({"reset_at": "invalid"}, 3600)
        self.assertEqual(reason, "probe_cooldown")

    def test_gemini_individual_quota_duration_is_provider_reset(self):
        observed = 1_000_000
        stamp, reason = runner.retry_at({"message": "Individual quota reached. Please upgrade your subscription to increase your limits. Resets in 47h3m1s."}, 3600, observed)
        self.assertEqual(reason, "provider_reset")
        self.assertEqual(stamp, observed + 47 * 3600 + 3 * 60 + 1)
        self.assertEqual(runner.quota_error([{"message": "error: Individual quota reached. Please upgrade your subscription to increase your limits. Resets in 47h3m1s."}], "gemini")["message"].startswith("error:"), True)

    def test_claude_dated_reset_and_explicit_matching(self):
        self.require_london_zone()
        observed = runner.dt.datetime(2026, 9, 11, 15, 0, tzinfo=runner.UTC).timestamp()
        stamp, reason = runner.retry_at({"message": "You've hit your weekly limit · resets Sep 13, 2am (Europe/London)"}, 3600, observed)
        self.assertEqual(reason, "provider_reset")
        self.assertEqual(stamp, runner.dt.datetime(2026, 9, 13, 1, 0, tzinfo=runner.UTC).timestamp())
        self.assertIsNotNone(runner.quota_error([{"message": "You've hit your Opus limit"}], "claude"))
        self.assertIsNone(runner.quota_error([{"message": "The weekly limit is discussed in the task prose"}], "claude"))

    def test_past_or_ambiguous_human_reset_uses_cooldown_without_year_rollover(self):
        observed = runner.dt.datetime(2026, 9, 14, 15, 0, tzinfo=runner.UTC).timestamp()
        for message in (
                "You've hit your weekly limit · resets Sep 13, 2am (Europe/London)",
                "You've hit your weekly limit · resets Sunday Sep 13, 2am (Europe/London)",
                "You've hit your weekly limit · resets Oct 25, 1:30am (Europe/London)"):
            with self.subTest(message=message):
                stamp, reason = runner.retry_at({"message": message}, 3600, observed)
                self.assertEqual((stamp, reason), (observed + 3600, "probe_cooldown"))

    def test_invalid_or_conflicting_reset_data_uses_cooldown(self):
        observed = runner.dt.datetime(2026, 9, 11, 15, 0, tzinfo=runner.UTC).timestamp()
        for error in (
                {"reset_at": float("inf")}, {"reset_at": True}, {"reset_at": 1e100},
                {"message": "resets Sep 13, 25am (Europe/London)"},
                {"message": "resets Sep 13, 0pm (Europe/London)"},
                {"message": "resets Sep 13, 2:99am (Europe/London)"},
                {"message": "resets Monday Sep 13, 2am (Europe/London)"},
                {"message": "resets Sep 13, 2am (No/Such_Zone)"},
                {"message": "resets in 2h then maybe later"}):
            with self.subTest(error=error):
                stamp, reason = runner.retry_at(error, 3600, observed)
                self.assertEqual((stamp, reason), (observed + 3600, "probe_cooldown"))

    def test_invalid_state_and_finite_retry_are_rejected_without_overwrite(self):
        state_path = self.root / "state" / "gemini-quota.json"
        state_path.parent.mkdir()
        state_path.write_text('{"retry_at": NaN}', encoding="utf-8")
        before = state_path.read_text()
        with self.assertRaises(ValueError):
            runner.quota_record("gemini", {"message": "Daily quota exhausted"}, self.root / "state", "operator", self.settings)
        self.assertEqual(state_path.read_text(), before)
        for value in (float("nan"), float("inf"), 0, -1, True):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    runner.retry_at({}, value)
        self.settings["quota_probe_seconds"] = True
        with self.assertRaisesRegex(ValueError, "finite positive"):
            runner.quota_record("gemini", {"message": "Daily quota exhausted"}, self.root / "other-state", "operator", self.settings)

    def test_claude_limit_result_falls_back_and_sonnet_only_does_not(self):
        self.args.role = "review"
        self.fake_result({"type": "result", "is_error": True, "result": "You've hit your limit · resets 3pm (Europe/London)"})
        result, code = self.run_provider()
        self.assertEqual((result["status"], code), ("fallback_required", 20))
        self.assertTrue((self.root / "state" / "claude-quota.json").exists())
        self.args.workspace = str(self.root / "sonnet")
        Path(self.args.workspace).mkdir()
        self.args.state_dir = str(self.root / "sonnet-state")
        self.fake_result({"type": "result", "is_error": True, "result": "You've hit your Sonnet limit"})
        result, code = self.run_provider()
        self.assertEqual((result["status"], code), ("provider_error", 1))

    def test_legacy_opus_quota_still_blocks_upgraded_review_without_spawn(self):
        self.args.role = "review"
        quota = self.root / "state/claude-quota.json"
        runner.write_json(quota, {"provider": "claude", "model": "claude-opus-5",
                                  "retry_at": time.time() + 3600})
        original = quota.read_bytes()
        with mock.patch.object(runner.subprocess, "Popen", side_effect=AssertionError("must not launch")):
            result, code = self.run_provider()
        self.assertEqual((result["status"], code), ("fallback_required", 20))
        self.assertEqual(result["model"], "claude-opus-5-6")
        self.assertEqual(result["fallback"], {"model": "gpt-6.3-astra", "effort": "low"})
        self.assertEqual(quota.read_bytes(), original)

    def test_cli_quota_set_and_status_without_task(self):
        runner.write_json(self.config, self.settings)
        command = [sys.executable, str(Path(runner.__file__)), "quota-set", "--provider", "gemini", "--config", str(self.config), "--state-dir", str(self.root / "state"), "--reason", "operator observed exhaustion"]
        recorded = json.loads(subprocess.check_output(command, text=True))
        self.assertEqual(recorded["status"], "recorded")
        command = [sys.executable, str(Path(runner.__file__)), "status", "--provider", "gemini", "--config", str(self.config), "--state-dir", str(self.root / "state")]
        completed = subprocess.run(command, text=True, capture_output=True)
        self.assertEqual(completed.returncode, 20)
        status = json.loads(completed.stdout)
        self.assertEqual(status["status"], "fallback_required")
        self.assertEqual(status["available_to_try"], 0)
        self.assertEqual(status["cached_evidence"]["provenance"], "operator_report")

    def test_status_aggregate_error_wins_over_other_provider_block(self):
        runner.write_json(self.config, self.settings)
        state = self.root / "state"
        state.mkdir()
        (state / "gemini-quota.json").write_text('{"retry_at": NaN}', encoding="utf-8")
        runner.write_json(state / "claude-quota.json", {"retry_at": time.time() + 3600})
        command = [sys.executable, str(Path(runner.__file__)), "status", "--config", str(self.config), "--state-dir", str(state)]
        completed = subprocess.run(command, text=True, capture_output=True)
        self.assertEqual(completed.returncode, 1)
        report = json.loads(completed.stdout)
        self.assertEqual(report["providers"]["gemini"]["status"], "state_error")
        self.assertEqual(report["providers"]["claude"]["status"], "fallback_required")

    def test_status_bad_config_without_selected_provider_has_no_invented_fallback(self):
        bad_config = self.root / "bad-config.json"
        bad_config.write_text("{", encoding="utf-8")
        command = [sys.executable, str(Path(runner.__file__)), "status", "--config", str(bad_config)]
        completed = subprocess.run(command, text=True, capture_output=True)
        self.assertEqual(completed.returncode, 1)
        self.assertNotIn("fallback", json.loads(completed.stdout))

    def test_both_provider_caches_prevent_spawns_and_are_isolated(self):
        for role, payload, filename in (
                ("implement", {"error": {"code": "QUOTA_EXHAUSTED", "message": "Daily quota exhausted"}}, "gemini-quota.json"),
                ("review", {"type": "result", "is_error": True, "result": "You've hit your weekly limit"}, "claude-quota.json")):
            with self.subTest(role=role):
                self.args.role = role
                self.fake_result(payload)
                self.assertEqual(self.run_provider()[1], 20)
                self.fake.write_text("raise SystemExit('cached provider spawned')", encoding="utf-8")
                other = self.root / (role + "-other")
                other.mkdir()
                self.args.workspace = str(other)
                result, code = self.run_provider()
                self.assertEqual((result["status"], code), ("fallback_required", 20))
                self.assertTrue((self.root / "state" / filename).exists())
        self.assertTrue((self.root / "state" / "gemini-quota.json").exists())
        self.assertTrue((self.root / "state" / "claude-quota.json").exists())

    def test_expired_cache_allows_attempt_and_concurrent_records_keep_longest_block(self):
        state_dir = self.root / "state"
        runner.write_json(state_dir / "gemini-quota.json", {"retry_at": time.time() - 1})
        result, code = self.run_provider()
        self.assertEqual((result["status"], code), ("completed", 0))
        observed = time.time()
        with mock.patch.object(runner.time, "time", return_value=observed):
            shorter = runner.quota_record("gemini", {"message": "Daily quota exhausted"}, state_dir, "operator", self.settings)
            self.settings["quota_probe_seconds"] = 7200
            longer = runner.quota_record("gemini", {"message": "Daily quota exhausted"}, state_dir, "operator", self.settings)
        self.assertGreater(longer["retry_at"], shorter["retry_at"])
        self.settings["quota_probe_seconds"] = 3600
        with mock.patch.object(runner.time, "time", return_value=observed):
            retained = runner.quota_record("gemini", {"message": "Daily quota exhausted"}, state_dir, "operator", self.settings)
        self.assertEqual(retained["retry_at"], longer["retry_at"])
        self.assertEqual(runner.read_json(state_dir / "gemini-quota.json")["retry_at"], longer["retry_at"])

    def test_concurrent_exhaustions_leave_complete_longest_quota_record(self):
        first, second = self.root / "quota-one", self.root / "quota-two"
        first.mkdir()
        second.mkdir()
        later = (runner.dt.datetime.now(runner.UTC) + runner.dt.timedelta(hours=2)).isoformat()
        self.fake.write_text(
            "from pathlib import Path\nimport json\n"
            f"reset = {later!r} if Path.cwd().name == 'quota-two' else None\n"
            "error = {'code':'QUOTA_EXHAUSTED', 'message':'Daily quota exhausted'}\n"
            "if reset: error['reset_at'] = reset\nprint(json.dumps({'error': error}))", encoding="utf-8")
        runner.write_json(self.config, self.settings)
        arguments = [argparse.Namespace(**{**vars(self.args), "workspace": str(workspace)})
                     for workspace in (first, second)]
        # Both requests must be in flight before either records exhaustion.
        # Otherwise correctly skipping the second request is a valid outcome.
        both_finished = threading.Barrier(2)
        classify = runner.quota_error
        def classify_together(*args):
            both_finished.wait(timeout=5)
            return classify(*args)
        with mock.patch.object(runner, "quota_error", side_effect=classify_together):
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(runner.execute, arguments))
        self.assertEqual([code for _, code in results], [20, 20])
        state = runner.read_json(self.root / "state" / "gemini-quota.json")
        self.assertGreaterEqual(state["retry_at"], runner.dt.datetime.fromisoformat(later).timestamp())
        self.assertEqual(state["reason"], "provider_reset")

    def test_reset_boundary_never_rolls_into_next_year(self):
        self.require_london_zone()
        reset = runner.dt.datetime(2026, 9, 13, 1, tzinfo=runner.UTC).timestamp()
        error = {"message": "You've hit your weekly limit · resets Sep 13, 2am (Europe/London)"}
        self.assertEqual(runner.retry_at(error, 3600, reset - 1), (reset, "provider_reset"))
        for observed in (reset, reset + 1):
            self.assertEqual(runner.retry_at(error, 3600, observed), (observed + 3600, "probe_cooldown"))

    def test_missing_timezone_data_uses_probe_and_offset_iso_still_works(self):
        observed = runner.dt.datetime(2026, 9, 11, 15, tzinfo=runner.UTC).timestamp()
        with mock.patch("zoneinfo.ZoneInfo", side_effect=ZoneInfoNotFoundError("missing")):
            self.assertEqual(runner.retry_at({"message": "resets Sep 13, 2am (Europe/London)"}, 3600, observed),
                             (observed + 3600, "probe_cooldown"))
            self.assertEqual(runner.retry_at({"reset_at": "2026-09-13T02:00:00+01:00"}, 3600, observed),
                             (runner.dt.datetime(2026, 9, 13, 1, tzinfo=runner.UTC).timestamp(), "provider_reset"))

    def test_bad_provider_reset_still_records_confirmed_exhaustion(self):
        for index, reset in enumerate((float("inf"), float("nan"), 1e100, True)):
            with self.subTest(reset=reset):
                self.args.state_dir = str(self.root / f"invalid-reset-{index}")
                self.fake_result({"error": {"code": "QUOTA_EXHAUSTED", "message": "Daily quota exhausted", "reset_at": reset}})
                result, code = self.run_provider()
                self.assertEqual((result["status"], code), ("fallback_required", 20))
                self.assertEqual(result["quota"]["reason"], "probe_cooldown")
                self.assertIsNone(result["quota"]["reset_at"])
                self.assertAlmostEqual(result["quota"]["retry_at"] - runner.dt.datetime.fromisoformat(result["quota"]["observed_at"]).timestamp(), 3600, delta=0.001)

    def test_status_is_read_only_and_never_starts_a_process(self):
        runner.write_json(self.config, self.settings)
        args = argparse.Namespace(provider=None, config=str(self.config), state_dir=str(self.root / "missing-state"))
        with mock.patch.object(runner.subprocess, "Popen", side_effect=AssertionError("status launched a process")), \
                mock.patch.object(runner, "write_json", side_effect=AssertionError("status wrote state")):
            result, code = runner.cli_quota_status(args)
        self.assertEqual(code, 0)
        self.assertEqual({item["status"] for item in result["providers"].values()}, {"available_to_try"})
        self.assertFalse(Path(args.state_dir).exists())

    def test_unreadable_quota_is_not_treated_as_missing(self):
        with mock.patch.object(runner, "read_json", side_effect=PermissionError("denied")):
            state, error = runner.quota_state(self.root / "state", "claude")
        self.assertIsNone(state)
        self.assertIn("denied", error)

    def test_error_prose_quoting_limits_does_not_poison_cache(self):
        for provider, message in (
                ("claude", "Unable to parse the example: You've hit your weekly limit"),
                ("gemini", "Test failed while checking Individual quota reached"),
                ("claude", "The task mentions daily quota exhausted but login failed")):
            self.assertIsNone(runner.quota_error([{"message": message}], provider))

    def test_in_flight_success_preserves_a_newer_exhaustion(self):
        success = runner.successful_response
        for role, provider, payload in (
                ("implement", "gemini", {"status": "SUCCESS", "response": "Done"}),
                ("review", "claude", {"type": "result", "subtype": "success", "is_error": False})):
            self.args.role = role
            self.args.state_dir = str(self.root / f"in-flight-{provider}")
            path = Path(self.args.state_dir) / f"{provider}-quota.json"
            record = {"retry_at": time.time() + 7200, "error": "Another request exhausted quota"}
            self.fake_result(payload, code=0)
            def observe_success(text, selected_role):
                valid = success(text, selected_role)
                if valid:
                    runner.write_json(path, record)
                return valid
            with mock.patch.object(runner, "successful_response", side_effect=observe_success):
                self.assertEqual(self.run_provider()[1], 0)
            self.assertEqual(runner.read_json(path), record)

    def test_manual_reset_requires_future_offset(self):
        runner.write_json(self.config, self.settings)
        args = argparse.Namespace(provider="claude", config=str(self.config), state_dir=str(self.root / "state"),
                                  reason="User reported exhaustion", reset_at=None)
        for stamp in ("invalid", "2099-01-01T12:00:00", "2000-01-01T12:00:00Z"):
            args.reset_at = stamp
            with self.assertRaises(ValueError):
                runner.cli_quota_set(args)
        self.assertFalse(Path(args.state_dir).exists())
        args.reset_at = "2099-01-01T12:00:00+01:00"
        result, code = runner.cli_quota_set(args)
        self.assertEqual(code, 0)
        self.assertEqual(result["quota"]["reset_at"], "2099-01-01T11:00:00Z")
        self.assertEqual(result["quota"]["provenance"], "operator_report")

    def test_claude_omitted_legacy_config_effort_defaults_to_medium(self):
        self.args.role = "review"
        self.args.dry_run = True
        self.assertNotIn("effort", self.settings["providers"]["claude"])
        result, code = self.run_provider()
        self.assertEqual(code, 0)
        self.assertEqual(result["review_effort"], "medium")
        self.assertIsNone(result["review_reason"])
        command = result["command"]
        self.assertEqual(command[command.index("--effort") + 1], "medium")

    def test_claude_configured_effort_enforced_medium(self):
        self.args.role = "review"
        self.args.dry_run = True
        self.settings["providers"]["claude"]["effort"] = "medium"
        result, code = self.run_provider()
        self.assertEqual(code, 0)
        self.assertEqual(result["review_effort"], "medium")
        for invalid_effort in ("high", "low", "xhigh", "max"):
            with self.subTest(invalid_effort=invalid_effort):
                self.settings["providers"]["claude"]["effort"] = invalid_effort
                with self.assertRaises(ValueError):
                    self.run_provider()

    def test_claude_review_explicit_high_effort_with_reason(self):
        self.args.role = "review"
        self.args.dry_run = True
        self.args.review_effort = "high"
        self.args.review_reason = "Coupled contracts and state concurrency"
        result, code = self.run_provider()
        self.assertEqual(code, 0)
        self.assertEqual(result["review_effort"], "high")
        self.assertEqual(result["review_reason"], "Coupled contracts and state concurrency")
        command = result["command"]
        self.assertEqual(command[command.index("--effort") + 1], "high")

    def test_claude_review_high_effort_missing_reason_rejected(self):
        self.args.role = "review"
        self.args.dry_run = True
        self.args.review_effort = "high"
        for empty_reason in (None, "", "   ", "\t\n"):
            with self.subTest(empty_reason=empty_reason):
                self.args.review_reason = empty_reason
                with self.assertRaises(ValueError):
                    self.run_provider()

    def test_implement_role_rejects_review_effort_and_reason_override(self):
        self.args.role = "implement"
        for kwargs in ({"review_effort": "medium"}, {"review_effort": "high"}, {"review_reason": "Any reason"}):
            with self.subTest(kwargs=kwargs):
                self.args = argparse.Namespace(role="implement", workspace=str(self.root), task_file=str(self.task),
                                               config=str(self.config), state_dir=str(self.root / "state"), dry_run=True,
                                               **kwargs)
                with self.assertRaises(ValueError):
                    self.run_provider()

    def test_claude_review_invalid_effort_rejected(self):
        self.args.role = "review"
        self.args.dry_run = True
        self.args.review_reason = "Valid reason"
        for invalid_effort in ("xhigh", "max", "low", "minimal"):
            with self.subTest(invalid_effort=invalid_effort):
                self.args.review_effort = invalid_effort
                with self.assertRaises(ValueError):
                    self.run_provider()

    def test_review_execution_records_effort_and_reason_in_result(self):
        self.args.role = "review"
        self.args.dry_run = False
        self.args.review_effort = "high"
        self.args.review_reason = "Coupled state and security gate review"
        self.fake_result({"type": "result", "subtype": "success", "is_error": False}, 0)
        result, code = self.run_provider()
        self.assertEqual((result["status"], code), ("completed", 0))
        self.assertEqual(result["review_effort"], "high")
        self.assertEqual(result["review_reason"], "Coupled state and security gate review")
        result_on_disk = runner.read_json(Path(result["logs"]) / "result.json")
        self.assertEqual(result_on_disk["review_effort"], "high")
        self.assertEqual(result_on_disk["review_reason"], "Coupled state and security gate review")

    def test_windows_codex_cmd_uses_direct_node_launcher(self):
        launcher_dir = self.root / "npm"
        codex_js = launcher_dir / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
        codex_js.parent.mkdir(parents=True)
        codex_js.write_text("", encoding="utf-8")
        node = launcher_dir / "node.exe"
        node.write_bytes(b"")
        shim = launcher_dir / "codex.cmd"
        shim.write_text("@echo off", encoding="utf-8")

        command = runner.direct_windows_codex_command([str(shim), "exec", "prompt"], platform_name="nt")

        self.assertEqual(command, [str(node.resolve()), str(codex_js), "exec", "prompt"])
        with mock.patch.object(runner.shutil, "which", return_value=str(shim)):
            discovered_command = runner.direct_windows_codex_command(["codex", "exec", "prompt"], platform_name="nt")
        self.assertEqual(discovered_command, [str(node.resolve()), str(codex_js), "exec", "prompt"])

    def test_windows_codex_unrecognized_batch_launcher_fails_closed(self):
        shim = self.root / "custom-codex.cmd"
        shim.write_text("@echo off", encoding="utf-8")

        with self.assertRaisesRegex(ValueError, "direct npm Node entrypoint could not be found"):
            runner.direct_windows_codex_command([str(shim)], platform_name="nt")

    def test_helpers_do_not_inherit_meta_keys_or_embedded_secret_values(self):
        secret = "dummy-meta-helper-secret-12345"
        shim = self.root / "codex.cmd"
        shim.write_text("volta run codex", encoding="utf-8")
        binary = self.root / "codex.exe"
        binary.write_bytes(b"")
        completed = subprocess.CompletedProcess([], 0, stdout=str(binary), stderr="")
        with mock.patch.dict(os.environ, {"META_API_KEY": secret, "EMBEDDED_VALUE": "prefix-" + secret}), \
                mock.patch.object(runner.subprocess, "run", return_value=completed) as call:
            runner.direct_windows_codex_command([str(shim)], platform_name="nt")
        self.assertNotIn("META_API_KEY", call.call_args.kwargs["env"])
        self.assertNotIn("EMBEDDED_VALUE", call.call_args.kwargs["env"])

        process = mock.Mock(pid=123)
        process.poll.return_value = 0
        with mock.patch.dict(os.environ, {"META_API_KEY": secret, "EMBEDDED_VALUE": "prefix-" + secret}), \
                mock.patch.object(runner.os, "name", "nt"), \
                mock.patch.object(runner.subprocess, "run", return_value=completed) as call:
            runner.stop_process(process)
        self.assertNotIn("META_API_KEY", call.call_args.kwargs["env"])
        self.assertNotIn("EMBEDDED_VALUE", call.call_args.kwargs["env"])

    def test_git_helper_strips_openai_credentials_and_aliases(self):
        secret = "dummy-openai-helper-secret-38272"
        output = self.root / "helper-env-output"
        output.mkdir()
        completed = subprocess.CompletedProcess([], 0, stdout=b"", stderr=b"")
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": secret, "OTHER_SETTING": "prefix-" + secret}), \
                mock.patch.object(runner.subprocess, "run", return_value=completed) as call:
            runner.git_evidence(self.root, output, [])
        for invocation in call.call_args_list:
            self.assertNotIn("OPENAI_API_KEY", invocation.kwargs["env"])
            self.assertNotIn("OTHER_SETTING", invocation.kwargs["env"])

    def test_non_muse_auth_classification_uses_raw_terminal_error(self):
        self.fake_result({"status": "ERROR", "error": {"message": "authentication required"}}, 1)
        with mock.patch.dict(os.environ, {"META_API_KEY": "authentication"}):
            result, code = self.run_provider()
        self.assertEqual((result["status"], code), ("provider_error", 1))
        self.assertTrue(self.args._account_auth_failure)
        self.assertNotIn("authentication", json.dumps(result))

    def test_mercury_transient_terminal_and_error_array_never_cache_as_account(self):
        for phrase in ('too many requests', 'tokens/min exceeded', 'tokens/sec exceeded',
                       'concurrency limit reached', 'requests per minute exceeded', 'rate_limit_exceeded'):
            message = 'quota_exceeded: ' + phrase
            with self.subTest(phrase=phrase):
                self.assertIsNone(runner.inception_quota_error({'status':'quota_exhausted', 'error':message}, []))
                self.assertIsNone(runner.inception_quota_error(None, [{'code':'QUOTA_EXHAUSTED', 'message':message}]))
        quota_event = {'code':'QUOTA_EXHAUSTED', 'message':'quota_exceeded'}
        transient_event = {'code':'429', 'message':'too many requests'}
        for events in ([quota_event, transient_event], [transient_event, quota_event]):
            self.assertIsNone(runner.inception_quota_error(None, events))
            self.assertIsNone(runner.inception_quota_error({'status':'quota_exhausted'}, events))
        for code in ('401', '404', 'AUTH_ERROR', 'MODEL_ERROR'):
            self.assertIsNone(runner.inception_quota_error(None, [{'code':code, 'message':'quota_exceeded'}]))
        for status in ('auth_error', 'model_error', 'rate_limit_error'):
            self.assertIsNone(runner.inception_quota_error({'status':status, 'error':'insufficient_quota'}, []))
        for message in ('insufficient_quota', 'account quota exhausted', 'credit balance too low'):
            self.assertIsNotNone(runner.inception_quota_error({'status':'quota_exhausted', 'error':message}, []))
            self.assertIsNotNone(runner.inception_quota_error(None, [{'code':'QUOTA_EXHAUSTED', 'message':message}]))

    def test_inception_quota_file_redacts_run_specific_secrets(self):
        secret = "dummy-mercury-only-secret-29372"
        config = {"providers": {"inception": {"model": "mercury-3"}}, "quota_probe_seconds": 300}
        error = {"code": "QUOTA_EXHAUSTED", "message": "insufficient quota " + secret}
        with mock.patch.dict(os.environ, {"OTHER_SECRET_TOKEN": secret}):
            state = runner.quota_record("inception", error, self.root / "inception-state", "operator", config,
                                        secrets=runner.redaction_secrets(config, mercury=True))
        self.assertNotIn(secret, json.dumps(state))
        self.assertNotIn(secret, (self.root / "inception-state/inception-quota.json").read_text(encoding="utf-8"))

    def test_child_environment_strips_retired_deepseek_credentials(self):
        config = {"retired_secret_env_vars": ["CUSTOM_DEEPSEEK_KEY"]}
        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "old-account", "CUSTOM_DEEPSEEK_KEY": "custom-account"}, clear=False):
            children = {name: runner.child_environment(config, name) for name in ("gemini", "claude", "muse", "openai")}
            redacted = runner.redaction_secrets(config)
        for provider, env in children.items():
            with self.subTest(provider=provider):
                self.assertNotIn("DEEPSEEK_API_KEY", env)
                self.assertNotIn("CUSTOM_DEEPSEEK_KEY", env)
        self.assertIn("old-account", redacted)
        self.assertIn("custom-account", redacted)

    def test_unmigrated_deepseek_key_name_is_still_stripped(self):
        config = {"providers": {"deepseek": {"api_key_env": "LEGACY_DS_KEY"}}}
        with mock.patch.dict(os.environ, {"LEGACY_DS_KEY": "legacy-account"}, clear=False):
            children = {name: runner.child_environment(config, name) for name in ("gemini", "claude", "muse", "openai")}
            redacted = runner.redaction_secrets(config)
        for provider, env in children.items():
            with self.subTest(provider=provider):
                self.assertNotIn("LEGACY_DS_KEY", env)
        self.assertIn("legacy-account", redacted)

    def test_claude_child_drops_host_session_and_api_overrides(self):
        host = {"CLAUDECODE": "1", "CLAUDE_CODE_ENTRYPOINT": "cli", "CLAUDE_CODE_SSE_PORT": "4321",
                "claude_code_session_marker": "lowercase", "ANTHROPIC_API_KEY": "api-key",
                "ANTHROPIC_AUTH_TOKEN": "token", "ANTHROPIC_BASE_URL": "https://proxy.invalid",
                "ANTHROPIC_MODEL": "claude-haiku-5-5", "CLAUDE_CODE_USE_BEDROCK": "1",
                "CLAUDE_CODE_OAUTH_TOKEN": "subscription", "CLAUDE_CODE_GIT_BASH_PATH": r"C:\Git\bin\bash.exe",
                "CLAUDE_CONFIG_DIR": "/claude-home", "CLAUDE_API_KEY": "user-overflow-key",
                "UNRELATED_SETTING": "kept"}
        with mock.patch.dict(os.environ, host, clear=False):
            claude = runner.child_environment({}, "claude")
            others = {name: runner.child_environment({}, name) for name in ("gemini", "muse", "openai")}
        for name in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SSE_PORT",
                     "claude_code_session_marker", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN",
                     "ANTHROPIC_BASE_URL", "ANTHROPIC_MODEL", "CLAUDE_CODE_USE_BEDROCK"):
            self.assertNotIn(name, claude)
        for name in ("CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_GIT_BASH_PATH", "CLAUDE_CONFIG_DIR",
                     "UNRELATED_SETTING"):
            self.assertEqual(claude[name], host[name])
        # Anthropic API credentials, including the host-only overflow key, and
        # Claude host session markers reach no vendor child; the subscription
        # token reaches only Claude children.
        for provider, env in {"claude": claude, **others}.items():
            with self.subTest(provider=provider):
                for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL",
                             "CLAUDE_API_KEY", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT"):
                    self.assertNotIn(name, env)
                self.assertEqual(env["CLAUDE_CODE_GIT_BASH_PATH"], host["CLAUDE_CODE_GIT_BASH_PATH"])
                if provider != "claude":
                    self.assertNotIn("CLAUDE_CODE_OAUTH_TOKEN", env)
        with mock.patch.dict(os.environ, host, clear=False):
            self.assertEqual(dict(runner.framework_secrets({}))["CLAUDE_API_KEY"], "user-overflow-key")
        for provider, env in {"claude": claude, **others}.items():
            self.assertEqual(env["FRAMEWORK_DISPATCHED_WORKER"], "1", provider)
        with mock.patch.dict(os.environ, {"FRAMEWORK_DISPATCHED_WORKER": "orchestration"}):
            self.assertEqual(runner.child_environment({}, "claude")["FRAMEWORK_DISPATCHED_WORKER"], "1")

    def test_jev_key_is_removed_from_every_execution_provider(self):
        with mock.patch.dict(os.environ, {"TYPESAFE_API_KEY": "jev-test-credential",
                                          "JEV_TEST_NONSECRET": "preserved"}):
            for provider in ("gemini", "claude", "muse", "openai"):
                with self.subTest(provider=provider):
                    env = runner.child_environment({}, provider)
                    self.assertNotIn("TYPESAFE_API_KEY", env)
                    self.assertEqual(env["JEV_TEST_NONSECRET"], "preserved")

    def test_jev_key_is_redacted_from_execution_artifacts_and_results(self):
        secret = "jev-test-credential-" + uuid.uuid4().hex
        for role in ("implement", "review"):
            with self.subTest(role=role):
                self.args.role = role
                payload = ({"status": "SUCCESS", "response": secret} if role == "implement"
                           else {"type": "result", "subtype": "success", "is_error": False,
                                 "result": secret})
                self.fake.write_text(
                    "import os, sys\n"
                    "assert 'TYPESAFE_API_KEY' not in os.environ\n"
                    f"print({secret!r}, file=sys.stderr)\n"
                    f"print({json.dumps(payload)!r})\n", encoding="utf-8")
                with mock.patch.dict(os.environ, {"TYPESAFE_API_KEY": secret}):
                    result, code = self.run_provider()
                self.assertEqual((result["status"], code), ("completed", 0))
                self.assertNotIn(secret, json.dumps(result))
                output = Path(result["logs"])
                for name in ("stdout.log", "stderr.log", "last_message.txt", "result.json"):
                    path = output / name
                    if path.exists():
                        self.assertNotIn(secret, path.read_text(encoding="utf-8"))

    def test_finish_redacts_timeout_artifacts(self):
        secret = "timeout-secret-" + uuid.uuid4().hex
        output = self.root / "timeout-output"
        output.mkdir()
        (output / "stderr.log").write_text(secret, encoding="utf-8")
        (output / "provider.log").write_text(secret, encoding="utf-8")
        (output / "progress.json").write_text(json.dumps({"conversation_id": secret}), encoding="utf-8")
        (output / "heartbeat.json").write_text(json.dumps({"last_event": secret}), encoding="utf-8")
        result, _ = runner.finish({"status": "timeout", "error": secret}, output, self.root, 1, secrets=[secret])
        self.assertNotIn(secret, json.dumps(result))
        self.assertNotIn(secret, (output / "stderr.log").read_text(encoding="utf-8"))
        self.assertNotIn(secret, (output / "provider.log").read_text(encoding="utf-8"))
        self.assertNotIn(secret, (output / "progress.json").read_text(encoding="utf-8"))
        self.assertNotIn(secret, (output / "heartbeat.json").read_text(encoding="utf-8"))

    def test_finish_redacts_provider_log_on_success(self):
        secret = "provider-log-secret-" + uuid.uuid4().hex
        output = self.root / "success-output"
        output.mkdir()
        (output / "provider.log").write_text(secret, encoding="utf-8")
        result, _ = runner.finish({"status": "completed"}, output, self.root, 0, secrets=[secret])
        self.assertNotIn(secret, json.dumps(result))
        self.assertNotIn(secret, (output / "provider.log").read_text(encoding="utf-8"))

    def test_artifact_redaction_streams_large_files_and_crosses_copy_boundaries(self):
        secret = "boundary-secret-" + uuid.uuid4().hex
        bearer = "Bearer bearer-token-" + uuid.uuid4().hex
        sk_token = "sk-" + uuid.uuid4().hex
        output = self.root / "streaming-redaction-output"
        output.mkdir()
        prefix = b"x" * (runner.ARTIFACT_COPY_CHUNK_BYTES - 3)
        artifact = output / "stdout.log"
        artifact.write_bytes(prefix + secret.encode("utf-8") + b" " + bearer.encode("utf-8") +
                             b" " + sk_token.encode("utf-8") + b" suffix")

        with mock.patch.object(Path, "read_text", side_effect=AssertionError("full text read")):
            runner.sanitize_run_artifacts(output, [secret])

        redacted = artifact.read_bytes()
        self.assertTrue(redacted.startswith(prefix))
        self.assertNotIn(secret.encode("utf-8"), redacted)
        self.assertNotIn(bearer.encode("utf-8"), redacted)
        self.assertNotIn(sk_token.encode("utf-8"), redacted)
        self.assertEqual(redacted.count(b"[REDACTED]"), 3)

    def test_artifact_redaction_without_configured_secrets_covers_generic_tokens(self):
        bearer_token = "bearer-token-" + uuid.uuid4().hex
        sk_token = "sk-" + uuid.uuid4().hex
        output = self.root / "generic-redaction-output"
        output.mkdir()
        artifact = output / "stdout.log"
        artifact.write_text(
            "Bearer " + bearer_token + "\nBearer\N{NO-BREAK SPACE}" +
            bearer_token + "\n" + sk_token,
            encoding="utf-8")

        runner.sanitize_run_artifacts(output, [])

        redacted = artifact.read_text(encoding="utf-8")
        self.assertNotIn(bearer_token, redacted)
        self.assertNotIn(sk_token, redacted)
        self.assertEqual(redacted.count("[REDACTED]"), 3)

    def test_bearer_redaction_keeps_jsonl_escapes_intact(self):
        # A Codex event that quotes source code holds `\"Bearer {api_key}\"`;
        # consuming the escaping backslash would end the JSON string early and
        # hide the run's terminal event.
        event = {"type": "item.completed", "item": {"type": "command_execution",
                 "aggregated_output": 'headers={"Authorization": f"Bearer {api_key}", "Accept": "json"}'}}
        line = json.dumps(event) + "\n"
        text = runner._sanitize_all_secrets(line)
        self.assertEqual(json.loads(text)["item"]["aggregated_output"],
                         'headers={"Authorization": f"Bearer [REDACTED]", "Accept": "json"}')
        output = self.root / "jsonl-bearer-output"
        output.mkdir()
        artifact = output / "stdout.log"
        artifact.write_text(line, encoding="utf-8")
        runner.sanitize_run_artifacts(output, [])
        self.assertEqual(json.loads(artifact.read_text(encoding="utf-8")), json.loads(text))

    def test_artifact_redaction_prioritizes_complete_configured_secret(self):
        secret = "custom-part,private-" + uuid.uuid4().hex
        output = self.root / "overlapping-redaction-output"
        output.mkdir()
        artifact = output / "stdout.log"
        artifact.write_text("Bearer " + secret, encoding="utf-8")

        runner.sanitize_run_artifacts(output, [secret])

        redacted = artifact.read_text(encoding="utf-8")
        self.assertEqual(redacted, "Bearer [REDACTED]")
        self.assertNotIn("private-", redacted)

    def test_artifact_redaction_uses_bounded_fallback_when_replace_is_denied(self):
        secret = "windows-handle-secret-" + uuid.uuid4().hex
        output = self.root / "replace-denied-redaction-output"
        output.mkdir()
        artifact = output / "stdout.log"
        artifact.write_bytes(b"x" * runner.ARTIFACT_COPY_CHUNK_BYTES + secret.encode("utf-8"))
        real_replace = runner.os.replace

        def deny_artifact_replace(source, destination):
            if Path(destination) == artifact:
                raise PermissionError("inherited handle denies replacement")
            return real_replace(source, destination)

        with mock.patch.object(runner.os, "replace", side_effect=deny_artifact_replace):
            errors = runner.sanitize_run_artifacts(output, [secret])

        self.assertEqual(errors, [])
        self.assertNotIn(secret.encode("utf-8"), artifact.read_bytes())
        self.assertEqual(list(output.glob("*.tmp")), [])

    def test_artifact_redaction_reports_failed_safe_fallback(self):
        secret = "reported-redaction-secret-" + uuid.uuid4().hex
        output = self.root / "replace-and-fallback-denied-output"
        output.mkdir()
        artifact = output / "stdout.log"
        artifact.write_text(secret, encoding="utf-8")
        real_open = Path.open

        def deny_in_place_open(path, mode="r", *args, **kwargs):
            if Path(path) == artifact and mode == "r+b":
                raise PermissionError("in-place fallback denied")
            return real_open(path, mode, *args, **kwargs)

        with mock.patch.object(runner.os, "replace", side_effect=PermissionError("replace denied")), \
                mock.patch.object(Path, "open", new=deny_in_place_open):
            errors = runner.sanitize_run_artifacts(output, [secret])

        self.assertEqual(len(errors), 1)
        self.assertIn("stdout.log", errors[0])
        self.assertIn("in-place fallback denied", errors[0])
        self.assertEqual(list(output.glob("*.tmp")), [])

    def test_finish_artifact_failures_preserve_timeout_result(self):
        output = self.root / "artifact-failure-output"
        output.mkdir()
        real_write = runner.write_json
        def fail_result(path, data):
            if Path(path).name == "result.json":
                raise OSError("result write failed")
            return real_write(path, data)
        with mock.patch.object(runner, "git_evidence", side_effect=OSError("git failed")), mock.patch.object(runner, "write_json", side_effect=fail_result):
            result, code = runner.finish({"status": "timeout"}, output, self.root, 1)
        self.assertEqual((result["status"], code), ("timeout", 1))
        self.assertIn("git evidence: git failed", result["artifact_errors"])
        self.assertIn("result persistence: result write failed", result["artifact_errors"])

    def test_finish_reports_per_file_redaction_failure(self):
        output = self.root / "reported-artifact-failure-output"
        output.mkdir()
        with mock.patch.object(
                runner, "sanitize_run_artifacts",
                return_value=["stdout.log: in-place fallback denied"]):
            result, code = runner.finish({"status": "completed"}, output, self.root, 0)

        self.assertEqual((result["status"], code), ("completed", 0))
        self.assertIn(
            "artifact sanitization: stdout.log: in-place fallback denied",
            result["artifact_errors"])

    def test_git_evidence_strips_deepseek_credentials_and_external_helpers(self):
        first_secret = "evidence-secret-" + uuid.uuid4().hex
        second_secret = "configured-secret-" + uuid.uuid4().hex
        output = self.root / "evidence-output"
        output.mkdir()
        completed = subprocess.CompletedProcess([], 0, stdout=b"", stderr=b"")
        with mock.patch.dict(
            os.environ,
            {"DEEPSEEK_API_KEY": first_secret, "CUSTOM_DEEPSEEK_KEY": second_secret},
            clear=False,
        ):
            with mock.patch.object(runner.subprocess, "run", return_value=completed) as run:
                runner.git_evidence(self.root, output, [first_secret, second_secret])

        self.assertEqual(run.call_count, 3)
        for call in run.call_args_list:
            command = call.args[0]
            environment = call.kwargs["env"]
            self.assertNotIn("DEEPSEEK_API_KEY", environment)
            self.assertNotIn("CUSTOM_DEEPSEEK_KEY", environment)
            self.assertIn("-c", command)
            self.assertIn("core.fsmonitor=false", command)
        diff_command = next(call.args[0] for call in run.call_args_list if "diff" in call.args[0])
        self.assertIn("--no-ext-diff", diff_command)
        self.assertIn("--no-textconv", diff_command)

    def test_gemini_quota_exhaustion_ignores_legacy_deepseek_when_configured(self):
        self.settings["providers"]["deepseek"] = {
            "executable": "codex",
            "profile": "deepseek",
            "model": "deepseek-flash",
        }
        self.fake_result({"error": {"code": "QUOTA_EXHAUSTED", "message": "Daily quota exhausted"}})
        result, code = self.run_provider()
        self.assertEqual(code, 20)
        self.assertEqual(result["fallback"], {"model": "gpt-6.3-astra", "effort": "low"})

    def test_gemini_non_quota_error_without_terminal_envelope_stays_uncertain(self):
        self.settings["providers"]["deepseek"] = {
            "executable": "codex",
            "profile": "deepseek",
            "model": "deepseek-flash",
        }
        # Fake exits with code 1 without quota message
        self.fake.write_text("import sys\nsys.stderr.write('SyntaxError in workspace code\\n')\nsys.exit(1)\n", encoding="utf-8")
        result, code = self.run_provider()
        self.assertEqual(code, 1)
        self.assertEqual(result["status"], "uncertain_exit")
        self.assertTrue(result["fallback_blocked_by_pending"])
        self.assertNotIn("fallback", result)

    def test_gemini_complete_stderr_failure_resolves_and_routes_to_luna(self):
        payload = json.dumps({"status": "ERROR", "response": "terminal provider failure"})
        self.fake.write_text(
            f"import sys\nprint({payload!r}, file=sys.stderr)\nsys.exit(1)\n",
            encoding="utf-8",
        )
        result, code = self.run_provider()
        self.assertEqual((result["status"], code), ("provider_error", 1))
        self.assertEqual(result["fallback"], {"model": "gpt-6.3-astra", "effort": "low"})
        self.assertNotIn("fallback_blocked_by_pending", result)
        self.assertEqual(runner.read_json(self.pending_path)["status"], "resolved")

    def test_command_format_stream_telemetry_all_providers(self):
        """All three providers invoke correct command format and telemetry flags."""
        self.args.dry_run = True

        # Gemini
        self.args.role = "implement"
        self.args.provider = "gemini"
        self.settings["providers"]["gemini"].update(timeout_seconds=10, termination_grace_seconds=5)
        result, code = self.run_provider()
        self.assertEqual(code, 0)
        cmd = result["command"]
        self.assertEqual(cmd[cmd.index("--output-format") + 1], "stream-json")
        self.assertIn("--log-file", cmd)
        self.assertIn("--print-timeout", cmd)

        # Claude
        self.args.role = "review"
        self.args.provider = "claude"
        result, code = self.run_provider()
        self.assertEqual(code, 0)
        cmd = result["command"]
        self.assertEqual(cmd[cmd.index("--output-format") + 1], "stream-json")
        self.assertIn("--verbose", cmd)
        self.assertNotIn("--include-partial-messages", cmd)
        self.assertNotIn("--stream-tokens", cmd)
        self.assertEqual(cmd[cmd.index("--model") + 1], "claude-opus-5-6")
        self.assertEqual(cmd[cmd.index("--effort") + 1], "medium")
        self.assertIn("--no-session-persistence", cmd)
        self.assertIn("--dangerously-skip-permissions", cmd)
        self.assertIn("--safe-mode", cmd)
        self.assertIn("--tools", cmd)
        self.assertEqual(cmd[cmd.index("--tools") + 1], "Read,Glob,Grep")

    def test_legacy_gemini_implement_pin_and_activity_hydrogen_command(self):
        hydrogen_provider = {"executable": "agy", "model": "gemini-4-hydrogen-medium"}

        for activity in (None, "implementation"):
            with self.subTest(activity=activity):
                command = runner.command_for("implement", hydrogen_provider, "do work", 3600, self.root,
                                             activity=activity)
                self.assertEqual(command[command.index("--model") + 1], "gemini-4-hydrogen-medium")
                self.assertEqual(command[command.index("--mode") + 1], "accept-edits")

        for model in ("gemini-4-hydrogen-high", "gemini-helium-medium", "gemini-4-neon-medium",
                      "gemini-pro-orchestrator-neon"):
            with self.subTest(model=model):
                provider = {**hydrogen_provider, "model": model}
                with self.assertRaisesRegex(ValueError, "implement requires pinned model gemini-4-hydrogen-medium"):
                    runner.command_for("implement", provider, "do work", 3600, self.root)
                command = runner.command_for("implement", provider, "do work", 3600, self.root,
                                             activity="implementation")
                self.assertEqual(command[command.index("--model") + 1], model)

    def test_retired_gemini_ids_cannot_construct_commands(self):
        for family in ("gemini-3.8-flash", "gemini-4-argon"):
            for suffix in ("", "-low", "-medium", "-high"):
                model = family + suffix
                provider = {"executable": "agy", "model": model}
                for role, activity in (("implement", None), ("implement", "implementation"),
                                       ("review", "planning")):
                    with self.subTest(model=model, activity=activity):
                        with self.assertRaisesRegex(ValueError, f"Retired Gemini model {model}"):
                            runner.command_for(role, provider, "offline", 3600, self.root,
                                               provider_name="gemini", activity=activity)

    def test_stream_telemetry_production_intervals_are_bounded(self):
        self.assertGreaterEqual(runner.STREAM_POLL_SECONDS, 0.5)
        self.assertGreaterEqual(runner.STREAM_PROGRESS_EMIT_SECONDS, 10)
        self.assertGreaterEqual(runner.MIN_HEARTBEAT_SECONDS, 5)
        self.assertGreater(runner.STREAM_READ_CHUNK_BYTES, 0)
        self.assertLessEqual(runner.STREAM_READ_CHUNK_BYTES, runner.MAX_STREAM_LINE_BYTES)
        self.assertGreater(runner.FINAL_OUTPUT_TAIL_BYTES, runner.MAX_STREAM_LINE_BYTES)

    def test_text_tail_discards_partial_leading_record(self):
        stream = self.root / "tail.log"
        terminal = b'{"event":"result","result":{"status":"SUCCESS","response":"Done"}}'
        stream.write_bytes(b"x" * 32 + b"\n" + terminal)

        text, truncated = runner.read_text_tail(stream, limit=len(terminal) + 8)

        self.assertTrue(truncated)
        self.assertEqual(text.encode("utf-8"), terminal)

    def test_large_gemini_transcript_completion_never_reads_whole_log(self):
        self.fake.write_text(
            "import json\n"
            "payload = 'x' * (700 * 1024)\n"
            "for index in range(4):\n"
            "    print(json.dumps({'event': 'step_update', 'step_update': "
            "{'index': index, 'status': 'completed', 'description': payload}}), flush=True)\n"
            "print(json.dumps({'event': 'result', 'result': "
            "{'status': 'SUCCESS', 'response': 'Done'}}), flush=True)\n",
            encoding="utf-8")
        real_read_text = Path.read_text

        def reject_full_stream_read(path, *args, **kwargs):
            if Path(path).name in ("stdout.log", "stderr.log"):
                raise AssertionError("provider transcript was read in full")
            return real_read_text(path, *args, **kwargs)

        with mock.patch.object(Path, "read_text", new=reject_full_stream_read):
            result, code = self.run_provider()

        self.assertEqual((result["status"], code), ("completed", 0))
        self.assertTrue(result["stream_terminal_seen"])
        self.assertGreater((Path(result["logs"]) / "stdout.log").stat().st_size,
                           runner.FINAL_OUTPUT_TAIL_BYTES)

    def test_truncated_gemini_tail_cannot_enable_legacy_terminal_parsing(self):
        self.fake.write_text(
            "import json, sys\n"
            f"print('x' * ({runner.FINAL_OUTPUT_TAIL_BYTES} + 128), flush=True)\n"
            "print(json.dumps({'error': {'code': 'QUOTA_EXHAUSTED', "
            "'message': 'Daily quota exhausted'}}), flush=True)\n"
            "sys.exit(1)\n",
            encoding="utf-8")

        result, code = self.run_provider()

        self.assertEqual((result["status"], code), ("uncertain_exit", 1))
        self.assertFalse(result["fallback_authorized"])
        self.assertTrue(result["fallback_blocked_by_pending"])
        self.assertFalse((self.root / "state" / "gemini-quota.json").exists())

    def test_oversized_gemini_result_cannot_let_stderr_release_ownership(self):
        self.fake.write_text(
            "import json, sys\n"
            f"response = 'x' * ({runner.FINAL_OUTPUT_TAIL_BYTES} + 128)\n"
            "print(json.dumps({'event': 'result', 'result': "
            "{'status': 'SUCCESS', 'response': response}}), flush=True)\n"
            "print('Error: Daily quota exhausted', file=sys.stderr, flush=True)\n"
            "sys.exit(1)\n",
            encoding="utf-8")

        result, code = self.run_provider()

        self.assertEqual((result["status"], code), ("uncertain_exit", 1))
        self.assertFalse(result["fallback_authorized"])
        self.assertTrue(result["fallback_blocked_by_pending"])
        self.assertFalse((self.root / "state" / "gemini-quota.json").exists())

    def test_oversized_partial_stream_line_is_discarded_once_and_reader_recovers(self):
        output = self.root / "oversized-stream"
        output.mkdir()
        stream = output / "stdout.log"
        stream.write_bytes(b"x" * 128)
        state = runner.new_progress_state("claude")
        started_wall, started_monotonic = time.time(), time.monotonic()

        with mock.patch.object(runner, "MAX_STREAM_LINE_BYTES", 96):
            snapshot, count = runner.refresh_progress(
                output, state, started_wall, started_monotonic)
            self.assertEqual(count, 0)
            self.assertEqual(snapshot["malformed_event_count"], 1)
            self.assertTrue(state["discarding_oversize_line"])
            self.assertEqual(state["remainder"], b"")

            # Re-reading without new bytes neither retains the oversized data
            # nor repeatedly counts the same malformed line.
            snapshot, count = runner.refresh_progress(
                output, state, started_wall, started_monotonic)
            self.assertEqual(count, 0)
            self.assertEqual(snapshot["malformed_event_count"], 1)

            with stream.open("ab") as handle:
                handle.write(
                    b"discarded-tail\n"
                    b'{"type":"result","subtype":"success","is_error":false,"result":"Done"}\n'
                )
            snapshot, count = runner.refresh_progress(
                output, state, started_wall, started_monotonic,
                adapter_state="finished", final=True)

        self.assertEqual(count, 1)
        self.assertFalse(state["discarding_oversize_line"])
        self.assertEqual(snapshot["malformed_event_count"], 1)
        self.assertEqual(snapshot["terminal"]["status"], "SUCCESS")

    def test_final_refresh_drains_complete_oversized_line_in_bounded_chunks(self):
        output = self.root / "complete-oversized-stream"
        output.mkdir()
        terminal = b'{"type":"result","subtype":"success","is_error":false,"result":"Done"}\n'
        (output / "stdout.log").write_bytes(b"x" * 200 + b"\n" + terminal)
        state = runner.new_progress_state("claude")
        started_wall, started_monotonic = time.time(), time.monotonic()

        with mock.patch.object(runner, "MAX_STREAM_LINE_BYTES", 96), \
                mock.patch.object(runner, "STREAM_READ_CHUNK_BYTES", 32):
            snapshot, count = runner.refresh_progress(
                output, state, started_wall, started_monotonic,
                adapter_state="finished", final=True)

        self.assertEqual(count, 1)
        self.assertEqual(snapshot["malformed_event_count"], 1)
        self.assertEqual(snapshot["terminal"]["status"], "SUCCESS")
        self.assertEqual(state["offset"], (output / "stdout.log").stat().st_size)
        self.assertEqual(state["remainder"], b"")

    def test_deeply_nested_json_is_malformed_and_finite_compaction_rejects_infinity(self):
        output = self.root / "nested-stream"
        output.mkdir()
        (output / "stdout.log").write_text("[" * 2000 + "]" * 2000 + "\n", encoding="utf-8")
        state = runner.new_progress_state("claude")
        snapshot, count = runner.refresh_progress(
            output, state, time.time(), time.monotonic(), final=True)
        self.assertEqual(count, 0)
        self.assertEqual(snapshot["malformed_event_count"], 1)

        self.assertIsNone(runner.compact_usage({"input_tokens": float("inf")}))
        self.assertEqual(
            runner.compact_label("sk-1234567890abcdefghijklmnop", default=None),
            None)
        self.assertEqual(runner.parse_claude_final_output("[" * 2000 + "]" * 2000),
                         (None, False, []))

    def test_atomic_writers_remove_temporary_files_when_replace_fails(self):
        for filename, writer, value in (
                ("value.json", runner.write_json, {"value": 1}),
                ("value.bin", runner.write_bytes, b"value")):
            with self.subTest(filename=filename):
                with mock.patch.object(runner.os, "replace", side_effect=OSError("replace failed")):
                    with self.assertRaisesRegex(OSError, "replace failed"):
                        writer(self.root / filename, value)
                self.assertEqual(list(self.root.glob("*.tmp")), [])

    def test_claude_progress_and_heartbeat_are_visible_while_process_is_running(self):
        self.fake.write_text(
            "import json, time\n"
            "print(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': 'live-session'}), flush=True)\n"
            "time.sleep(1.35)\n"
            "print(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False, 'result': 'Done'}), flush=True)\n",
            encoding="utf-8")
        self.args.role = "review"
        self.args.provider = "claude"
        self.settings["providers"]["claude"]["heartbeat_seconds"] = .05
        holder = {}

        def run():
            holder["value"] = self.run_provider()

        thread = threading.Thread(target=run)
        thread.start()
        observed_running = False
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and thread.is_alive():
            for progress_path in self.root.glob(".llm-output/agent-framework/*/progress.json"):
                try:
                    progress = runner.read_json(progress_path)
                    heartbeat = runner.read_json(progress_path.with_name("heartbeat.json"))
                except (OSError, ValueError):
                    continue
                if (progress.get("adapter_state") == "running" and
                        progress.get("stream_event_count", 0) >= 1 and
                        heartbeat.get("process_alive") is True):
                    observed_running = True
                    break
            if observed_running:
                break
            time.sleep(.01)
        thread.join(timeout=3)
        self.assertFalse(thread.is_alive())
        self.assertTrue(observed_running)
        self.assertEqual((holder["value"][0]["status"], holder["value"][1]), ("completed", 0))

    def test_claude_incremental_progress_and_terminal_success(self):
        """Claude stream-json telemetry writes atomic progress.json and completes on terminal result."""
        events = [
            {"type": "system", "session_id": "sess-claude-test-1", "subtype": "init"},
            {"type": "assistant", "message": {
                "content": [{"type": "tool_use", "name": "Read", "input": {"path": "C:\\secret\\path.py"}}],
                "usage": {"input_tokens": 15, "output_tokens": 5}
            }},
            {"type": "user", "message": {
                "content": [{"type": "tool_result", "content": "secret file content"}]
            }},
            {"type": "result", "subtype": "success", "is_error": False, "result": "Review summary text",
             "usage": {"input_tokens": 50, "output_tokens": 25, "cache_read_input_tokens": 10}}
        ]
        self.fake.write_text(
            "import json, time\n"
            f"events = {events!r}\n"
            "for e in events:\n"
            "    print(json.dumps(e), flush=True)\n"
            "    time.sleep(0.02)\n",
            encoding="utf-8"
        )
        self.args.role = "review"
        self.args.provider = "claude"
        self.settings["providers"]["claude"]["heartbeat_seconds"] = 0.01

        result, code = self.run_provider()
        self.assertEqual((result["status"], code), ("completed", 0))
        self.assertTrue(result["stream_terminal_seen"])
        self.assertIn("progress_path", result)

        progress = runner.read_json(result["progress_path"])
        self.assertEqual(progress["provider"], "claude")
        self.assertEqual(progress["adapter_state"], "finished")
        self.assertEqual(progress["stream_event_count"], 4)
        self.assertEqual(progress["completed_step_count"], 1)
        self.assertEqual(progress["terminal"]["status"], "SUCCESS")
        self.assertEqual(progress["usage"]["total_tokens"], 75)
        self.assertEqual(progress["usage"]["cache_read_tokens"], 10)
        self.assertEqual(progress["conversation_id"], "sess-claude-test-1")

        # Content exclusion check
        compact = json.dumps(progress)
        self.assertNotIn("secret", compact)
        self.assertNotIn("Review summary text", compact)

        heartbeat = runner.read_json(Path(result["logs"]) / "heartbeat.json")
        self.assertEqual(heartbeat["provider"], "claude")
        self.assertEqual(heartbeat["progress"]["stream_event_count"], 4)
        self.assertNotIn("secret", json.dumps(heartbeat))

    def test_transient_stream_errors_do_not_become_terminal_or_override_success(self):
        claude_events = [
            {"type": "error", "error": {"message": "retrying transient failure"}},
            {"type": "result", "subtype": "success", "is_error": False, "result": "Done"},
        ]
        self.fake.write_text(
            "import json\n"
            f"events = {claude_events!r}\n"
            "for event in events: print(json.dumps(event), flush=True)\n",
            encoding="utf-8")
        self.args.role = "review"
        self.args.provider = "claude"
        result, code = self.run_provider()
        self.assertEqual((result["status"], code), ("completed", 0))
        progress = runner.read_json(result["progress_path"])
        self.assertEqual(progress["terminal"]["status"], "SUCCESS")
        self.assertEqual(progress["last_error"]["summary"], "error")

    def test_quiet_heartbeat_all_providers(self):
        """Quiet period emits and records heartbeat for Gemini and Claude."""
        for provider_name in ("gemini", "claude"):
            with self.subTest(provider=provider_name):
                if provider_name == "claude":
                    self.fake.write_text(
                        "import time, json\n"
                        "time.sleep(0.12)\n"
                        "print(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False, 'result': 'Done'}))\n",
                        encoding="utf-8"
                    )
                    self.settings["providers"]["claude"]["heartbeat_seconds"] = 0.02
                    self.args.role = "review"
                    self.args.provider = "claude"
                    result, code = self.run_provider()
                else:
                    self.fake.write_text(
                        "import time, json\n"
                        "time.sleep(0.12)\n"
                        "print(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': 'Done'}}))\n",
                        encoding="utf-8"
                    )
                    self.settings["providers"]["gemini"]["heartbeat_seconds"] = 0.02
                    self.args.role = "implement"
                    self.args.provider = "gemini"
                    result, code = self.run_provider()

                self.assertEqual((result["status"], code), ("completed", 0))
                hb_file = Path(result["logs"]) / "heartbeat.json"
                self.assertTrue(hb_file.exists())
                hb = runner.read_json(hb_file)
                self.assertEqual(hb["provider"], provider_name)
                self.assertFalse(hb["process_alive"])
                self.assertIn("progress", hb)

    def test_success_failure_and_quota_classification_all_providers(self):
        """Validate terminal success, failure, and quota classification for Claude."""
        # 1. Claude Quota Error
        self.args.role = "review"
        self.args.provider = "claude"
        quota_event = {
            "type": "result",
            "subtype": "error",
            "is_error": True,
            "result": "You've hit your session limit · resets 3:00 pm (UTC)"
        }
        self.fake.write_text(
            "import json\n"
            "print(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': 'quota-test'}))\n"
            f"print(json.dumps({quota_event!r}))\n",
            encoding="utf-8")
        result, code = self.run_provider()
        self.assertEqual((result["status"], code), ("fallback_required", 20))
        self.assertEqual(result["fallback"]["model"], "gpt-6.3-astra")

        # 2. Claude Terminal Failure (non-quota)
        self.args.state_dir = str(self.root / "state-claude-err")
        err_event = {
            "type": "result",
            "subtype": "error",
            "is_error": True,
            "error": {"type": "invalid_request", "message": "Prompt too long"}
        }
        self.fake.write_text(f"import json\nprint(json.dumps({err_event!r}))\n", encoding="utf-8")
        result, code = self.run_provider()
        self.assertEqual((result["status"], code), ("provider_error", 1))

    def test_timeout_state_all_providers(self):
        """Timeout marks adapter state as timeout in progress.json and heartbeat.json for all providers."""
        for provider_name in ("gemini", "claude"):
            with self.subTest(provider=provider_name):
                workspace = self.root / f"timeout-{provider_name}"
                workspace.mkdir(parents=True, exist_ok=True)
                task_file = self.task_for(f"timeout-{provider_name}", [])
                args = argparse.Namespace(
                    role="review" if provider_name == "claude" else "implement",
                    workspace=str(workspace),
                    task_file=str(task_file),
                    config=str(self.config),
                    state_dir=str(self.root / f"state-{provider_name}"),
                    dry_run=False,
                    provider=provider_name,
                )
                self.fake.write_text("import time\ntime.sleep(2.0)\n", encoding="utf-8")
                if provider_name == "claude":
                    self.settings["providers"]["claude"].update(
                        timeout_seconds=0.05, termination_grace_seconds=0.05, heartbeat_seconds=0.02
                    )
                    runner.write_json(self.config, self.settings)
                    result, code = runner.execute(args)
                else:
                    self.settings["providers"]["gemini"].update(
                        timeout_seconds=0.05, termination_grace_seconds=0.05, heartbeat_seconds=0.02
                    )
                    runner.write_json(self.config, self.settings)
                    result, code = runner.execute(args)

                self.assertEqual((result["status"], code), ("timeout", 1))
                self.assertTrue(result["cleanup"]["attempted"])
                progress = runner.read_json(result["progress_path"])
                self.assertEqual(progress["adapter_state"], "timeout")
                hb = runner.read_json(Path(result["logs"]) / "heartbeat.json")
                self.assertEqual(hb["state"], "timeout")

    def test_malformed_and_missing_terminal_data_all_providers(self):
        """Missing or malformed terminal envelopes must remain uncertain and fail closed."""
        # Claude missing terminal result
        self.args.role = "review"
        self.args.provider = "claude"
        self.fake.write_text(
            "import json\n"
            "print(json.dumps({'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': 'thinking...'}]}}))\n",
            encoding="utf-8"
        )
        result, code = self.run_provider()
        self.assertEqual((result["status"], code), ("uncertain_exit", 1))
        self.assertFalse(result["stream_terminal_seen"])

        # Claude malformed result (non-dict or missing subtype)
        self.fake.write_text(
            "import json\n"
            "print(json.dumps({'type': 'result', 'subtype': None, 'is_error': 'not_a_bool'}))\n",
            encoding="utf-8"
        )
        result, code = self.run_provider()
        self.assertEqual((result["status"], code), ("uncertain_exit", 1))

    def test_mixed_stderr_all_providers(self):
        """Stderr noise does not corrupt valid terminal stdout; missing terminal is not repaired by stderr."""
        # Case 1: Valid stdout with noisy stderr completes successfully
        for provider_name in ("gemini", "claude"):
            with self.subTest(case="noisy_stderr_success", provider=provider_name):
                if provider_name == "claude":
                    self.args.role = "review"
                    self.args.provider = "claude"
                    self.fake.write_text(
                        "import json, sys\n"
                        "sys.stderr.write('Warning: plugin deprecation notice\\n[debug] loaded configs\\n')\n"
                        "print(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False, 'result': 'Approved'}))\n",
                        encoding="utf-8"
                    )
                    result, code = self.run_provider()
                else:
                    self.args.role = "implement"
                    self.args.provider = "gemini"
                    self.fake.write_text(
                        "import json, sys\n"
                        "sys.stderr.write('Warning: experimental feature flag enabled\\n')\n"
                        "print(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': 'Done'}}))\n",
                        encoding="utf-8"
                    )
                    result, code = self.run_provider()

                self.assertEqual((result["status"], code), ("completed", 0))

        # Case 2: Incomplete stdout with arbitrary stderr stays uncertain
        self.args.role = "implement"
        self.args.provider = "gemini"
        self.fake.write_text(
            "import json, sys\n"
            "print(json.dumps({'event': 'step_update', 'step_update': {'step_state': 'ACTIVE', 'step_type': 'tool'}}))\n"
            "sys.stderr.write('Error: syntax error occurred during execution\\n')\n"
            "sys.exit(1)\n",
            encoding="utf-8"
        )
        result, code = self.run_provider()
        self.assertEqual((result["status"], code), ("uncertain_exit", 1))
        self.assertTrue(result["fallback_blocked_by_pending"])

    def test_split_utf8_incremental_reader_comprehensive(self):
        """Shared incremental reader correctly handles 2-byte, 3-byte, and 4-byte UTF-8 split across chunks."""
        output = self.root / "split-utf8-test"
        output.mkdir()
        log = output / "stdout.log"

        # Events containing café (2-byte é), euro € (3-byte), and rocket 🚀 (4-byte)
        events = [
            {"event": "step_update", "step_update": {"step_type": "tool", "state": "ACTIVE", "tool_name": "café_tool"}},
            {"event": "step_update", "step_update": {"step_type": "tool", "state": "DONE", "tool_name": "café_tool"}},
            {"event": "result", "result": {"status": "SUCCESS", "response": "Cost: 100€ 🚀"}},
        ]
        raw_bytes = b"".join(json.dumps(e, ensure_ascii=False).encode("utf-8") + b"\n" for e in events)

        # Intentionally split in the middle of UTF-8 multibyte characters
        split1 = raw_bytes.index("é".encode("utf-8")) + 1
        split2 = raw_bytes.index("€".encode("utf-8")) + 1
        split3 = raw_bytes.index("🚀".encode("utf-8")) + 2

        splits = [0, split1, split2, split3, len(raw_bytes)]
        state = runner.new_progress_state("gemini")
        started_wall, started_monotonic = time.time(), time.monotonic()

        log.touch()
        for i in range(len(splits) - 1):
            chunk = raw_bytes[splits[i]:splits[i+1]]
            with log.open("ab") as stream:
                stream.write(chunk)
            final = (i == len(splits) - 2)
            snap, count = runner.refresh_progress(output, state, started_wall, started_monotonic,
                                                  adapter_state="running" if not final else "finished", final=final)

        self.assertEqual(state["malformed_event_count"], 0)
        self.assertEqual(state["event_count"], 3)
        self.assertEqual(state["terminal"]["status"], "SUCCESS")

        # Now test invalid UTF-8 bytes at EOF
        with log.open("ab") as stream:
            stream.write(b"\xff\xfe\n")
        snap, count = runner.refresh_progress(output, state, started_wall, started_monotonic, adapter_state="finished", final=True)
        self.assertEqual(state["malformed_event_count"], 1)

    def test_content_exclusion_rigorous_all_providers(self):
        """Guarantees that prompts, model output, tool parameters, shell commands, file contents, and tool outputs never appear in progress or heartbeat."""
        markers = [
            "SECRET_PROMPT_PAYLOAD",
            "SECRET_MODEL_RESPONSE_TEXT",
            "SECRET_REASONING_AND_THOUGHTS",
            "SECRET_TOOL_PARAMETERS_AND_ARGS",
            "SECRET_SHELL_COMMAND_LINE",
            "SECRET_FILE_CONTENTS_PAYLOAD",
            "SECRET_TOOL_OUTPUT_PAYLOAD",
        ]
        # Gemini loaded with markers
        gemini_events = [
            {"event": "init", "prompt": markers[0], "init": {"model": "gemini-4-hydrogen-medium"}},
            {"event": "step_update", "step_update": {
                "step_index": 1, "state": "ACTIVE", "step_type": "tool", "tool_name": "run_command",
                "tool_info": {"parameters": {"command": markers[4], "args": [markers[3]]}},
                "thinking": markers[2]
            }},
            {"event": "step_update", "step_update": {
                "step_index": 1, "state": "DONE", "step_type": "tool", "tool_name": "run_command",
                "tool_info": {"output": markers[6], "file_content": markers[5]}
            }},
            {"event": "result", "result": {"status": "SUCCESS", "response": markers[1]}}
        ]
        state_gemini = runner.new_progress_state("gemini")
        for e in gemini_events:
            runner.update_progress(state_gemini, e, "2026-09-16T12:00:00Z")
        gemini_snap = runner.progress_snapshot(state_gemini, time.time(), time.monotonic(), "finished")
        gemini_str = json.dumps(gemini_snap)
        for m in markers:
            self.assertNotIn(m, gemini_str, f"Gemini progress leaked {m}")

        # Claude loaded with markers
        claude_events = [
            {"type": "system", "prompt": markers[0], "session_id": "clean-session-1"},
            {"type": "assistant", "message": {
                "content": [
                    {"type": "text", "text": markers[1]},
                    {"type": "tool_use", "name": "Read", "input": {"path": markers[3], "file_contents": markers[5]}}
                ],
                "thinking": markers[2]
            }},
            {"type": "user", "message": {
                "content": [{"type": "tool_result", "content": markers[6]}]
            }},
            {"type": "result", "subtype": "success", "is_error": False, "result": markers[1]}
        ]
        state_claude = runner.new_progress_state("claude")
        for e in claude_events:
            runner.update_progress(state_claude, e, "2026-09-16T12:00:00Z")
        claude_snap = runner.progress_snapshot(state_claude, time.time(), time.monotonic(), "finished")
        claude_str = json.dumps(claude_snap)
        for m in markers:
            self.assertNotIn(m, claude_str, f"Claude progress leaked {m}")

        # DeepSeek loaded with markers
        deepseek_events = [
            {"type": "thread.started", "thread_id": "clean-thread-1", "prompt": markers[0]},
            {"type": "turn.started", "turn_id": "turn-1"},
            {"type": "item.started", "item": {
                "id": "it-1", "type": "command_execution", "command": markers[4], "args": [markers[3]],
                "thinking": markers[2]
            }},
            {"type": "item.completed", "item": {
                "id": "it-1", "type": "command_execution", "output": markers[6], "file_content": markers[5]
            }},
            {"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 10}},
            {"status": "SUCCESS", "response": markers[1]}
        ]
        state_ds = runner.new_progress_state("deepseek")
        for e in deepseek_events:
            runner.update_progress(state_ds, e, "2026-09-16T12:00:00Z")
        ds_snap = runner.progress_snapshot(state_ds, time.time(), time.monotonic(), "finished")
        ds_str = json.dumps(ds_snap)
        for m in markers:
            self.assertNotIn(m, ds_str, f"DeepSeek progress leaked {m}")


class JevGateTests(unittest.TestCase):
    def setUp(self):
        import hashlib
        self.hashlib = hashlib
        self.root = Path(__file__).resolve().parent.parent / ".llm-output" / str(uuid.uuid4())
        self.root.mkdir(parents=True)
        self.marker = self.root / "provider_started.marker"
        self.fake = self.root / "fake.py"
        self.fake.write_text(
            f"from pathlib import Path\nPath(r'{self.marker}').write_text('started', encoding='utf-8')\nprint('{{\"status\":\"SUCCESS\",\"response\":\"Done\"}}')",
            encoding="utf-8"
        )
        self.config_path = self.root / "config.json"
        self.settings = {
            "version": 9,
            "workflow": {
                "require_jev_evidence": True
            },
            "providers": {
                "gemini": {
                    "executable": [sys.executable, str(self.fake)],
                    "model": "gemini-4-hydrogen-medium",
                    "heartbeat_seconds": 0
                },
                "claude": {
                    "executable": [sys.executable, str(self.fake)],
                    "model": "claude-opus-5-6",
                    "effort": "medium",
                    "heartbeat_seconds": 0
                }
            },
            "timeout_seconds": 5,
            "heartbeat_seconds": 0
        }
        runner.write_json(self.config_path, self.settings)
        self.task_file = self.root / "task.json"
        self.base_task = {
            "objective": "Test",
            "acceptance_criteria": ["Done"],
            "owned_paths": [],
            "validation": [],
            "instructions_files": []
        }
        self.args = argparse.Namespace(
            role="implement",
            workspace=str(self.root),
            task_file=str(self.task_file),
            config=str(self.config_path),
            state_dir=str(self.root / "state"),
            dry_run=False,
            provider="gemini"
        )

    def write_task(self, extra):
        task = dict(self.base_task)
        task.update(extra)
        runner.write_json(self.task_file, task)
        return task

    def test_missing_jev_decision_rejected(self):
        """When require_jev_evidence is true, missing jev or stage decision raises ValueError and never launches provider."""
        # Missing jev
        self.write_task({})
        with self.assertRaises(ValueError):
            runner.execute(self.args)
        self.assertFalse(self.marker.exists())

        # Empty jev
        self.write_task({"jev": {}})
        with self.assertRaises(ValueError):
            runner.execute(self.args)
        self.assertFalse(self.marker.exists())

        # Implement role missing search
        self.write_task({"jev": {"review": {"status": "not_applicable", "reason": "foo"}}})
        with self.assertRaises(ValueError):
            runner.execute(self.args)
        self.assertFalse(self.marker.exists())

        # Review role missing review
        self.args.role = "review"
        self.args.provider = "claude"
        self.write_task({"jev": {"search": {"status": "not_applicable", "reason": "foo"}}})
        with self.assertRaises(ValueError):
            runner.execute(self.args)
        self.assertFalse(self.marker.exists())

    def test_malformed_stage_status_and_reason_rejected(self):
        """Malformed stage object, invalid status, or missing/empty reason raises ValueError."""
        # Non-dict stage
        self.write_task({"jev": {"search": "not_a_dict"}})
        with self.assertRaises(ValueError):
            runner.execute(self.args)
        self.assertFalse(self.marker.exists())

        # Invalid status
        self.write_task({"jev": {"search": {"status": "invalid_status"}}})
        with self.assertRaises(ValueError):
            runner.execute(self.args)
        self.assertFalse(self.marker.exists())

        # not_applicable missing reason
        self.write_task({"jev": {"search": {"status": "not_applicable"}}})
        with self.assertRaises(ValueError):
            runner.execute(self.args)
        self.assertFalse(self.marker.exists())

        # not_applicable empty string reason
        self.write_task({"jev": {"search": {"status": "not_applicable", "reason": ""}}})
        with self.assertRaises(ValueError):
            runner.execute(self.args)
        self.assertFalse(self.marker.exists())

        # not_applicable whitespace-only reason
        self.write_task({"jev": {"search": {"status": "not_applicable", "reason": "   \t  "}}})
        with self.assertRaises(ValueError):
            runner.execute(self.args)
        self.assertFalse(self.marker.exists())

        # not_applicable non-string reason
        self.write_task({"jev": {"search": {"status": "not_applicable", "reason": 123}}})
        with self.assertRaises(ValueError):
            runner.execute(self.args)
        self.assertFalse(self.marker.exists())

        # attempted missing result_path
        self.write_task({"jev": {"search": {"status": "attempted"}}})
        with self.assertRaises(ValueError):
            runner.execute(self.args)
        self.assertFalse(self.marker.exists())

        # attempted empty string result_path
        self.write_task({"jev": {"search": {"status": "attempted", "result_path": ""}}})
        with self.assertRaises(ValueError):
            runner.execute(self.args)
        self.assertFalse(self.marker.exists())

    def test_allowed_explicit_exemption(self):
        """Valid not_applicable status with specific non-empty reason is accepted in dry-run and execution."""
        # Implement stage exemption
        self.write_task({
            "jev": {
                "search": {
                    "status": "not_applicable",
                    "reason": "Exact lookup for known symbol"
                }
            }
        })
        self.args.dry_run = True
        meta, code = runner.execute(self.args)
        self.assertEqual(code, 0)
        self.assertEqual(meta["status"], "dry_run")
        self.assertIn("jev", meta)
        self.assertEqual(meta["jev"]["stage"], "search")
        self.assertEqual(meta["jev"]["decision"], "not_applicable")
        self.assertEqual(meta["jev"]["reason"], "Exact lookup for known symbol")
        self.assertFalse(self.marker.exists())

        # Normal execution
        self.args.dry_run = False
        res, code = runner.execute(self.args)
        self.assertEqual(code, 0)
        self.assertIn("jev", res)
        self.assertEqual(res["jev"]["decision"], "not_applicable")
        self.assertTrue(self.marker.exists())

        # Review stage exemption
        self.marker.unlink()
        self.args.role = "review"
        self.args.provider = "claude"
        self.write_task({
            "jev": {
                "review": {
                    "status": "not_applicable",
                    "reason": "Documentation-only change"
                }
            }
        })
        self.args.dry_run = True
        meta, code = runner.execute(self.args)
        self.assertEqual(code, 0)
        self.assertEqual(meta["jev"]["stage"], "review")
        self.assertEqual(meta["jev"]["decision"], "not_applicable")
        self.assertEqual(meta["jev"]["reason"], "Documentation-only change")

    def test_actual_search_and_review_outputs_accepted(self):
        """Valid search and review helper JSON outputs inside workspace are accepted."""
        # 1. Search evidence
        search_ev_path = self.root / "search_output.json"
        runner.write_json(search_ev_path, {
            "command": "search",
            "status": "complete",
            "workspace": str(self.root),
            "coverage": {"complete": True, "reasons": []},
            "results": [{"path": "foo.py", "score": 0.9}]
        })
        self.write_task({
            "jev": {
                "search": {
                    "status": "attempted",
                    "result_path": "search_output.json"
                }
            }
        })
        self.args.dry_run = True
        meta, code = runner.execute(self.args)
        self.assertEqual(code, 0)
        self.assertIn("jev", meta)
        self.assertEqual(meta["jev"]["stage"], "search")
        self.assertEqual(meta["jev"]["decision"], "attempted")
        self.assertEqual(meta["jev"]["status"], "complete")
        self.assertEqual(meta["jev"]["result_path"], "search_output.json")
        self.assertEqual(meta["jev"]["coverage"], {"complete": True, "reasons": []})
        self.assertNotIn("results", meta["jev"])

        # 2. Review evidence
        diff_file = self.root / "candidate.diff"
        diff_bytes = b"--- a/foo.py\n+++ b/foo.py\n@@ -1 +1 @@\n-print(1)\n+print(2)\n"
        diff_file.write_bytes(diff_bytes)
        diff_sha = self.hashlib.sha256(diff_bytes).hexdigest()

        review_ev_path = self.root / "review_output.json"
        runner.write_json(review_ev_path, {
            "command": "review",
            "status": "complete",
            "diff_sha256": diff_sha,
            "coverage": {"complete": True, "reasons": []},
            "focus": [{"category": "coordination", "hunk": 0, "probability": 0.8}],
            "focus_count": 1,
            "unknown_count": 0
        })
        self.args.role = "review"
        self.args.provider = "claude"
        self.write_task({
            "review": {
                "diff_path": "candidate.diff"
            },
            "jev": {
                "review": {
                    "status": "attempted",
                    "result_path": "review_output.json"
                }
            }
        })
        meta, code = runner.execute(self.args)
        self.assertEqual(code, 0)
        self.assertEqual(meta["jev"]["stage"], "review")
        self.assertEqual(meta["jev"]["decision"], "attempted")
        self.assertEqual(meta["jev"]["status"], "complete")
        self.assertEqual(meta["jev"]["diff_sha256"], diff_sha)
        self.assertEqual(meta["jev"]["focus_count"], 1)
        self.assertNotIn("focus", meta["jev"])

    def test_partial_unavailable_and_error_continuation(self):
        """Real partial, unavailable, and error helper outputs are accepted and carry diagnostics."""
        # Partial search output
        ev_path = self.root / "partial_search.json"
        runner.write_json(ev_path, {
            "command": "search",
            "status": "partial",
            "workspace": str(self.root),
            "coverage": {"complete": False, "reasons": ["budget_reached"]}
        })
        self.write_task({"jev": {"search": {"status": "attempted", "result_path": "partial_search.json"}}})
        self.args.dry_run = True
        meta, code = runner.execute(self.args)
        self.assertEqual(code, 0)
        self.assertEqual(meta["jev"]["status"], "partial")
        self.assertFalse(meta["jev"]["coverage"]["complete"])

        # Unavailable search output
        ev_path = self.root / "unavail_search.json"
        runner.write_json(ev_path, {
            "command": "search",
            "status": "unavailable",
            "workspace": str(self.root),
            "error": "TypeSafe API temporarily unavailable"
        })
        self.write_task({"jev": {"search": {"status": "attempted", "result_path": "unavail_search.json"}}})
        meta, code = runner.execute(self.args)
        self.assertEqual(code, 0)
        self.assertEqual(meta["jev"]["status"], "unavailable")
        self.assertEqual(meta["jev"]["error"], "TypeSafe API temporarily unavailable")

        # Error review output (may lack diff_sha256)
        ev_path = self.root / "error_review.json"
        runner.write_json(ev_path, {
            "command": "review",
            "status": "error",
            "error": "Invalid diff hunk format"
        })
        self.args.role = "review"
        self.args.provider = "claude"
        self.write_task({"jev": {"review": {"status": "attempted", "result_path": "error_review.json"}}})
        meta, code = runner.execute(self.args)
        self.assertEqual(code, 0)
        self.assertEqual(meta["jev"]["status"], "error")
        self.assertEqual(meta["jev"]["error"], "Invalid diff hunk format")

    def test_doctor_and_inspect_rejected(self):
        """Diagnostic doctor or inspect output is rejected as actual helper evidence."""
        for cmd in ("doctor", "inspect"):
            with self.subTest(cmd=cmd):
                ev_path = self.root / f"{cmd}.json"
                runner.write_json(ev_path, {"command": cmd, "status": "complete"})
                self.write_task({"jev": {"search": {"status": "attempted", "result_path": f"{cmd}.json"}}})
                with self.assertRaises(ValueError):
                    runner.execute(self.args)
                self.assertFalse(self.marker.exists())

    def test_mismatched_workspace_rejected(self):
        """Search evidence workspace that does not match active workspace is rejected."""
        ev_path = self.root / "other_ws.json"
        runner.write_json(ev_path, {
            "command": "search",
            "status": "complete",
            "workspace": str(self.root.parent / "different_workspace"),
            "coverage": {"complete": True, "reasons": []}
        })
        self.write_task({"jev": {"search": {"status": "attempted", "result_path": "other_ws.json"}}})
        with self.assertRaises(ValueError):
            runner.execute(self.args)
        self.assertFalse(self.marker.exists())

    def test_stale_review_hashes_rejected(self):
        """Review evidence whose diff_sha256 does not match task.review.diff_path is rejected."""
        diff_file = self.root / "candidate.diff"
        diff_file.write_bytes(b"diff content 1")
        actual_sha = self.hashlib.sha256(b"diff content 1").hexdigest()
        stale_sha = self.hashlib.sha256(b"different content").hexdigest()

        ev_path = self.root / "stale_review.json"
        runner.write_json(ev_path, {
            "command": "review",
            "status": "complete",
            "diff_sha256": stale_sha,
            "coverage": {"complete": True, "reasons": []}
        })
        self.args.role = "review"
        self.args.provider = "claude"
        self.write_task({
            "review": {"diff_path": "candidate.diff"},
            "jev": {"review": {"status": "attempted", "result_path": "stale_review.json"}}
        })
        with self.assertRaises(ValueError):
            runner.execute(self.args)
        self.assertFalse(self.marker.exists())

    def test_unsafe_paths_and_bounded_input(self):
        """Outside-workspace paths, traversal, and oversized or malformed inputs are rejected."""
        # Traversal ..
        self.write_task({"jev": {"search": {"status": "attempted", "result_path": "../escape.json"}}})
        with self.assertRaises(ValueError):
            runner.execute(self.args)

        # Outside workspace
        outside_file = self.root.parent / "outside.json"
        runner.write_json(outside_file, {"command": "search", "status": "complete"})
        self.write_task({"jev": {"search": {"status": "attempted", "result_path": str(outside_file)}}})
        with self.assertRaises(ValueError):
            runner.execute(self.args)

        # Nonexistent file
        self.write_task({"jev": {"search": {"status": "attempted", "result_path": "missing.json"}}})
        with self.assertRaises(ValueError):
            runner.execute(self.args)

        # Oversized file (> 1 MB)
        oversized = self.root / "oversized.json"
        oversized.write_bytes(b"{" + b" " * (1024 * 1024 + 10) + b"}")
        self.write_task({"jev": {"search": {"status": "attempted", "result_path": "oversized.json"}}})
        with self.assertRaises(ValueError):
            runner.execute(self.args)

        # Malformed JSON
        malformed = self.root / "malformed.json"
        malformed.write_text("{not json", encoding="utf-8")
        self.write_task({"jev": {"search": {"status": "attempted", "result_path": "malformed.json"}}})
        with self.assertRaises(ValueError):
            runner.execute(self.args)

        # JSON array instead of dict
        arr_file = self.root / "array.json"
        arr_file.write_text("[]", encoding="utf-8")
        self.write_task({"jev": {"search": {"status": "attempted", "result_path": "array.json"}}})
        with self.assertRaises(ValueError):
            runner.execute(self.args)

        self.assertFalse(self.marker.exists())

    def test_fabricated_success_rejected(self):
        """Helper reporting status 'complete' while coverage.complete is False is rejected."""
        ev_path = self.root / "fabricated.json"
        runner.write_json(ev_path, {
            "command": "search",
            "status": "complete",
            "workspace": str(self.root),
            "coverage": {"complete": False, "reasons": ["unscored_candidates"]}
        })
        self.write_task({"jev": {"search": {"status": "attempted", "result_path": "fabricated.json"}}})
        with self.assertRaises(ValueError):
            runner.execute(self.args)
        self.assertFalse(self.marker.exists())

    def test_opt_out_and_legacy_behavior(self):
        """When workflow.require_jev_evidence is false or absent, tasks without jev run without error."""
        # 1. Explicit opt-out (require_jev_evidence: false)
        self.settings["workflow"]["require_jev_evidence"] = False
        runner.write_json(self.config_path, self.settings)
        self.write_task({})
        self.args.dry_run = True
        meta, code = runner.execute(self.args)
        self.assertEqual(code, 0)
        self.assertEqual(meta["status"], "dry_run")
        self.assertNotIn("jev", meta)

        # 2. Legacy config without workflow section
        self.settings.pop("workflow", None)
        runner.write_json(self.config_path, self.settings)
        meta, code = runner.execute(self.args)
        self.assertEqual(code, 0)
        self.assertEqual(meta["status"], "dry_run")
        self.assertNotIn("jev", meta)


    def test_opt_out_and_legacy_ignore_present_stages(self):
        for gate_setting in (False, None):
            settings = {key: value for key, value in self.settings.items() if key != "workflow"}
            if gate_setting is not None:
                settings["workflow"] = {"require_jev_evidence": gate_setting}
            runner.write_json(self.config_path, settings)
            for role, provider, stage in (("implement", "gemini", "search"), ("review", "claude", "review")):
                for decision in ({"status": "attempted", "result_path": "deleted-evidence.json"}, "legacy metadata"):
                    with self.subTest(setting=gate_setting, role=role, decision=decision):
                        self.args.role, self.args.provider = role, provider
                        self.write_task({"jev": {stage: decision}})
                        payload = ({"status": "SUCCESS", "response": "Done"} if role == "implement"
                                   else {"type": "result", "subtype": "success", "is_error": False})
                        self.fake.write_text(
                            f"from pathlib import Path\nPath({str(self.marker)!r}).touch()\n"
                            f"print({json.dumps(payload)!r})\n", encoding="utf-8")
                        result, code = runner.execute(self.args)
                        self.assertEqual((result["status"], code), ("completed", 0))
                        self.assertNotIn("jev", result)
                        self.assertTrue(self.marker.exists())
                        self.marker.unlink()

    def test_utf8_bom_evidence_and_utf16_diagnostic(self):
        path = self.root / "encoded.json"
        report = {"command": "search", "status": "partial", "workspace": str(self.root),
                  "coverage": {"complete": False, "reasons": ["operation_budget_reached"]}}
        self.write_task({"jev": {"search": {"status": "attempted", "result_path": "encoded.json"}}})
        self.args.dry_run = True
        path.write_text(json.dumps(report), encoding="utf-8-sig")
        metadata, code = runner.execute(self.args)
        self.assertEqual(code, 0)
        self.assertEqual(metadata["jev"]["status"], "partial")
        self.assertEqual(metadata["jev"]["coverage"], report["coverage"])
        path.write_text(json.dumps(report), encoding="utf-16")
        with self.assertRaisesRegex(ValueError, "UTF-16.*UTF-8"):
            runner.execute(self.args)
        self.assertFalse(self.marker.exists())

    def test_workflow_runtime_types_rejected(self):
        self.write_task({"jev": {"search": {"status": "not_applicable", "reason": "Exact symbol lookup"}}})
        for workflow in (None, [], "invalid", {"require_jev_evidence": 1}, {"require_jev_evidence": "true"}):
            with self.subTest(workflow=workflow):
                settings = {**self.settings, "workflow": workflow}
                runner.write_json(self.config_path, settings)
                with self.assertRaisesRegex(ValueError, "workflow.*must be (an object|a boolean)"):
                    runner.execute(self.args)
                self.assertFalse(self.marker.exists())

    def test_hardlinked_evidence_rejected(self):
        source = self.root / "source.json"
        runner.write_json(source, {"command": "search", "status": "complete", "workspace": str(self.root)})
        link = self.root / "hardlink.json"
        try:
            os.link(source, link)
        except OSError as exc:
            self.skipTest(f"Hardlinks unavailable: {exc}")
        self.write_task({"jev": {"search": {"status": "attempted", "result_path": "hardlink.json"}}})
        with self.assertRaisesRegex(ValueError, "without links or hardlinks"):
            runner.execute(self.args)
        self.assertFalse(self.marker.exists())

    def test_symlinked_evidence_rejected(self):
        source = self.root / "source.json"
        runner.write_json(source, {"command": "search", "status": "complete", "workspace": str(self.root)})
        link = self.root / "symlink.json"
        try:
            link.symlink_to(source)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"Symlinks unavailable: {exc}")
        self.write_task({"jev": {"search": {"status": "attempted", "result_path": "symlink.json"}}})
        with self.assertRaisesRegex(ValueError, "without links or hardlinks"):
            runner.execute(self.args)
        self.assertFalse(self.marker.exists())


class MuseApiCliTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(__file__).resolve().parent.parent / ".llm-output" / ("meta_cli_" + uuid.uuid4().hex)
        self.root.mkdir(parents=True)
        self.config_path = self.root / "routing.json"
        config = runner.read_json(Path(__file__).resolve().parent.parent / "routing.example.json")
        config["providers"]["muse"]["executable"] = [sys.executable, "offline-muse.py"]
        runner.write_json(self.config_path, config)
        self.task = self.root / "task.json"
        runner.write_json(self.task, {"objective": "Offline", "owned_paths": ["owned.py"],
                                      "acceptance_criteria": [], "validation": [], "instructions_files": [],
                                      "jev": {"search": {"status": "not_applicable", "reason": "Offline CLI authentication fixture"}}})

    def cli(self, command):
        output = io.StringIO()
        with mock.patch.object(sys, "argv", ["runner", *command, "--config", str(self.config_path),
                                             "--state-dir", str(self.root / "state")]), \
                mock.patch.object(sys, "stdout", output), \
                mock.patch.object(runner.subprocess, "Popen", side_effect=AssertionError("local only")):
            code = runner.main()
        return json.loads(output.getvalue()), code

    def test_api_option_accepted_on_all_four_command_surfaces(self):
        selection = ["--provider", "muse", "--muse-auth", "api"]
        launch = ["--workspace", str(self.root), "--task-file", str(self.task), "--dry-run"]
        for command in (["status"], ["status", "--activity", "implementation"],
                        ["implement", *launch], ["dispatch", "--activity", "implementation", *launch],
                        ["quota-set", "--reason", "Operator API limit"]):
            with self.subTest(command=command):
                result, code = self.cli([*command, *selection])
                self.assertEqual(code, 0, result)
                if "routes" in result:
                    items = result["routes"]
                elif "result" in result:
                    items = [result["result"]]
                else:
                    items = [result]
                for item in items:
                    self.assertEqual(item["muse_auth"], "api")
                    self.assertTrue(item["quota_path"].endswith("muse-api-quota.json"))

    def test_api_option_rejects_implicit_provider_wrong_provider_profile_and_review(self):
        launch = ["--workspace", str(self.root), "--task-file", str(self.task), "--dry-run"]
        commands = [
            ["status"], ["status", "--provider", "gemini"],
            ["status", "--activity", "implementation", "--profile", "muse-wonder"],
            ["status", "--activity", "implementation", "--provider", "muse", "--profile", "muse-wonder"],
            ["quota-set", "--provider", "claude", "--reason", "limit"],
            ["implement", *launch], ["implement", "--provider", "gemini", *launch],
            ["review", "--provider", "muse", *launch],
            ["dispatch", "--activity", "implementation", *launch],
            ["dispatch", "--activity", "implementation", "--profile", "muse-wonder", *launch]]
        for command in commands:
            with self.subTest(command=command):
                result, code = self.cli([*command, "--muse-auth", "api"])
                self.assertEqual(code, 1, result)
                self.assertIn("error", result)

    def test_windows_user_key_reader_never_uses_a_shell(self):
        registry = mock.MagicMock()
        registry.QueryValueEx.return_value = ("dummy-registry-key", 1)
        with mock.patch.object(sys, "platform", "win32"), \
                mock.patch.dict(sys.modules, {"winreg": registry}), \
                mock.patch.object(runner.subprocess, "run", side_effect=AssertionError("no shell")):
            self.assertEqual(runner.windows_user_secret("META_API_KEY"), "dummy-registry-key")
            registry.QueryValueEx.assert_called_once_with(registry.OpenKey.return_value.__enter__.return_value, "META_API_KEY")
            registry.OpenKey.side_effect = PermissionError("User environment unavailable")
            self.assertIsNone(runner.windows_user_secret("META_API_KEY"))


class NeonProfileAndCommandTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(__file__).resolve().parent.parent / ".llm-output" / str(uuid.uuid4())
        self.root.mkdir(parents=True)
        self.home = self.root / "home"
        self.reader_file = self.home / ".gemini" / "config" / "agents" / "framework-reader.md"
        self.reader_file.parent.mkdir(parents=True)
        self.reader_file.write_text(
            "---\nname: framework-reader\ndescription: Framework static reader.\n"
            "tools:\n  - view_file\n  - grep_search\n"
            "mainAgent: true\nsubagent: false\ncommandExecutionPolicy: off\n"
            "mcpServers: []\nskills: []\nplugins: []\n---\n",
            encoding="utf-8",
        )
        self.fake = self.root / "fake_agy.py"
        self.argv_log = self.root / "seen_argv.json"
        self.fake.write_text(
            f"import json, pathlib, sys\n"
            f"pathlib.Path({str(self.argv_log)!r}).write_text(json.dumps(sys.argv[1:]), encoding='utf-8')\n"
            "print(json.dumps({'status': 'SUCCESS', 'response': 'Done'}))\n",
            encoding="utf-8",
        )
        self.task = self.root / "task.json"
        runner.write_json(self.task, {
            "objective": "Test Neon routing",
            "acceptance_criteria": ["Done"],
            "owned_paths": ["scripts/provider_runner.py"],
            "validation": [],
            "instructions_files": [],
        })
        self.config_path = self.root / "routing.json"
        self.state_dir = self.root / "state"
        self.config = {
            "providers": {
                "gemini": {
                    "executable": [sys.executable, str(self.fake)],
                    "model": "gemini-4-hydrogen-medium",
                    "effort": "medium",
                    "reader_agent": "framework-reader",
                    "reader_agent_file": str(self.reader_file),
                    "heartbeat_seconds": 0,
                }
            },
            "profiles": {
                "gemini-neon": {"provider": "gemini", "model": "gemini-4-neon-medium", "effort": "medium"},
                "gemini-neon-high": {"provider": "gemini", "model": "gemini-4-neon-high", "effort": "high"},
                "gemini-neon-orchestrator": {"provider": "gemini", "model": "gemini-pro-orchestrator-neon"},
                "custom-orch-alias": {"provider": "gemini", "model": "gemini-pro-orchestrator-neon"},
            },
            "activities": {
                "planning": ["gemini-neon", "gemini-neon-high"],
                "implementation": ["gemini-neon-orchestrator", "gemini-neon"],
                "implementation_complex": ["gemini-neon-orchestrator", "gemini-neon-high"],
                "implementation_long_horizon": ["gemini-neon-orchestrator", "gemini-neon-high"],
                "orchestration": ["custom-orch-alias"],
            },
            "timeout_seconds": 5,
            "heartbeat_seconds": 0,
        }

    def _args(self, **kwargs):
        base = dict(activity=None, profile=None, provider=None, workspace=str(self.root),
                    task_file=str(self.task), config=str(self.config_path),
                    state_dir=str(self.state_dir), dry_run=False, review_reason=None,
                    muse_profile=None, review_effort=None, muse_auth=None)
        base.update(kwargs)
        return argparse.Namespace(**base)

    def test_standalone_neon_profiles_pass_model_effort_and_static_reader(self):
        with mock.patch("pathlib.Path.home", return_value=self.home):
            for profile_name, expected_model, expected_effort in (
                ("gemini-neon", "gemini-4-neon-medium", "medium"),
                ("gemini-neon-high", "gemini-4-neon-high", "high"),
            ):
                with self.subTest(profile=profile_name):
                    _, eff = runner.effective_activity_provider(self.config, profile_name)
                    plan_cmd = runner.command_for("review", eff, "plan", 30, self.root,
                                                  eff["effort"], provider_name="gemini", activity="planning")
                    self.assertEqual(plan_cmd[plan_cmd.index("--model") + 1], expected_model)
                    self.assertEqual(plan_cmd[plan_cmd.index("--effort") + 1], expected_effort)
                    self.assertEqual(plan_cmd[plan_cmd.index("--agent") + 1], "framework-reader")

                    write_cmd = runner.command_for("implement", eff, "write", 30, self.root,
                                                   eff["effort"], provider_name="gemini", activity="implementation")
                    self.assertEqual(write_cmd[write_cmd.index("--model") + 1], expected_model)
                    self.assertEqual(write_cmd[write_cmd.index("--effort") + 1], expected_effort)
                    self.assertIn("--mode", write_cmd)
                    self.assertIn("accept-edits", write_cmd)

    def test_orchestrator_model_omits_effort_in_status_dry_run_real_run_and_custom_profile(self):
        runner.write_json(self.config_path, self.config)
        status, code = runner.activity_status(self._args(activity="implementation"))
        self.assertEqual(code, 0)
        orch_entry = status["routes"][0]
        self.assertEqual(orch_entry["profile"], "gemini-neon-orchestrator")
        self.assertEqual(orch_entry["model"], "gemini-pro-orchestrator-neon")
        self.assertIsNone(orch_entry["effort"])

        # Custom profile nickname still keys off exact model ID, not profile name.
        orch_status, code = runner.activity_status(self._args(activity="orchestration"))
        self.assertEqual(code, 0)
        self.assertEqual(orch_status["routes"][0]["profile"], "custom-orch-alias")
        self.assertIsNone(orch_status["routes"][0]["effort"])

        dry, code = runner.dispatch_activity(self._args(activity="implementation", profile="gemini-neon-orchestrator", dry_run=True))
        self.assertEqual((dry["status"], code), ("dry_run", 0))
        self.assertIsNone(dry["result"]["effort"])
        self.assertNotIn("--effort", dry["result"]["command"])
        self.assertEqual(dry["result"]["command"][dry["result"]["command"].index("--model") + 1],
                         "gemini-pro-orchestrator-neon")

        real, code = runner.dispatch_activity(self._args(activity="implementation", profile="gemini-neon-orchestrator", dry_run=False))
        self.assertEqual((real["status"], code), ("completed", 0))
        self.assertIsNone(real["result"]["effort"])
        seen_argv = runner.read_json(self.argv_log)
        self.assertNotIn("--effort", seen_argv)
        self.assertEqual(seen_argv[seen_argv.index("--model") + 1], "gemini-pro-orchestrator-neon")
        prompt = seen_argv[seen_argv.index("--print") + 1]
        self.assertIn("built-in Neon planner and configured executor within this session", prompt)
        self.assertNotIn("Hydrogen", prompt)
        self.assertIn("Do not launch additional agents or providers", prompt)

    def test_orchestrator_rejects_explicit_effort(self):
        for bad_effort in ("low", "medium", "high", "xhigh", ""):
            with self.subTest(effort=bad_effort):
                bad_cfg = runner.copy.deepcopy(self.config)
                bad_cfg["profiles"]["gemini-neon-orchestrator"]["effort"] = bad_effort
                with self.assertRaisesRegex(ValueError, "manages effort internally"):
                    runner.validate_activity_registry(bad_cfg)
                with self.assertRaisesRegex(ValueError, "manages effort internally"):
                    runner.effective_activity_provider(bad_cfg, "gemini-neon-orchestrator")

        orch_provider = {"executable": "agy", "model": "gemini-pro-orchestrator-neon"}
        with self.assertRaisesRegex(ValueError, "manages effort internally"):
            runner.command_for("implement", orch_provider, "work", 30, self.root,
                               "medium", provider_name="gemini", activity="implementation")
        with self.assertRaisesRegex(ValueError, "manages effort internally"):
            runner.command_for("implement", {**orch_provider, "effort": "medium"}, "work", 30, self.root,
                               provider_name="gemini", activity="implementation")

    def test_orchestrator_blocked_from_static_read_chains_only(self):
        for static_activity in ("planning", "exploration", "independent_review", "structured_thinking"):
            with self.subTest(activity=static_activity):
                bad_cfg = runner.copy.deepcopy(self.config)
                bad_cfg["activities"][static_activity] = ["custom-orch-alias"]
                with self.assertRaisesRegex(ValueError, "not allowed in read-only activity"):
                    runner.validate_activity_registry(bad_cfg)

        orch_provider = {"executable": "agy", "model": "gemini-pro-orchestrator-neon",
                         "reader_agent": "framework-reader", "reader_agent_file": str(self.reader_file)}
        with mock.patch("pathlib.Path.home", return_value=self.home):
            with self.assertRaisesRegex(ValueError, "not allowed in read-only activity"):
                runner.command_for("review", orch_provider, "plan", 30, self.root,
                                   provider_name="gemini", activity="planning")

        # Direct execute guard if registry validation was bypassed.
        runner.write_json(self.config_path, self.config)
        with self.assertRaisesRegex(ValueError, "not allowed in read-only activity"):
            runner.execute(self._args(role="review", activity="planning", profile="custom-orch-alias", provider="gemini"))

        # Orchestration still requires allow_delegation=true and owned_paths.
        orch_task = self.root / "orch-task.json"
        runner.write_json(orch_task, {"objective": "Orchestrate", "owned_paths": ["scripts/provider_runner.py"]})
        with self.assertRaisesRegex(ValueError, "explicitly authorize child dispatch"):
            runner.dispatch_activity(self._args(activity="orchestration", task_file=str(orch_task), dry_run=True))


if __name__ == "__main__":
    unittest.main()
