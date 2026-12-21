"""Extract release notes for a given git tag from CHANGELOG.md."""

import os
import re
import sys
from pathlib import Path


def extract_notes(changelog_path: Path, tag: str) -> str:
    """Extract the changelog section matching a release tag.

    Args:
        changelog_path: Path to the Keep a Changelog file.
        tag: Git tag name (with or without a leading ``v`` prefix).

    Returns:
        Trimmed Markdown body of the matching version section, or an empty
        string if no matching section is found.
    """
    version = tag.lstrip("v")
    text = changelog_path.read_text(encoding="utf-8")

    header_re = re.compile(rf"^## \[{re.escape(version)}\](?:\s*-.*)?$")
    collecting = False
    notes: list[str] = []

    for line in text.splitlines():
        if not collecting:
            if header_re.match(line):
                collecting = True
            continue
        if line.startswith("## [") or re.match(r"^\[[^\]]+\]:\s", line):
            break
        notes.append(line)

    return "\n".join(notes).strip()


def main() -> int:
    """Write extracted release notes to ``RELEASE_NOTES.md`` and export status.

    Reads ``TAG`` (required) and ``GITHUB_OUTPUT`` (optional) from the
    environment, writes ``has_notes=true|false`` to ``GITHUB_OUTPUT`` when
    set, and emits a GitHub Actions warning if no changelog entry exists.

    Returns:
        Process exit code (always ``0``).

    Raises:
        KeyError: If the ``TAG`` environment variable is not set.
    """
    tag = os.environ["TAG"]
    output_file = Path("RELEASE_NOTES.md")
    changelog_path = Path("CHANGELOG.md")
    github_output = os.environ.get("GITHUB_OUTPUT")

    content = extract_notes(changelog_path, tag)
    if content:
        output_file.write_text(content + "\n", encoding="utf-8")
        has_notes = "true"
    else:
        print(f"::warning::No CHANGELOG.md entry found for version {tag.lstrip('v')}")
        has_notes = "false"

    if github_output:
        with open(github_output, "a", encoding="utf-8") as out:
            out.write(f"has_notes={has_notes}\n")

    return 0


if __name__ == "__main__":
    sys.exit(main())
