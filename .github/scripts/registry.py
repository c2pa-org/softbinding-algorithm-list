"""Validate registry changes and assign new identifiers locally before merging."""

import argparse
import copy
import json
import subprocess
from pathlib import Path

from jsonschema import Draft202012Validator, FormatChecker, ValidationError

LIST = "softbinding-algorithm-list.json"
SCHEMA = "softbinding-algorithm-list.schema.json"


def validate(entries, schema, published=(), submission=False):
    schema = copy.deepcopy(schema)
    if submission:
        schema["items"]["required"].remove("identifier")
    Draft202012Validator.check_schema(schema)
    Draft202012Validator(schema, format_checker=FormatChecker()).validate(entries)
    by_alg = {}
    by_id = {}
    for entry in entries:
        alg = entry["alg"]
        if alg in by_alg:
            raise ValueError(f"Duplicate alg: {alg}")
        by_alg[alg] = entry
        if "identifier" in entry:
            identifier = entry["identifier"]
            if identifier in by_id:
                raise ValueError(f"Duplicate identifier: {identifier}")
            by_id[identifier] = entry
    for old in published:
        new = by_alg.get(old["alg"])
        if new is None:
            if old["identifier"] in by_id:
                raise ValueError(f"Cannot rename published algorithm: {old['alg']}")
            # The TWG may remove malicious/non-conformant entries.
            continue
        for field in ("identifier", "alg", "type"):
            if new.get(field) != old[field]:
                raise ValueError(f"Cannot change published {field} for {old['alg']}")


def assign_identifiers(entries, published):
    """Replace new entries' provisional IDs with consecutive IDs above the base."""
    result = copy.deepcopy(entries)
    published_algs = {entry["alg"] for entry in published}
    next_id = max((entry["identifier"] for entry in published), default=-1) + 1
    for entry in result:
        if entry["alg"] not in published_algs:
            if next_id > 65535:
                raise ValueError("Identifier space exhausted (maximum 65535)")
            entry["identifier"] = next_id
            next_id += 1
    # JSON serialization follows insertion order; keep identifiers first.
    return [{"identifier": entry["identifier"], **entry} for entry in result]


def merge_new_entries(entries, ancestor, published):
    """Carry only new registrations onto the target list without changing it."""
    ancestor_by_alg = {entry["alg"]: entry for entry in ancestor}
    existing = [entry for entry in entries if entry["alg"] in ancestor_by_alg]
    if len(existing) != len(ancestor) or {
        entry["alg"]: entry for entry in existing
    } != ancestor_by_alg:
        raise ValueError("Automatic resolution supports additions only; "
                         "existing entries were amended or removed")
    result = copy.deepcopy(published)
    published_by_alg = {entry["alg"]: entry for entry in published}
    seen = set(ancestor_by_alg)
    for entry in entries:
        if entry["alg"] in ancestor_by_alg:
            continue
        if entry["alg"] in seen:
            raise ValueError(f"Duplicate alg: {entry['alg']}")
        seen.add(entry["alg"])
        new = {key: value for key, value in entry.items() if key != "identifier"}
        if entry["alg"] in published_by_alg:
            old = {key: value for key, value in published_by_alg[entry["alg"]].items()
                   if key != "identifier"}
            if new != old:
                raise ValueError(f"Different registration already published: {entry['alg']}")
        else:
            result.append(copy.deepcopy(new))
    return result


def resolve_merge(base_ref, published, schema):
    """Resolve an untouched registry conflict using Git's recorded merge inputs."""
    def git(*args):
        return subprocess.check_output(["git", *args], text=True).strip()

    if git("rev-parse", "MERGE_HEAD") != git("rev-parse", f"{base_ref}^{{commit}}"):
        raise ValueError("The pending merge must be with --base-ref")
    if not git("ls-files", "--unmerged", "--", LIST):
        raise ValueError("The registry has no unresolved merge conflict; "
                         "finish the merge and use --assign")
    # AUTO_MERGE records the conflict file written by Git's ort merge strategy.
    # Refuse to discard any subsequent edits, including a manual resolution.
    snapshot = subprocess.run(["git", "show", f"AUTO_MERGE:{LIST}"],
                              capture_output=True, check=False)
    if snapshot.returncode:
        raise ValueError("An AUTO_MERGE snapshot is required; use Git's default "
                         "ort merge strategy or resolve manually")
    original = snapshot.stdout
    if Path(LIST).read_bytes() != original:
        raise ValueError("The conflict file was manually edited; "
                         "finish its resolution manually to preserve your edits")
    ancestor = json.loads(git("show", f":1:{LIST}"))
    entries = json.loads(git("show", f":2:{LIST}"))
    incoming = json.loads(git("show", f":3:{LIST}"))
    if incoming != published:
        raise ValueError("Incoming registry does not match --base-ref")
    validate(ancestor, schema)
    validate(published, schema)
    result = merge_new_entries(entries, ancestor, published)
    validate(result, schema, published, submission=True)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--submission", action="store_true",
                      help="allow missing IDs for new entries")
    mode.add_argument("--assign", action="store_true",
                      help="assign IDs to new entries and update the list locally")
    mode.add_argument("--resolve-merge", action="store_true",
                      help="resolve an unedited list conflict for an additions-only PR; "
                           "does not stage, commit, or assign IDs")
    parser.add_argument("--base-ref", default="origin/main",
                        help="freshly fetched target branch (default: origin/main)")
    args = parser.parse_args()
    published = json.loads(subprocess.check_output(
        ["git", "show", f"{args.base_ref}:{LIST}"], text=True))
    schema = json.loads(Path(SCHEMA).read_text())
    if args.resolve_merge:
        try:
            entries = resolve_merge(args.base_ref, published, schema)
        except (ValueError, ValidationError, subprocess.CalledProcessError) as error:
            parser.error(f"Cannot resolve merge: {error}")
        Path(LIST).write_text(json.dumps(entries, indent=4, ensure_ascii=False) + "\n")
        print(f"Resolved {LIST}. Review, git add the file, and finish the merge; "
              "then run --assign.")
        return
    entries = json.loads(Path(LIST).read_text())
    if args.assign:
        # A current base must already be integrated before assigning final IDs.
        subprocess.run(["git", "merge-base", "--is-ancestor", args.base_ref, "HEAD"],
                       check=True)
        validate(published, schema)
        entries = assign_identifiers(entries, published)
    validate(entries, schema, published, args.submission)
    if args.assign:
        Path(LIST).write_text(json.dumps(entries, indent=4, ensure_ascii=False) + "\n")
        published_algs = {old["alg"] for old in published}
        for entry in entries:
            if entry["alg"] not in published_algs:
                print(f"{entry['alg']}: {entry['identifier']}")
    print("Submission is valid" if args.submission else "Published list is valid")


if __name__ == "__main__":
    main()
