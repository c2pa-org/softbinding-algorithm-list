import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from jsonschema import ValidationError

from registry import LIST, SCHEMA, assign_identifiers, merge_new_entries, validate

ROOT = Path(__file__).resolve().parents[2]
SCHEMA_VALUE = json.loads((ROOT / SCHEMA).read_text())


def entry(alg="com.example.first", identifier=1):
    result = copy.deepcopy(SCHEMA_VALUE["examples"][0][0])
    result["alg"] = alg
    if identifier is None:
        result.pop("identifier")
    else:
        result["identifier"] = identifier
    return result


class RegistryTests(unittest.TestCase):
    def test_merge_preserves_target_updates_and_discards_provisional_ids(self):
        old = entry()
        updated = dict(old, deprecated=True)
        published = [updated, entry("com.example.merged", 2)]
        proposed = [old, entry("com.example.new", 2)]
        before = copy.deepcopy((proposed, published))
        result = merge_new_entries(proposed, [old], published)
        self.assertEqual(result[:2], published)
        self.assertNotIn("identifier", result[-1])
        self.assertEqual((proposed, published), before)
        validate(result, SCHEMA_VALUE, published, submission=True)

    def test_merge_rejects_amendments_removals_and_duplicate_additions(self):
        old = entry()
        new = entry("com.example.new", None)
        for proposed in [[dict(old, deprecated=True), new], [new], [old, new, new]]:
            with self.subTest(proposed=proposed), self.assertRaises(ValueError):
                merge_new_entries(proposed, [old], [old])

    def test_merge_handles_an_already_published_registration(self):
        old = entry()
        new = entry("com.example.new", 7)
        published = [old, new]
        proposed = [old, dict(new, identifier=2)]
        self.assertEqual(merge_new_entries(proposed, [old], published), published)
        proposed[-1]["entryMetadata"] = dict(new["entryMetadata"], description="Different")
        with self.assertRaisesRegex(ValueError, "already published"):
            merge_new_entries(proposed, [old], published)

    def test_merge_preserves_target_removals(self):
        old = entry()
        new = entry("com.example.new", None)
        self.assertEqual(merge_new_entries([old, new], [old], []), [new])

    def test_missing_id_only_allowed_for_new_submission(self):
        old = entry()
        proposed = [old, entry("com.example.new", None)]
        validate(proposed, SCHEMA_VALUE, [old], submission=True)
        with self.assertRaises(ValidationError):
            validate(proposed, SCHEMA_VALUE, [old])
        proposed[0].pop("identifier")
        with self.assertRaises(ValueError):
            validate(proposed, SCHEMA_VALUE, [entry()], submission=True)

    def test_published_identity_cannot_change(self):
        old = entry()
        for field, value in [("identifier", 4), ("alg", "com.example.renamed"), ("type", "fingerprint")]:
            changed = dict(old, **{field: value})
            with self.subTest(field=field), self.assertRaises(ValueError):
                validate([changed], SCHEMA_VALUE, [old], submission=True)
        # TWG removals remain possible.
        validate([], SCHEMA_VALUE, [old])

    def test_duplicate_algs_and_ids_rejected(self):
        for proposed in [[entry(), entry()], [entry(), entry("com.example.other")]]:
            with self.assertRaises(ValueError):
                validate(proposed, SCHEMA_VALUE, submission=True)

    def test_submission_still_checks_fields_and_formats(self):
        for field, value in [("type", "unknown"), ("identifier", -1)]:
            with self.assertRaises(ValidationError):
                validate([dict(entry(), **{field: value})], SCHEMA_VALUE, submission=True)
        bad = entry(identifier=None)
        bad["entryMetadata"]["contact"] = "invalid"
        with self.assertRaises(ValidationError):
            validate([bad], SCHEMA_VALUE, submission=True)

    def test_assignment_replaces_provisional_ids_without_mutating_input(self):
        old = entry(identifier=7)
        proposed = [old, entry("com.example.second", 7), entry("com.example.third", None)]
        assigned = assign_identifiers(proposed, [old])
        self.assertEqual([e["identifier"] for e in assigned], [7, 8, 9])
        self.assertEqual(assigned[0], old)
        self.assertEqual(proposed[1]["identifier"], 7)
        self.assertNotIn("identifier", proposed[2])
        validate(assigned, SCHEMA_VALUE, [old])
        self.assertEqual(assign_identifiers(assigned, [old]), assigned)

    def test_assignment_uses_maximum_in_unsorted_base(self):
        published = [entry(identifier=10), entry("com.example.second", 2)]
        assigned = assign_identifiers(published + [entry("com.example.new", None)], published)
        self.assertEqual(assigned[-1]["identifier"], 11)

    def test_assignment_from_empty_list(self):
        assigned = assign_identifiers([entry(identifier=None)], [])
        self.assertEqual(assigned[0]["identifier"], 0)

    def test_identifier_limit(self):
        published = [entry(identifier=65534)]
        assigned = assign_identifiers(published + [entry("com.example.last", None)], published)
        self.assertEqual(assigned[-1]["identifier"], 65535)
        with self.assertRaisesRegex(ValueError, "exhausted"):
            assign_identifiers(assigned + [entry("com.example.extra", None)], published)

    def test_assignment_recalculates_after_another_registration_merges(self):
        old = entry()
        pending = [old, entry("com.example.pending", 2)]
        published = [old, entry("com.example.merged", 2)]
        proposed = published + pending[1:]
        with self.assertRaisesRegex(ValueError, "Duplicate identifier"):
            validate(proposed, SCHEMA_VALUE, published)
        assigned = assign_identifiers(proposed, published)
        self.assertEqual(assigned[-1]["identifier"], 3)
        validate(assigned, SCHEMA_VALUE, published)


class CommandTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.git("init", "-q")
        self.git("config", "user.email", "test@example.com")
        self.git("config", "user.name", "Registry test")
        self.git("config", "commit.gpgsign", "false")
        self.list = self.root / LIST
        self.list.write_text(json.dumps([entry()]))
        (self.root / SCHEMA).write_text(json.dumps(SCHEMA_VALUE))
        self.git("add", ".")
        self.git("commit", "-qm", "Published list")
        self.git("branch", "published")
        self.list.write_text(json.dumps([entry(), entry("com.example.new", None)]))

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.root, check=True,
                              capture_output=True, text=True)

    def command(self, *args):
        return subprocess.run([sys.executable, str(ROOT / ".github/scripts/registry.py"),
                               "--base-ref", "published", *args], cwd=self.root,
                              capture_output=True, text=True)

    def start_conflict(self, proposed=None):
        if proposed is not None:
            self.list.write_text(json.dumps(proposed))
        self.git("add", LIST)
        self.git("commit", "-qm", "Proposed registration")
        self.git("checkout", "-qb", "target", "published")
        self.list.write_text(json.dumps([dict(entry(), deprecated=True),
                                        entry("com.example.merged", 2)]))
        self.git("add", LIST)
        self.git("commit", "-qm", "Concurrent registration")
        self.git("branch", "-f", "published")
        self.git("checkout", "-")
        result = subprocess.run(["git", "merge", "--no-commit", "published"],
                                cwd=self.root, capture_output=True, text=True)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertTrue(self.git("ls-files", "--unmerged", "--", LIST).stdout)

    def test_resolve_merge_then_assign(self):
        self.start_conflict()
        head = self.git("rev-parse", "HEAD").stdout
        index = self.git("ls-files", "--stage").stdout
        result = self.command("--resolve-merge")
        self.assertEqual(result.returncode, 0, result.stderr)
        resolved = json.loads(self.list.read_text())
        self.assertEqual([e["alg"] for e in resolved],
                         ["com.example.first", "com.example.merged", "com.example.new"])
        self.assertTrue(resolved[0]["deprecated"])
        self.assertNotIn("identifier", resolved[-1])
        self.assertEqual(self.git("rev-parse", "HEAD").stdout, head)
        self.assertEqual(self.git("ls-files", "--stage").stdout, index)
        self.git("add", LIST)
        self.git("commit", "-qm", "Merge published list")
        assigned = self.command("--assign")
        self.assertEqual(assigned.returncode, 0, assigned.stderr)
        self.assertIn("com.example.new: 3", assigned.stdout)
        self.assertEqual(self.command().returncode, 0)

    def test_resolve_merge_refuses_to_overwrite_manual_edits(self):
        self.start_conflict()
        self.list.write_text(self.list.read_text() + "\nManual edit\n")
        before = self.list.read_text()
        result = self.command("--resolve-merge")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("manually edited", result.stderr)
        self.assertEqual(self.list.read_text(), before)

    def test_resolve_merge_requires_matching_pending_merge(self):
        before = self.list.read_text()
        self.assertNotEqual(self.command("--resolve-merge").returncode, 0)
        self.assertEqual(self.list.read_text(), before)
        self.start_conflict()
        self.git("branch", "other-base", "HEAD")
        before = self.list.read_text()
        result = self.command("--resolve-merge", "--base-ref", "other-base")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.list.read_text(), before)

    def test_resolve_merge_rejects_invalid_or_amended_entries_without_writing(self):
        for proposed in [
            [dict(entry(), deprecated=True), entry("com.example.new", None)],
            [entry(), dict(entry("com.example.new", None), type="invalid")],
        ]:
            with self.subTest(proposed=proposed):
                self.start_conflict(proposed)
                before = self.list.read_text()
                self.assertNotEqual(self.command("--resolve-merge").returncode, 0)
                self.assertEqual(self.list.read_text(), before)
                self.git("merge", "--abort")
                self.git("branch", "-D", "target")
                self.git("reset", "--hard", "HEAD~1")
                self.git("branch", "-f", "published", "HEAD")

    def test_submission_then_assignment_then_strict_validation(self):
        before = self.list.read_text()
        self.assertEqual(self.command("--submission").returncode, 0)
        self.assertEqual(self.list.read_text(), before)
        self.assertNotEqual(self.command().returncode, 0)
        result = self.command("--assign")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("com.example.new: 2", result.stdout)
        self.assertEqual(self.command().returncode, 0)
        assigned = self.list.read_text()
        self.assertEqual(self.command("--assign").returncode, 0)
        self.assertEqual(self.list.read_text(), assigned)

    def test_invalid_assignment_does_not_write(self):
        proposed = json.loads(self.list.read_text())
        proposed[0]["type"] = "fingerprint"
        self.list.write_text(json.dumps(proposed))
        before = self.list.read_text()
        self.assertNotEqual(self.command("--assign").returncode, 0)
        self.assertEqual(self.list.read_text(), before)

    def test_assignment_requires_integrated_base(self):
        self.git("checkout", "-qb", "target")
        self.git("commit", "--allow-empty", "-qm", "New target commit")
        self.git("branch", "-f", "published")
        self.git("checkout", "-")
        before = self.list.read_text()
        self.assertNotEqual(self.command("--assign").returncode, 0)
        self.assertEqual(self.list.read_text(), before)


if __name__ == "__main__":
    unittest.main()
