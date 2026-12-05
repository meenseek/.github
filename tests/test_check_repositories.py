import importlib.util
from contextlib import redirect_stdout
import hashlib
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/check_repositories.py"
spec = importlib.util.spec_from_file_location("repository_check", SCRIPT)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def repository(name="product", identity=1, archived=False, empty=False):
    return {"databaseId": identity, "name": name, "nameWithOwner": "meenseek/" + name,
            "isPrivate": True, "isArchived": archived, "isEmpty": empty, "isFork": False,
            "defaultBranchRef": None if empty else {"name": "main", "target": {"oid": "a" * 40}}}


def blob(text):
    return {"__typename": "Blob", "oid": "b" * 40, "byteSize": len(text.encode()),
            "isBinary": False, "text": text}


class MemoryGitHub:
    def __init__(self, repos, files=None, complete=True):
        self.repos, self.files, self.complete = repos, files or {}, complete
        self.calls = 0
        self.requests = []

    def coverage(self, org):
        return {"status": "confirmed" if self.complete else "unknown", "reason": "synthetic coverage"}

    def inventory(self, org):
        return self.repos

    def objects(self, org, requests):
        self.requests.extend(requests)
        return {request: self.files.get(request, (None, None)) for request in requests}

    def actions_budget(self, org):
        return {"status": "confirmed", "amount": 0, "stop_usage": True, "reason": "synthetic budget"}

    def runs(self, org, repo, commit):
        return []

    def workflow_state(self, org, repo, path):
        return "active"

    def branch(self, org, repo, name):
        raise module.ReadError("synthetic branch details not supplied")


class RepositoryChecks(unittest.TestCase):
    def test_local_export_verifies_owner_and_does_not_run_document_commands(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            checkout = root / "product"
            checkout.mkdir()
            for args in (["init", "-q"], ["remote", "add", "origin", "https://github.com/meenseek/product.git"],
                         ["-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid",
                          "commit", "-q", "--allow-empty", "-m", "fixture"]):
                subprocess.run(["git", "-C", str(checkout), *args], check=True, capture_output=True)
            marker = root / "must-not-exist"
            (checkout / "README.md").write_text(f"# Owner\n`touch {marker}`\n")
            result = module.check("meenseek", MemoryGitHub([repository()]), local_root=root)
            local = result["repositories"][0]["local"]
            self.assertEqual(local["status"], "confirmed")
            self.assertTrue(local["dirty"])
            self.assertEqual(local["entrypoints"]["README.md"]["bytes"], (checkout / "README.md").stat().st_size)
            self.assertFalse(marker.exists())
            self.assertEqual(result["repositories"][0]["connections"]["status"], "unknown")
            subprocess.run(["git", "-C", str(checkout), "remote", "set-url", "origin",
                            "https://github.com/other/product.git"], check=True)
            wrong = module.local_source(result["repositories"][0], root)
            self.assertEqual(wrong["status"], "unknown")
            self.assertEqual(wrong["entrypoints"], {})

    def test_local_absence_and_symlink_never_become_runtime_failure_or_source_export(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            row = {"name": "meenseek/product"}
            self.assertEqual(module.local_source(row, root)["status"], "unknown")
            outside = root / "outside"
            outside.mkdir()
            (root / "product").symlink_to(outside, target_is_directory=True)
            result = module.local_source(row, root)
            self.assertEqual(result["status"], "unknown")
            self.assertEqual(result["entrypoints"], {})

    def test_structure_is_not_runtime_readiness_and_no_commands_execute(self):
        repo = repository()
        key = ("product", "a" * 40, "README.md")
        github = MemoryGitHub([repo], {key: (blob("# Product\n## 연결과 검증\n[Contract](README.md)\n"
                                                "`touch /tmp/should-not-exist`\n"), None)})
        with patch.object(module.subprocess, "run", side_effect=AssertionError("no document execution")):
            result = module.check("meenseek", github)
        row = result["repositories"][0]
        self.assertEqual(row["structure"]["status"], "confirmed")
        self.assertEqual(row["connections"]["status"], "unknown")
        self.assertEqual(github.requests.count(key), 1)

    def test_missing_declared_source_fails_but_missing_declaration_is_unknown(self):
        repo = repository()
        key = ("product", "a" * 40, "README.md")
        github = MemoryGitHub([repo], {key: (blob("## 연결과 검증\n[Contract](missing.md)"), None)})
        row = module.check("meenseek", github)["repositories"][0]
        self.assertEqual(row["structure"]["status"], "failed")
        row = module.check("meenseek", MemoryGitHub([repo]))["repositories"][0]
        self.assertEqual(row["structure"]["status"], "unknown")

    def test_partial_permissions_never_prove_full_inventory(self):
        result = module.check("meenseek", MemoryGitHub([repository()], complete=False))
        self.assertTrue(result["inventory"]["pagination_complete"])
        self.assertEqual(result["inventory"]["status"], "unknown")

    def test_coverage_failure_preserves_independent_discovery_and_page_failure_preserves_seen_repos(self):
        github = MemoryGitHub([repository()])
        with patch.object(github, "coverage", side_effect=module.ReadError("membership denied")):
            report = module.check("meenseek", github)
        self.assertEqual(len(report["repositories"]), 1)
        self.assertEqual(report["inventory"]["status"], "unknown")
        with patch.object(github, "inventory", side_effect=module.ReadError("page unavailable", [repository()])):
            report = module.check("meenseek", github)
        self.assertFalse(report["inventory"]["pagination_complete"])
        self.assertEqual(len(report["repositories"]), 1)

    def test_archived_and_empty_repositories_are_not_automatically_exempt(self):
        repos = [repository(archived=True), repository("reports", 2, empty=True)]
        rows = module.check("meenseek", MemoryGitHub(repos))["repositories"]
        self.assertEqual([r["connections"]["status"] for r in rows], ["unknown", "unknown"])

    def test_read_failure_is_unknown_not_deleted(self):
        key = ("product", "a" * 40, "README.md")
        github = MemoryGitHub([repository()], {key: (None, "access denied")})
        row = module.check("meenseek", github)["repositories"][0]
        self.assertEqual(row["entrypoints"]["README.md"]["status"], "unknown")
        self.assertEqual(row["structure"]["status"], "unknown")

    def test_unassessed_entrypoint_cannot_be_overridden_by_a_valid_other_source(self):
        oversized = blob("No recognized contract")
        oversized["byteSize"] = 1024 * 1024 + 1
        for unread in [(None, "access denied"), (oversized, None),
                       ({"__typename": "Blob", "isBinary": True}, None)]:
            files = {("product", "a" * 40, "README.md"): unread,
                     ("product", "a" * 40, "AGENTS.md"):
                     (blob("## 연결과 검증\n[Self](AGENTS.md)"), None)}
            row = module.check("meenseek", MemoryGitHub([repository()], files))["repositories"][0]
            self.assertEqual(row["structure"]["status"], "unknown")

    def test_indented_code_examples_are_not_declared_dependencies(self):
        body = "[Self](README.md)\n\n    [Example](missing.md)\n\n\t[Example2](missing2.md)\n"
        self.assertEqual(module.declared_links(body), ["README.md"])
        key = ("product", "a" * 40, "README.md")
        github = MemoryGitHub([repository()], {key: (blob("## 연결과 검증\n" + body), None)})
        row = module.check("meenseek", github)["repositories"][0]
        self.assertEqual(row["structure"]["status"], "confirmed")
        self.assertEqual(len(github.requests), 3)  # Entry points + workflow tree; examples never read.

    def test_ambiguous_indented_list_content_is_unknown_instead_of_an_example_failure(self):
        key = ("product", "a" * 40, "README.md")
        text = "## 연결과 검증\n- [Self](README.md)\n\n    [Nested](missing.md)\n"
        row = module.check("meenseek", MemoryGitHub([repository()], {key: (blob(text), None)}))["repositories"][0]
        self.assertEqual(row["structure"]["status"], "unknown")

    def test_cross_repo_reference_uses_current_owner_commit_not_local_folder_guess(self):
        repos = [repository(), repository(".github", 2)]
        key = ("product", "a" * 40, "README.md")
        ref = (".github", "a" * 40, "docs/repository-rules.md")
        github = MemoryGitHub(repos, {key: (blob("## 연결과 검증\n[Rules](../.github/docs/repository-rules.md)"), None),
                                     ref: (blob("Current rules"), None)})
        row = module.check("meenseek", github)["repositories"][0]
        self.assertEqual(row["references"][0]["source"]["repository"], ".github")
        self.assertEqual(row["structure"]["status"], "confirmed")

    def test_external_native_and_host_references_need_own_verification(self):
        repo = repository()
        inventory = {repo["name"]: repo}
        for target in ["/Users/someone/context.md", "vault:profile/rules.md", "https://example.org/x",
                       "../../other/private.md", "../AGENTS.md"]:
            self.assertIsNone(module.reference(target, repo, "README.md", inventory, "meenseek"))

    def test_policy_and_commit_are_bound_to_current_observation(self):
        first = module.check("meenseek", MemoryGitHub([repository()]))
        renamed = repository("renamed")
        renamed["defaultBranchRef"]["target"]["oid"] = "c" * 40
        with patch.object(module, "POLICY", Path(__file__)):
            second = module.check("meenseek", MemoryGitHub([renamed]))
        self.assertEqual(first["repositories"][0]["id"], second["repositories"][0]["id"])
        self.assertNotEqual(first["repositories"][0]["commit"], second["repositories"][0]["commit"])
        self.assertNotEqual(first["policy"]["sha256"], second["policy"]["sha256"])

    def test_fenced_examples_and_duplicate_sources_are_not_active_contracts(self):
        self.assertIsNone(module.section("```md\n## 연결과 검증\n[Fake](fake.md)\n```"))
        with self.assertRaises(module.ReadError):
            module.section("## 연결과 검증\nA\n## 연결과 검증\nB")
        self.assertEqual(module.section("## 연결과 검증\nA\n### Details\nB\n## Other\nC"),
                         "\nA\n### Details\nB\n")
        key = ("product", "a" * 40, "README.md")
        files = {key: (blob("## 연결과 검증\n[Rules](README.md)"), None),
                 ("product", "a" * 40, "AGENTS.md"): (blob("## 연결과 검증\n[Rules](README.md)"), None)}
        row = module.check("meenseek", MemoryGitHub([repository()], files))["repositories"][0]
        self.assertEqual(row["structure"]["status"], "unknown")

    def test_ambiguous_readme_cannot_be_overridden_by_an_agents_section(self):
        files = {("product", "a" * 40, "README.md"):
                 (blob("## 연결과 검증\nA\n## 연결과 검증\nB"), None),
                 ("product", "a" * 40, "AGENTS.md"):
                 (blob("## 연결과 검증\n[Contract](AGENTS.md)"), None)}
        row = module.check("meenseek", MemoryGitHub([repository()], files))["repositories"][0]
        self.assertEqual(row["structure"]["status"], "unknown")

    def test_inline_examples_escaped_links_and_comments_are_not_dependencies(self):
        self.assertEqual(module.declared_links('`[Example](missing.md)` \\[Escaped](missing.md) [Actual](README.md)'),
                         ['README.md'])
        self.assertIsNone(module.section('<!--\n## 연결과 검증\n[Fake](x.md)\n-->'))

    def test_backtick_escapes_and_delimiters_preserve_actual_links_and_exclude_code(self):
        cases = [
            (r"\`[Required](missing.md)\`", ["missing.md"]),
            (r"\\`[Example](missing.md)` [Actual](README.md)", ["README.md"]),
            (r"`[Example](missing.md)\` [Actual](README.md)", ["README.md"]),
            (r"\``[Example](missing.md)` [Actual](README.md)", ["README.md"]),
            (r"``[Example](missing.md) `literal` `` [Actual](README.md)", ["README.md"]),
            (r"``[Actual](README.md)`", ["README.md"]),
            (r"`[Actual](README.md)", ["README.md"]),
            ("`[Example]\n(missing.md)` [Actual](README.md)", ["README.md"]),
            ("[Label]`code`(missing.md) [Actual](README.md)", ["README.md"]),
        ]
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(module.declared_links(text), expected)

    def test_parenthesized_escaped_and_angle_targets_are_not_truncated(self):
        self.assertEqual(module.declared_links('[A](docs/a(b).md) [B](docs/a\\(b\\).md) [C](<docs/a(b).md> "title")'),
                         ['docs/a(b).md'])

    def test_malformed_and_sensitive_links_preserve_structured_output(self):
        key = ("product", "a" * 40, "README.md")
        text = '## 연결과 검증\n[Invalid](https://[invalid)\n[Secret](https://user:secret@example.com/x?token=sensitive)'
        report = module.check("meenseek", MemoryGitHub([repository()], {key: (blob(text), None)}))
        output = json.dumps(report)
        self.assertEqual(report["repositories"][0]["structure"]["status"], "unknown")
        for secret in ['sensitive', 'user:secret']:
            self.assertNotIn(secret, output)

    def test_selected_repository_still_uses_whole_inventory(self):
        result = module.check("meenseek", MemoryGitHub([repository(), repository("second", 2)]), "second")
        self.assertEqual(result["inventory"]["visible_count"], 2)
        self.assertEqual([r["name"] for r in result["repositories"]], ["meenseek/second"])
        result = module.check("meenseek", MemoryGitHub([repository()]), "inaccessible")
        self.assertIn("selection_error", result)


class GitHubBoundaryTests(unittest.TestCase):
    def test_budget_requires_global_zero_stop_and_complete_access(self):
        github = module.GitHub()
        budget = {"budget_type": "ProductPricing", "budget_product_sku": "actions", "budget_scope": "organization",
                  "budget_entity_name": "meenseek", "budget_amount": 0, "prevent_further_usage": True}
        response = {"budgets": [budget], "has_next_page": False, "total_count": 1}
        with patch.object(github, "api", return_value=response):
            self.assertEqual(github.actions_budget("meenseek")["status"], "confirmed")
            budget["prevent_further_usage"] = False
            self.assertEqual(github.actions_budget("meenseek")["status"], "failed")
            budget["prevent_further_usage"] = True
            budget["budget_scope"] = "repository"
            self.assertEqual(github.actions_budget("meenseek")["status"], "failed")
            response["has_next_page"] = True
            self.assertEqual(github.actions_budget("meenseek")["status"], "unknown")
        with patch.object(github, "api", side_effect=module.ReadError("access denied")):
            self.assertEqual(github.actions_budget("meenseek")["status"], "unknown")

    def test_ci_requires_declared_workflow_and_latest_exact_main_push(self):
        github = MemoryGitHub([repository()])
        listing = ({"__typename": "Tree", "entries": [{"type": "blob", "name": "test.yml"}]}, None)
        declared = [{"source": {"repository": "product", "path": ".github/workflows/test.yml"}, "status": "confirmed"}]
        observe = lambda refs=declared: module.ci_observation(repository(), listing, refs, github, "meenseek")
        self.assertEqual(observe()["status"], "unknown")
        self.assertEqual(observe([])["workflow_files"], [".github/workflows/test.yml"])
        run = {"id": 1, "run_attempt": 1, "path": ".github/workflows/test.yml", "event": "push",
               "head_branch": "main", "head_sha": "a" * 40, "status": "completed", "conclusion": "success"}
        with patch.object(github, "runs", return_value=[run]):
            self.assertEqual(observe()["status"], "confirmed")
            for key, wrong in [("head_sha", "c" * 40), ("head_branch", "feature"), ("event", "pull_request"),
                               ("path", ".github/workflows/release.yml")]:
                with patch.dict(run, {key: wrong}):
                    self.assertEqual(observe()["status"], "unknown")
            with patch.object(github, "workflow_state", return_value="disabled_manually"):
                inactive = observe()
                self.assertEqual(inactive["status"], "failed")
                self.assertEqual(inactive["workflows"][0]["workflow_state"], "disabled_manually")
                self.assertEqual(inactive["workflows"][0]["run"]["conclusion"], "success")
            with patch.object(github, "workflow_state", side_effect=module.ReadError("access denied")):
                unverified = observe()
                self.assertEqual(unverified["status"], "unknown")
                self.assertEqual(unverified["workflows"][0]["run"]["conclusion"], "success")
        with patch.object(github, "runs", return_value=[run, {**run, "id": 2, "conclusion": "failure"}]):
            self.assertEqual(observe()["status"], "failed")
        with patch.object(github, "runs", return_value=[run, {**run, "id": 2, "status": "in_progress", "conclusion": None}]):
            self.assertEqual(observe()["status"], "unknown")
        with patch.object(github, "runs", side_effect=module.ReadError("denied")):
            self.assertEqual(observe()["status"], "unknown")
            with patch.object(github, "workflow_state", return_value="disabled_manually"):
                self.assertEqual(observe()["status"], "failed")

    def test_workflow_state_reads_declared_path_and_rejects_mismatched_metadata(self):
        github = module.GitHub()
        workflow = ".github/workflows/check name.yml"
        with patch.object(github, "api", return_value={"path": workflow, "state": "active"}) as read:
            self.assertEqual(github.workflow_state("meenseek", "product", workflow), "active")
            read.assert_called_once_with("repos/meenseek/product/actions/workflows/check%20name.yml")
        for invalid in (None, {"path": ".github/workflows/other.yml", "state": "active"},
                        {"path": workflow, "state": "unrecognized"}):
            with patch.object(github, "api", return_value=invalid):
                with self.assertRaises(module.ReadError):
                    github.workflow_state("meenseek", "product", workflow)

    def test_branch_protection_is_separate_and_requires_the_observed_head(self):
        repo = repository()
        github = MemoryGitHub([repo, repository("unselected", 2)])
        matching = {"name": "main", "commit": {"sha": "a" * 40}, "protected": False}
        with patch.object(github, "branch", return_value=matching) as read:
            row = module.check("meenseek", github, "product")["repositories"][0]
            self.assertEqual(row["branch_protection"]["status"], "absent")
            self.assertEqual(row["ci"]["status"], "absent")
            read.assert_called_once_with("meenseek", "product", "main")
        with patch.object(github, "branch", side_effect=AssertionError("unselected branches are not read")):
            self.assertNotIn("branch_protection", module.check("meenseek", github)["repositories"][0])
        with patch.object(github, "branch", return_value={**matching, "protected": True}):
            self.assertEqual(module.branch_protection(repo, github, "meenseek")["status"], "present")
        for invalid in ({**matching, "commit": {"sha": "c" * 40}}, {**matching, "name": "topic"},
                        {**matching, "protected": 1}, None):
            with patch.object(github, "branch", return_value=invalid):
                self.assertEqual(module.branch_protection(repo, github, "meenseek")["status"], "unknown")
        self.assertEqual(module.branch_protection(repo, github, "meenseek")["status"], "unknown")

    def test_hosted_cli_cannot_confirm_a_head_that_moved_during_the_observation(self):
        ci = ".github/workflows/ci.yml"
        head, new_head = "a" * 40, "c" * 40
        files = {("product", head, "README.md"): (blob(f"## 연결과 검증\nCI: [CI]({ci})"), None),
                 ("product", head, ci): (blob("name: CI"), None),
                 ("product", head, ".github/workflows"): (
                     {"__typename": "Tree", "entries": [{"type": "blob", "name": "ci.yml"}]}, None)}
        github = MemoryGitHub([repository()], files)
        run = {"id": 1, "path": ci, "event": "push", "head_sha": head, "head_branch": "main",
               "status": "completed", "conclusion": "success"}
        branch = {"name": "main", "commit": {"sha": new_head}, "protected": False}
        for conclusion in ("success", "failure"):
            with self.subTest(conclusion=conclusion):
                output = io.StringIO()
                with patch.object(module, "GitHub", return_value=github), \
                     patch.object(github, "runs", return_value=[{**run, "conclusion": conclusion}]), \
                     patch.object(github, "branch", return_value=branch), \
                     patch.object(module.sys, "argv", ["check", "--repo", "product", "--require-ci"]), redirect_stdout(output):
                    self.assertEqual(module.main(), 2)
                row = json.loads(output.getvalue())["repositories"][0]
                item = row["ci"]["workflows"][0]
                self.assertEqual(row["ci"]["status"], "unknown")
                self.assertEqual(item["status"], "unknown")
                self.assertEqual(item["run"]["conclusion"], conclusion)
                self.assertEqual(item["run"]["head_sha"], head)
                self.assertIs(row["branch_protection"]["head_changed"], True)
                self.assertEqual(row["branch_protection"]["current_commit"], new_head)

    def test_inventory_reread_checks_bulk_and_selected_default_identity_after_runs(self):
        ci = ".github/workflows/ci.yml"
        head = "a" * 40
        repo = repository()
        files = {("product", head, "README.md"): (blob(f"## 연결과 검증\nCI: [CI]({ci})"), None),
                 ("product", head, ci): (blob("name: CI"), None),
                 ("product", head, ".github/workflows"): (
                     {"__typename": "Tree", "entries": [{"type": "blob", "name": "ci.yml"}]}, None)}
        github = MemoryGitHub([repo], files)
        run = {"id": 1, "path": ci, "event": "push", "head_sha": head, "head_branch": "main",
               "status": "completed", "conclusion": "success"}
        switched_default = {**repo, "defaultBranchRef": {"name": "stable", "target": {"oid": head}}}
        moved_commit = {**repo, "defaultBranchRef": {"name": "main", "target": {"oid": "b" * 40}}}
        cases = [
            (None, [moved_commit], "changed"),
            ("product", [switched_default], "changed"),
            ("product", [{**repo, "databaseId": 9}], "unknown"),
            ("product", module.ReadError("reread denied"), "unknown"),
            ("product", module.ReadError("later page denied", [repo]), "confirmed"),
            ("product", module.ReadError("ambiguous pages", [repo, moved_commit]), "unknown"),
            ("product", [repo], "confirmed"),
        ]
        for selected, latest, verdict in cases:
            with self.subTest(selected=selected, verdict=verdict, latest=latest):
                reads = []

                def observed_runs(*args):
                    reads.append("runs")
                    return [run]

                def inventory(*args):
                    reads.append("inventory")
                    if len(reads) == 1:
                        return [repo]
                    if isinstance(latest, Exception):
                        raise latest
                    return latest

                with patch.object(github, "inventory", side_effect=inventory), \
                     patch.object(github, "runs", side_effect=observed_runs):
                    row = module.check("meenseek", github, selected)["repositories"][0]
                self.assertEqual(reads, ["inventory", "runs", "inventory"])
                self.assertEqual(row["default_head"]["status"], verdict)
                status = "confirmed" if verdict == "confirmed" else "unknown"
                self.assertEqual(row["ci"]["status"], status)
                self.assertEqual(row["structure"]["status"], status)
                self.assertEqual(row["ci"]["workflows"][0]["run"]["head_sha"], head)
                if selected:
                    self.assertEqual(row["branch_protection"]["status"], "unknown")
                if verdict != "confirmed":
                    attestation = module.local_verification(row, Path("unused"), Path("unused"))
                    self.assertEqual(attestation["status"], "unknown")

    def test_floating_cross_repository_links_require_current_target_default(self):
        source, target = repository(), repository("target", 2)
        head = "a" * 40
        files = {
            ("product", head, "README.md"): (blob(
                "## 연결과 검증\n"
                "[Relative](../target/contract.md)\n"
                "[Default](https://github.com/meenseek/target/blob/main/contract.md)\n"
                f"[Pinned](https://github.com/meenseek/target/blob/{head}/contract.md)\n"
            ), None),
            ("target", head, "contract.md"): (blob("original contract"), None),
        }
        github = MemoryGitHub([source, target], files)
        new_target = {**target, "defaultBranchRef": {"name": "main", "target": {"oid": "b" * 40}}}
        with patch.object(github, "inventory", side_effect=([source, target], [source, new_target])):
            row = module.check("meenseek", github, "product")["repositories"][0]
        self.assertEqual([link["status"] for link in row["references"]], ["unknown", "unknown", "confirmed"])
        self.assertEqual([link["source"]["commit"] for link in row["references"]], [head] * 3)
        self.assertEqual(row["default_head"]["status"], "confirmed")
        self.assertEqual(row["structure"]["status"], "unknown")
        self.assertEqual(row["ci"]["status"], "absent")

    def test_ci_discovery_survives_missing_contract_and_selected_check_uses_one_run_read(self):
        repo = repository()
        ci_path = ".github/workflows/test.yml"
        tree = {"__typename": "Tree", "entries": [{"type": "blob", "name": "test.yml"}]}
        files = {("product", "a" * 40, ".github/workflows"): (tree, None),
                 ("product", "a" * 40, "README.md"): (blob("## 연결과 검증\nCI: [CI](" + ci_path + ")"), None),
                 ("product", "a" * 40, ci_path): (blob("name: CI"), None)}
        github = MemoryGitHub([repo, repository("unselected", 2)], files)
        with patch.object(github, "runs", return_value=[]) as call:
            report = module.check("meenseek", github, "product")
            self.assertEqual(call.call_count, 1)
        self.assertEqual(report["inventory"]["visible_count"], 2)
        self.assertEqual(report["repositories"][0]["ci"]["workflow_files"], [ci_path])
        self.assertEqual(len(github.requests), 4)
        del files[("product", "a" * 40, "README.md")]
        with patch.object(github, "runs", side_effect=AssertionError("unselected workflows never queried")):
            row = module.check("meenseek", github)["repositories"][0]
        self.assertEqual(row["ci"]["workflow_files"], [ci_path])
        self.assertEqual(row["ci"]["status"], "unknown")

    def test_ci_absence_and_access_failure_are_distinct_and_no_archive_auto_exemption(self):
        github = MemoryGitHub([repository()])
        for repo in (repository(), repository(archived=True)):
            self.assertEqual(module.ci_observation(repo, (None, None), [], github, "meenseek")["status"], "absent")
            self.assertEqual(module.ci_observation(repo, (None, "denied"), [], github, "meenseek")["status"], "unknown")

    def test_hosted_ci_mode_requires_ci_and_budget_while_default_exit_remains_structural(self):
        repo = repository()
        ci = ".github/workflows/test.yml"
        files = {("product", "a" * 40, "README.md"): (blob("## 연결과 검증\nCI: [CI](" + ci + ")"), None),
                 ("product", "a" * 40, ci): (blob("name: CI"), None),
                 ("product", "a" * 40, ".github/workflows"):
                 ({"__typename": "Tree", "entries": [{"type": "blob", "name": "test.yml"}]}, None)}
        github = MemoryGitHub([repo], files)
        def cli(required):
            with patch.object(module, "GitHub", return_value=github), \
                 patch.object(module.sys, "argv", ["check", "--repo", "product"] + (["--require-ci"] if required else [])), \
                 redirect_stdout(io.StringIO()):
                return module.main()
        self.assertEqual(cli(False), 0)
        self.assertEqual(cli(True), 2)  # A present workflow without a run is not completion.
        run = {"id": 1, "path": ci, "event": "push", "head_branch": "main", "head_sha": "a" * 40,
               "status": "completed", "conclusion": "success", "run_attempt": 1}
        with patch.object(github, "runs", return_value=[run]):
            self.assertEqual(cli(True), 0)
            with patch.object(github, "actions_budget", return_value={"status": "failed", "reason": "disabled"}):
                self.assertEqual(cli(True), 1)
                self.assertEqual(cli(False), 0)

    def test_local_verification_is_bound_to_repository_commit_and_review(self):
        sha = "a" * 40
        files = {("product", sha, "README.md"):
                 (blob("## 연결과 검증\n[Owner checks](README.md)"), None)}
        github = MemoryGitHub([repository()], files)
        result = {"repository_id": 1, "repository": "meenseek/product", "branch": "main", "commit": sha,
                  "environment": "Linux, Python 3.12",
                  "checks": [{"id": "tests", "command": "python -m unittest", "exit_code": 0, "skipped": []}],
                  "exclusions": [{"id": "macos", "reason": "Outside the repository's Linux check"}]}
        with tempfile.TemporaryDirectory() as directory:
            result_path = Path(directory) / "result.json"
            review_path = Path(directory) / "review.json"

            def cli(record, review_sha=None):
                output = io.StringIO()
                result_path.write_text(record if isinstance(record, str) else json.dumps(record), encoding="utf-8")
                review_path.write_text(json.dumps({
                    "result_sha256": review_sha or hashlib.sha256(result_path.read_bytes()).hexdigest(),
                    "reviewer": "fixture-reviewer", "status": "No Findings"}), encoding="utf-8")
                argv = ["check", "--repo", "product", "--local-verification", str(result_path),
                        "--local-verification-review", str(review_path)]
                with patch.object(module, "GitHub", return_value=github), \
                     patch.object(module.sys, "argv", argv), redirect_stdout(output):
                    code = module.main()
                return code, json.loads(output.getvalue())["repositories"][0]

            with patch.object(github, "actions_budget", return_value={"status": "unknown", "reason": "denied"}):
                code, row = cli(result)
                self.assertEqual(code, 0)
                self.assertEqual(row["ci"]["status"], "absent")
                self.assertEqual(row["local_verification"]["status"], "confirmed")

            moved = {"name": "main", "commit": {"sha": "b" * 40}, "protected": False}
            with patch.object(github, "branch", return_value=moved):
                code, row = cli(result)
                self.assertEqual(code, 2)
                self.assertEqual(row["local_verification"]["status"], "unknown")

            for changes in ({"commit": "b" * 40}, {"repository_id": True}, {"branch": "feature"},
                            {"checks": []}, {"checks": [{**result["checks"][0], "skipped": ["required"]}]},
                            {"checks": [{**result["checks"][0], "exit_code": False}]},
                            {"exclusions": [{"id": "tests", "reason": "Already required"}]}):
                with self.subTest(changes=changes):
                    code, row = cli({**result, **changes})
                    self.assertEqual(code, 1)
                    self.assertEqual(row["local_verification"]["status"], "failed")
            self.assertEqual(cli(result, review_sha="0" * 64)[0], 1)
            duplicate_exit = json.dumps(result).replace('"exit_code": 0', '"exit_code": 1, "exit_code": 0')
            code, row = cli(duplicate_exit)
            self.assertEqual(code, 1)
            self.assertIn("duplicate JSON member", row["local_verification"]["reason"])

    def test_release_link_does_not_become_ci_or_block_successful_owner_verification(self):
        ci, release = ".github/workflows/ci.yml", ".github/workflows/release.yml"
        files = {("product", "a" * 40, "README.md"):
                 (blob(f"## 연결과 검증\nCI: [Verify]({ci})\nRelease: [Publish]({release})"), None),
                 ("product", "a" * 40, ci): (blob("name: CI"), None),
                 ("product", "a" * 40, release): (blob("name: Release"), None),
                 ("product", "a" * 40, ".github/workflows"):
                 ({"__typename": "Tree", "entries": [{"type": "blob", "name": "ci.yml"},
                                                     {"type": "blob", "name": "release.yml"}]}, None)}
        github = MemoryGitHub([repository()], files)
        run = {"id": 1, "path": ci, "event": "push", "head_branch": "main", "head_sha": "a" * 40,
               "status": "completed", "conclusion": "success", "run_attempt": 1}
        with patch.object(github, "runs", return_value=[run]) as call:
            row = module.check("meenseek", github)["repositories"][0]
        self.assertEqual(row["ci"]["status"], "confirmed")
        self.assertEqual([w["path"] for w in row["ci"]["workflows"]], [ci])
        self.assertEqual(row["ci"]["workflow_files"], [ci, release])
        self.assertEqual(len(row["references"]), 2)
        self.assertEqual(call.call_count, 1)

    def test_escaped_backticks_cannot_hide_missing_owner_from_structural_or_creation_cli(self):
        ci = ".github/workflows/ci.yml"
        missing = ("product", "a" * 40, "missing.md")
        run = {"id": 1, "path": ci, "event": "push", "head_branch": "main", "head_sha": "a" * 40,
               "status": "completed", "conclusion": "success", "run_attempt": 1}
        for ci_link in (f"CI: [Verify]({ci})", f"CI: \\` [Verify]({ci}) \\`"):
            for exists in (False, True):
                with self.subTest(ci_link=ci_link, owner_exists=exists):
                    files = {("product", "a" * 40, "README.md"):
                             (blob("## 연결과 검증\nLiteral \\` [Owner](missing.md) \\`\n" + ci_link), None),
                             ("product", "a" * 40, ci): (blob("name: CI"), None),
                             ("product", "a" * 40, ".github/workflows"):
                             ({"__typename": "Tree", "entries": [{"type": "blob", "name": "ci.yml"}]}, None)}
                    if exists:
                        files[missing] = (blob("Required owner"), None)
                    github = MemoryGitHub([repository()], files)
                    for required in (False, True):
                        output = io.StringIO()
                        with patch.object(module, "GitHub", return_value=github), \
                             patch.object(github, "runs", return_value=[run]), \
                             patch.object(module.sys, "argv", ["check", "--repo", "product"] +
                                          (["--require-ci"] if required else [])), redirect_stdout(output):
                            code = module.main()
                        row = json.loads(output.getvalue())["repositories"][0]
                        self.assertEqual(code, 0 if exists else 1)
                        self.assertEqual(row["structure"]["status"], "confirmed" if exists else "failed")
                        self.assertEqual(row["ci"]["status"], "confirmed")
                        self.assertEqual(len(row["references"]), 2)
                    self.assertEqual(github.requests.count(missing), 2)

    def test_unsupported_ci_declaration_cannot_hide_behind_successful_local_ci(self):
        ci, shared = ".github/workflows/ci.yml", ".github/workflows/shared.yml"
        run = {"id": 1, "path": ci, "event": "push", "head_branch": "main", "head_sha": "a" * 40,
               "status": "completed", "conclusion": "success", "run_attempt": 1}
        for target, normal_exit in [(f"https://github.com/meenseek/shared/blob/main/{shared}", 0),
                                    ("README.md", 0), ("https://example.invalid/check.yml", 2)]:
            with self.subTest(target=target):
                files = {("product", "a" * 40, "README.md"):
                         (blob(f"## 연결과 검증\nCI: [Local]({ci})\nCI: [Other]({target})"), None),
                         ("product", "a" * 40, ci): (blob("name: CI"), None),
                         ("shared", "a" * 40, shared): (blob("name: CI"), None),
                         ("product", "a" * 40, ".github/workflows"):
                         ({"__typename": "Tree", "entries": [{"type": "blob", "name": "ci.yml"}]}, None)}
                github = MemoryGitHub([repository(), repository("shared", 2)], files)
                def cli(required):
                    output = io.StringIO()
                    with patch.object(module, "GitHub", return_value=github), \
                         patch.object(module.sys, "argv", ["check", "--repo", "product"] + (["--require-ci"] if required else [])), \
                         redirect_stdout(output):
                        code = module.main()
                    return code, json.loads(output.getvalue())
                with patch.object(github, "runs", return_value=[run]) as calls:
                    self.assertEqual(cli(False)[0], normal_exit)
                    code, report = cli(True)
                self.assertEqual(code, 2)
                row = report["repositories"][0]
                self.assertEqual(row["ci"]["status"], "unknown")
                self.assertEqual(row["ci"]["workflow_files"], [ci])
                self.assertEqual(len(row["references"]), 2)
                self.assertEqual(calls.call_count, 0)  # Unsupported declarations never fan out into other repo runs.

    def test_run_reads_paginate_once_per_repo_and_reject_api_cap_or_partial_response(self):
        github = module.GitHub()
        runs = [{"id": n} for n in range(101)]
        with patch.object(github, "api", side_effect=[{"total_count": 101, "workflow_runs": runs[:100]},
                                                     {"total_count": 101, "workflow_runs": runs[100:]}]) as call:
            self.assertEqual(len(github.runs("meenseek", "product", "a" * 40)), 101)
            self.assertEqual(call.call_count, 2)
            self.assertIn("head_sha=" + "a" * 40, call.call_args_list[0].args[0])
        with patch.object(github, "api", return_value={"total_count": 100, "workflow_runs": runs[:100]}) as call:
            self.assertEqual(len(github.runs("meenseek", "product", "a" * 40)), 100)
            self.assertEqual(call.call_count, 1)
        for response in ({"total_count": 1001, "workflow_runs": []},
                         {"total_count": 1, "workflow_runs": []},
                         {"total_count": 2, "workflow_runs": [{"id": 1}, {"id": 1}]}):
            with patch.object(github, "api", return_value=response), self.assertRaises(module.ReadError):
                github.runs("meenseek", "product", "a" * 40)

    def test_inventory_paginates_past_100_and_requires_final_cursor(self):
        pages = [dict(nodes=[repository(f"p{i}", i + 1) for i in range(100)],
                      pageInfo={"hasNextPage": True, "endCursor": "next"}),
                 dict(nodes=[repository(f"p{i}", i + 1) for i in range(100, 130)],
                      pageInfo={"hasNextPage": False, "endCursor": "end"})]
        github = module.GitHub()
        with patch.object(github, "graphql", side_effect=[{"organization": {"repositories": p}} for p in pages]) as call:
            self.assertEqual(len(github.inventory("meenseek")), 130)
            self.assertIn('after:"next"', call.call_args[0][0])
        pages[0]["pageInfo"]["endCursor"] = None
        with patch.object(github, "graphql", return_value={"organization": {"repositories": pages[0]}}):
            with self.assertRaises(module.ReadError):
                github.inventory("meenseek")

    def test_object_reads_are_batched_and_partial_graphql_is_not_absence(self):
        github = module.GitHub()
        requests = [("p", "a" * 40, f"docs/{i}.md") for i in range(130)]
        with patch.object(github, "graphql", return_value={}) as call:
            result = github.objects("meenseek", requests)
            self.assertEqual(call.call_count, 4)
            self.assertTrue(all(error for _, error in result.values()))
        response = subprocess.CompletedProcess([], 0, json.dumps({"data": {}, "errors": [{"message": "denied"}]}), "")
        with patch.object(module.subprocess, "run", return_value=response):
            with self.assertRaises(module.ReadError):
                github.graphql("query { viewer { login } }")

    def test_full_coverage_requires_classic_repo_scope_and_org_admin(self):
        github = module.GitHub()
        with patch.object(github, "command", return_value="X-Oauth-Scopes: repo, read:org\n"), \
                patch.object(github, "api", return_value={"state": "active", "role": "admin"}):
            self.assertEqual(github.coverage("meenseek")["status"], "confirmed")
        with patch.object(github, "command", return_value="HTTP/2 200\n"), \
                patch.object(github, "api", return_value={"state": "active", "role": "admin"}):
            self.assertEqual(github.coverage("meenseek")["status"], "unknown")


if __name__ == "__main__":
    unittest.main()
