#!/usr/bin/env python3
"""Run `os-people lint` on the jurisdictions a change touches; fail only on new errors.

`os-people lint` checks a jurisdiction as a whole, so one stale entry fails every
change that touches that jurisdiction. The commonest case is a vacancy whose
`vacant_until` date has passed: the calendar, not any change, makes it fail. Worse,
the vacancy check raises before a single file is read, so the change's own files go
unlinted, and every jurisdiction listed after it in the same run is skipped.

This runs the same `Validator` on the change and on its base revision, and reports
only the errors that are new:

- An expired vacancy that is identical at the base is set aside, reported as a
  note, and the files are linted anyway. Its seat then shows as missing at both
  revisions, so that is not blamed on the change either. An expired vacancy the
  change adds or edits still fails.
- Errors are keyed by file name and message, not path, so moving a person between
  `legislature/`, `executive/` and `retired/` does not make old errors look new.

Without --base-ref it reports everything, as `os-people lint` does.
"""

from __future__ import annotations

import argparse
import datetime
import io
import re
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path

import yaml
from openstates.utils.people.general import get_all_abbreviations
from openstates.utils.people.lint_people import PersonType, Validator, compare_districts

PERSON_DIRS = (
    ("legislature", PersonType.LEGISLATIVE),
    ("retired", PersonType.RETIRED),
    ("executive", PersonType.EXECUTIVE),
)
CHANGED_PERSON_FILE = re.compile(
    r"^data/([a-z]{2})/(legislature|retired|executive|municipalities)/"
)


def _git(*args: str) -> subprocess.CompletedProcess[bytes]:
    # Fixed argv, no shell: arguments are a git ref and repo paths supplied by CI.
    return subprocess.run(  # noqa: S603
        [shutil.which("git") or "git", *args], capture_output=True, check=False
    )


def expired(vacancy: dict, today: datetime.date) -> bool:
    return today >= vacancy["vacant_until"]


def vacancy_key(vacancy: dict) -> tuple[str, str, str]:
    return (vacancy["chamber"], str(vacancy["district"]), str(vacancy["vacant_until"]))


def without_preexisting_expiry(
    settings: dict, base_settings: dict | None, abbr: str, today: datetime.date
) -> tuple[dict, list[str]]:
    """Drop expired vacancies identical at the base; return settings and the dropped."""
    if base_settings is None:
        return settings, []
    at_base = {vacancy_key(v) for v in base_settings.get(abbr, {}).get("vacancies", [])}
    kept, dropped = [], []
    for vacancy in settings.get(abbr, {}).get("vacancies", []):
        if expired(vacancy, today) and vacancy_key(vacancy) in at_base:
            dropped.append(
                "{chamber}-{district} expired {vacant_until}".format(**vacancy)
            )
        else:
            kept.append(vacancy)
    adjusted = dict(settings)
    adjusted[abbr] = {**settings.get(abbr, {}), "vacancies": kept}
    return adjusted, dropped


def lint_errors(state_dir: Path, abbr: str, settings: dict) -> set[tuple[str, str]]:
    """Return (file name, message) for each error `os-people lint` would print here."""
    today = datetime.date.today()
    stale = [
        v for v in settings.get(abbr, {}).get("vacancies", []) if expired(v, today)
    ]
    if stale:
        return {
            (
                "settings.yml",
                "{chamber}-{district} expired {vacant_until} remove & re-run".format(
                    **v
                ),
            )
            for v in stale
        }
    validator = Validator(
        abbr, settings, fix=False, save_all=False, ignore_role_warnings=False
    )
    for dirname, person_type in PERSON_DIRS:
        for filename in sorted((state_dir / dirname).glob("*.yml")):
            validator.validate_person(
                yaml.safe_load(filename.read_text()), filename, person_type
            )
    errors = {
        (name, message)
        for name, messages in validator.errors.items()
        for message in messages
    }
    errors |= {("", message) for message in validator.check_duplicates()}
    errors |= {
        ("", message)
        for message in compare_districts(
            validator.expected, validator.active_legislators
        )
    }
    return errors


def base_tree(base_ref: str, abbr: str, root: Path) -> Path:
    """Extract data/<abbr> as it was at base_ref under root and return its path."""
    archive = _git("archive", "--format=tar", base_ref, f"data/{abbr}")
    if archive.returncode == 0:
        with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
            tar.extractall(root, filter="data")
    return root / "data" / abbr


def touched_abbreviations(changed_files: list[str]) -> list[str]:
    if "settings.yml" in changed_files:
        return get_all_abbreviations()
    return sorted(
        {m.group(1) for f in changed_files if (m := CHANGED_PERSON_FILE.match(f))}
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--changed-files", nargs="*", default=[])
    parser.add_argument("--data-dir", default="data", type=Path)
    parser.add_argument(
        "--base-ref",
        help=(
            "git ref the change is based on. Errors that already exist at this ref "
            "are not reported."
        ),
    )
    args = parser.parse_args()

    abbrs = touched_abbreviations(args.changed_files)
    settings = yaml.safe_load(Path("settings.yml").read_text())
    base_settings = None
    if args.base_ref:
        shown = _git("show", f"{args.base_ref}:settings.yml")
        base_settings = yaml.safe_load(shown.stdout) if shown.returncode == 0 else {}
    today = datetime.date.today()

    new_total, old_total = 0, 0
    with tempfile.TemporaryDirectory() as tmp:
        for abbr in abbrs:
            adjusted, dropped = without_preexisting_expiry(
                settings, base_settings, abbr, today
            )
            head = lint_errors(args.data_dir / abbr, abbr, adjusted)
            base: set[tuple[str, str]] = set()
            if args.base_ref and base_settings is not None:
                base_adjusted, _ = without_preexisting_expiry(
                    base_settings, base_settings, abbr, today
                )
                base = lint_errors(
                    base_tree(args.base_ref, abbr, Path(tmp)), abbr, base_adjusted
                )
            new = sorted(head - base)
            old_total += len(head & base)
            new_total += len(new)
            print(f"==== {abbr} ====")
            for vacancy in dropped:
                print(
                    f"note: vacancy {vacancy} is already in settings.yml at "
                    f"{args.base_ref}; linted without it"
                )
            for name, message in new:
                print(f"error: {name}: {message}" if name else f"error: {message}")

    if old_total:
        print(
            f"note: {old_total} lint error(s) in these jurisdictions already exist "
            f"at {args.base_ref} and are not this change's to fix. Run "
            "`os-people lint` to list them."
        )
    if new_total:
        print(f"exiting with {new_total} new error(s)")
        return 99
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
