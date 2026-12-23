#!/usr/bin/env python3
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import re
import sys
import types
import unittest
import urllib.error
import urllib.request
from email.message import Message
from pathlib import Path
from typing import Any
from unittest import mock


REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = REPO_ROOT / "scripts" / "authentik_blueprint_sync.py"


def load_script():
    spec = importlib.util.spec_from_file_location("authentik_blueprint_sync", SCRIPT_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load script from {SCRIPT_PATH}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["authentik_blueprint_sync"] = mod
    spec.loader.exec_module(mod)
    return mod


class FakeBlueprintClient:
    """Queues an apply as Authentik does: the request returns at once, and the task
    runs only after the tasks have been listed ``polls_while_queued`` more times.

    Sleeping is faked too, so the client and the fake sleep end a loop that never finishes."""

    REQUEST_LIMIT = 1000

    def __init__(
        self,
        *,
        available: list[dict[str, Any]],
        instances: list[dict[str, Any]],
        post_apply_updates: dict[str, Any] | None = None,
        final_snapshot_updates: dict[str, Any] | None = None,
        polls_while_queued: int = 1,
    ):
        self.available = available
        self.instances = instances
        self.post_apply_updates = post_apply_updates
        self.final_snapshot_updates = final_snapshot_updates
        self.polls_while_queued = polls_while_queued
        # The file watcher's own apply, which failed before this run.
        self.tasks = [{"message_id": "earlier", "state": "rejected", "rel_obj_id": item["pk"]} for item in instances]
        self.while_queued: Any = lambda: None
        self.instance_list_requests = 0
        self.created: list[dict[str, Any]] = []
        self.updated: list[tuple[str, dict[str, Any]]] = []
        self.applied: list[str] = []
        self.requested: list[tuple[str, str, dict[str, Any] | None]] = []

    def record(self, method: str, path: str, payload: dict[str, Any] | None = None) -> None:
        self.requested.append((method, path, payload))
        if len(self.requested) > self.REQUEST_LIMIT:
            raise AssertionError(f"The sync never stops asking: {method} {path}")

    def get_paginated(self, path: str) -> list[dict[str, Any]]:
        self.record("GET", path)
        if path == "/api/v3/managed/blueprints/?page_size=200":
            self.instance_list_requests += 1
            if self.instance_list_requests == 2 and self.final_snapshot_updates is not None:
                self.instances[0].update(self.final_snapshot_updates)
            return [dict(item) for item in self.instances]
        if path.startswith("/api/v3/tasks/tasks/?rel_obj_id="):
            pk = path.removeprefix("/api/v3/tasks/tasks/?rel_obj_id=").partition("&")[0]
            tasks = [task for task in self.tasks if task["rel_obj_id"] == pk]
            for task in tasks:
                if task["state"] == "queued":
                    task["polls_left"] -= 1
                    self.while_queued()
                    if task["polls_left"] < 0:
                        self.run(task)
            return [dict(task) for task in tasks]
        raise AssertionError(f"Unexpected paginated path: {path}")

    def run(self, task: dict[str, Any]) -> None:
        task["state"] = "done"
        instance = next(item for item in self.instances if item["pk"] == task["rel_obj_id"])
        available = next(item for item in self.available if item["path"] == instance["path"])
        instance.update(status="successful", last_applied="later", last_applied_hash=available.get("hash"))
        instance.update(self.post_apply_updates or {})

    def request_json(
        self,
        method: str,
        path_or_url: str,
        *,
        payload: dict[str, Any] | None = None,
    ) -> Any:
        self.record(method, path_or_url, payload)
        if method == "GET" and path_or_url == "/api/v3/managed/blueprints/available/":
            return list(self.available)
        if method == "POST" and path_or_url == "/api/v3/managed/blueprints/":
            created = {
                "pk": "created-pk",
                "name": payload["name"],
                "path": payload["path"],
                "enabled": payload["enabled"],
                "status": "successful",
                "last_applied": None,
                "last_applied_hash": None,
            }
            self.created.append(dict(payload))
            self.instances.append(created)
            return created
        if method == "PATCH" and path_or_url.startswith("/api/v3/managed/blueprints/"):
            pk = path_or_url.removeprefix("/api/v3/managed/blueprints/").removesuffix("/")
            self.updated.append((pk, dict(payload)))
            instance = next(item for item in self.instances if item["pk"] == pk)
            instance.update(payload)
            return instance
        if method == "POST" and path_or_url.endswith("/apply/"):
            pk = path_or_url.removeprefix("/api/v3/managed/blueprints/").removesuffix("/apply/")
            self.applied.append(pk)
            self.tasks.append({
                "message_id": f"apply-{len(self.applied)}", "state": "queued", "rel_obj_id": pk,
                "polls_left": self.polls_while_queued,
            })
            return dict(next(item for item in self.instances if item["pk"] == pk))
        if method == "GET" and path_or_url.startswith("/api/v3/managed/blueprints/"):
            pk = path_or_url.removeprefix("/api/v3/managed/blueprints/").removesuffix("/")
            return dict(next(item for item in self.instances if item["pk"] == pk))
        raise AssertionError(f"Unexpected request: {method} {path_or_url}")


GROUPS_PATH = "custom/10-groups.yaml"


def groups_instance(**overrides: Any) -> dict[str, Any]:
    instance = {
        "pk": "instance-pk",
        "name": "repo-auth-groups",
        "path": GROUPS_PATH,
        "enabled": True,
        "status": "successful",
        "last_applied": "earlier",
        "last_applied_hash": "abc",
    }
    instance.update(overrides)
    return instance


def groups_client(available_hash: str | None, *instances: dict[str, Any], **options: Any) -> FakeBlueprintClient:
    available = {"path": GROUPS_PATH}
    if available_hash is not None:
        available["hash"] = available_hash
    return FakeBlueprintClient(available=[available], instances=list(instances), **options)


class AuthentikBlueprintIdempotencyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = load_script()

    def setUp(self):
        self.original_plan = self.mod.blueprint_plan
        self.mod.blueprint_plan = lambda flow_slugs: [("repo-auth-groups", "10-groups.yaml")]
        sleep = mock.patch.object(self.mod.time, "sleep", side_effect=[None] * 1000)
        self.sleep = sleep.start()
        self.addCleanup(sleep.stop)

    def tearDown(self):
        self.mod.blueprint_plan = self.original_plan

    def test_matching_hash_skips_apply_and_reports_unchanged(self):
        client = groups_client("abc", groups_instance())

        result = self.mod.reconcile_blueprint_instances(client, [])

        self.assertFalse(result["changed"])
        self.assertEqual(client.applied, [])
        self.assertEqual(result["applied"][0]["action"], "unchanged")

    def test_hash_mismatch_applies_and_reports_changed(self):
        client = groups_client("new", groups_instance(last_applied_hash="old"))

        result = self.mod.reconcile_blueprint_instances(client, [])

        self.assertTrue(result["changed"])
        self.assertEqual(client.applied, ["instance-pk"])
        self.assertEqual(result["applied"][0]["action"], "applied")

    def test_successful_apply_without_the_expected_hash_stops_before_dependents(self):
        self.mod.blueprint_plan = lambda flow_slugs: [
            ("repo-auth-groups", "10-groups.yaml"),
            ("repo-auth-roles", "20-roles.yaml"),
        ]
        for observed_hash in ("stale-hash", None):
            with self.subTest(observed_hash=observed_hash):
                client = FakeBlueprintClient(
                    available=[
                        {"path": GROUPS_PATH, "hash": "expected-hash"},
                        {"path": "custom/20-roles.yaml", "hash": "roles-hash"},
                    ],
                    instances=[groups_instance(last_applied_hash="stale-hash")],
                    post_apply_updates={"last_applied_hash": observed_hash},
                )

                with self.assertRaisesRegex(
                    RuntimeError,
                    f"repo-auth-groups.*expected-hash.*{re.escape(repr(observed_hash))}",
                ):
                    self.mod.reconcile_blueprint_instances(client, [])
                self.assertEqual(client.applied, ["instance-pk"])

    def test_final_reobservation_rejects_contradictory_evidence(self):
        for final_snapshot in (
            {"last_applied_hash": "stale-final-hash"},
            {"status": "error", "last_applied_hash": "stale-final-hash"},
            {"status": "error"},
        ):
            with self.subTest(status=final_snapshot.get("status", "successful")):
                client = groups_client(
                    "expected-hash",
                    groups_instance(last_applied="later", last_applied_hash="expected-hash"),
                    final_snapshot_updates=final_snapshot,
                )

                with self.assertRaisesRegex(
                    RuntimeError,
                    "repo-auth-groups.*{}.*expected-hash.*{}".format(
                        final_snapshot.get("status", "successful"),
                        final_snapshot.get("last_applied_hash", "expected-hash"),
                    ),
                ):
                    self.mod.reconcile_blueprint_instances(client, [])

    def test_a_failed_apply_reports_the_status_and_both_hashes(self):
        client = groups_client(
            "expected-hash",
            groups_instance(last_applied_hash="stale-hash"),
            post_apply_updates={"status": "error", "last_applied_hash": "stale-hash"},
        )

        with self.assertRaisesRegex(RuntimeError, "repo-auth-groups.*error.*expected-hash.*stale-hash"):
            self.mod.reconcile_blueprint_instances(client, [])

    def test_the_result_of_an_earlier_apply_is_not_read_as_this_one(self):
        """While the apply is queued, the instance still shows the last result."""
        client = groups_client(
            "new", groups_instance(status="error", last_applied_hash="old"), polls_while_queued=3
        )

        result = self.mod.reconcile_blueprint_instances(client, [])

        self.assertEqual(result["applied"][0]["status"], "successful")
        self.assertEqual(client.applied, ["instance-pk"])

    def test_the_file_watchers_own_apply_is_not_read_as_this_one(self):
        """It runs in any order, so it can fail on what an earlier plan entry adds."""
        client = groups_client("new", groups_instance(last_applied_hash="old"), polls_while_queued=3)

        def watcher_fails_first():
            client.while_queued = lambda: None
            client.tasks.append({"message_id": "watcher", "state": "done", "rel_obj_id": "instance-pk"})
            client.instances[0].update(status="error", last_applied="watcher")

        client.while_queued = watcher_fails_first

        result = self.mod.reconcile_blueprint_instances(client, [])

        self.assertEqual(result["applied"][0]["status"], "successful")

    def test_a_worker_that_never_applies_stops_the_sync_after_five_minutes(self):
        client = groups_client(
            "expected-hash", groups_instance(last_applied_hash="stale-hash"), polls_while_queued=10**6
        )

        with self.assertRaisesRegex(RuntimeError, "300 seconds.*repo-auth-groups.*queued"):
            self.mod.reconcile_blueprint_instances(client, [])

        self.assertEqual(sum(call.args[0] for call in self.sleep.call_args_list), 300)

    def test_metadata_mismatch_updates_applies_and_reports_changed(self):
        client = groups_client("abc", groups_instance(enabled=False))

        result = self.mod.reconcile_blueprint_instances(client, [])

        self.assertTrue(result["changed"])
        self.assertEqual(client.updated, [("instance-pk", {
            "name": "repo-auth-groups",
            "path": GROUPS_PATH,
            "enabled": True,
        })])
        self.assertEqual(client.applied, ["instance-pk"])
        self.assertEqual(result["applied"][0]["action"], "updated+applied")

    def test_missing_instance_creates_applies_and_reports_changed(self):
        client = groups_client("abc")

        result = self.mod.reconcile_blueprint_instances(client, [])

        self.assertTrue(result["changed"])
        self.assertEqual(client.created, [{
            "name": "repo-auth-groups",
            "path": GROUPS_PATH,
            "enabled": True,
        }])
        self.assertEqual(client.applied, ["created-pk"])
        self.assertEqual(result["applied"][0]["action"], "created+applied")

    def test_non_success_status_applies_even_when_hash_matches(self):
        client = groups_client("abc", groups_instance(status="error"))

        result = self.mod.reconcile_blueprint_instances(client, [])

        self.assertTrue(result["changed"])
        self.assertEqual(client.applied, ["instance-pk"])
        self.assertEqual(result["applied"][0]["action"], "applied")

    def test_path_fallback_finds_instance_by_path_when_name_differs(self):
        client = groups_client("abc", groups_instance(name="repo-auth-groups-old"))

        result = self.mod.reconcile_blueprint_instances(client, [])

        self.assertTrue(result["changed"])
        self.assertEqual(client.updated, [("instance-pk", {
            "name": "repo-auth-groups",
            "path": GROUPS_PATH,
            "enabled": True,
        })])
        self.assertEqual(client.applied, ["instance-pk"])
        self.assertEqual(result["applied"][0]["action"], "updated+applied")

    def test_none_available_hash_forces_apply(self):
        client = groups_client(None, groups_instance(last_applied_hash=None))

        result = self.mod.reconcile_blueprint_instances(client, [])

        self.assertTrue(result["changed"])
        self.assertEqual(client.applied, ["instance-pk"])
        self.assertEqual(result["applied"][0]["action"], "applied")

    def test_metadata_repair_removes_stale_lookup_keys_between_plan_entries(self):
        self.mod.blueprint_plan = lambda flow_slugs: [
            ("repo-auth-groups", "10-groups.yaml"),
            ("repo-auth-roles", "20-roles.yaml"),
        ]
        client = FakeBlueprintClient(
            available=[
                {"path": GROUPS_PATH, "hash": "groups-hash"},
                {"path": "custom/20-roles.yaml", "hash": "roles-hash"},
            ],
            instances=[
                groups_instance(pk="groups-pk", path="custom/20-roles.yaml", last_applied_hash="old"),
            ],
        )

        result = self.mod.reconcile_blueprint_instances(client, [])

        self.assertTrue(result["changed"])
        self.assertEqual(client.updated, [("groups-pk", {
            "name": "repo-auth-groups",
            "path": GROUPS_PATH,
            "enabled": True,
        })])
        self.assertEqual(client.created, [{
            "name": "repo-auth-roles",
            "path": "custom/20-roles.yaml",
            "enabled": True,
        }])
        self.assertEqual(client.applied, ["groups-pk", "created-pk"])
        self.assertEqual({item["name"] for item in result["applied"]}, {"repo-auth-groups", "repo-auth-roles"})


class AvailableBlueprintsWorkerTimeoutTests(unittest.TestCase):
    """Authentik answers 500 when the worker task behind available/ outlasts its 10-second wait."""

    @classmethod
    def setUpClass(cls):
        cls.mod = load_script()

    def find_available_paths(self, *statuses: int) -> tuple[list[dict[str, Any]], int]:
        replies = iter(statuses)
        calls = 0

        def urlopen(req: urllib.request.Request, timeout: int) -> io.BytesIO:
            nonlocal calls
            calls += 1
            status = next(replies)
            if status != 200:
                raise urllib.error.HTTPError(req.full_url, status, "error", Message(), io.BytesIO(b"Server Error"))
            response = io.BytesIO(json.dumps([{"path": GROUPS_PATH, "hash": "abc"}]).encode())
            response.status = 200
            response.headers = Message()
            return response

        client = self.mod.AuthentikClient(token="<token>", base_url="https://auth.example")
        with mock.patch.object(self.mod.request, "urlopen", urlopen), mock.patch.object(self.mod.time, "sleep"):
            return self.mod.find_available_paths(client), calls

    def test_retries_until_the_worker_answers(self):
        available, calls = self.find_available_paths(500, 500, 200)

        self.assertEqual(available, [{"path": GROUPS_PATH, "hash": "abc"}])
        self.assertEqual(calls, 3)

    def test_gives_up_after_the_attempt_budget(self):
        statuses = [500] * self.mod.WORKER_TASK_ATTEMPTS

        with self.assertRaisesRegex(RuntimeError, "available/ failed with 500"):
            self.find_available_paths(*statuses)


class ScriptCliOutputTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = load_script()

    def test_main_apply_emits_valid_json_with_changed_boolean(self):
        fake_client = types.SimpleNamespace(base_url="https://auth.faviann.com")
        original_parse_args = self.mod.parse_args
        original_from_token_file = self.mod.AuthentikClient.from_token_file
        original_generate = self.mod.generate_oidc_blueprint_file
        original_collect_state = self.mod.collect_state
        original_flow_slug_set = self.mod.flow_slug_set
        original_reconcile = self.mod.reconcile_blueprint_instances
        stdout = io.StringIO()

        self.mod.parse_args = lambda: types.SimpleNamespace(
            command="apply",
            token_file="token-file",
            base_url="https://auth.faviann.com",
        )
        self.mod.AuthentikClient.from_token_file = lambda token_file, base_url=None: fake_client
        self.mod.generate_oidc_blueprint_file = lambda: None
        self.mod.collect_state = lambda client: {"flows": []}
        self.mod.flow_slug_set = lambda state: []
        self.mod.reconcile_blueprint_instances = lambda client, flow_slugs: {
            "changed": False,
            "applied": [],
            "available_paths": [],
        }

        try:
            with contextlib.redirect_stdout(stdout):
                exit_code = self.mod.main()
        finally:
            self.mod.parse_args = original_parse_args
            self.mod.AuthentikClient.from_token_file = original_from_token_file
            self.mod.generate_oidc_blueprint_file = original_generate
            self.mod.collect_state = original_collect_state
            self.mod.flow_slug_set = original_flow_slug_set
            self.mod.reconcile_blueprint_instances = original_reconcile

        self.assertEqual(exit_code, 0)
        payload = json.loads(stdout.getvalue())
        self.assertEqual(payload["base_url"], "https://auth.faviann.com")
        self.assertIn("changed", payload)
        self.assertIs(payload["changed"], False)


if __name__ == "__main__":
    unittest.main()
