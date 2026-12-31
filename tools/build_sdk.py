"""Assemble the SDK zip for participants: ladder_sdk, its guides, the license, the example agent and its deck. Standard library only."""

import argparse
import ast
import hashlib
import json
from pathlib import Path
import re
import zipfile

ROOT = Path(__file__).resolve().parents[1]
GUIDES = ("README.md", "README.en.md", "README.ja.md", "AGENTS.md", "AGENTS.en.md", "AGENTS.ja.md")
REFERENCES = ("API.md", "API.en.md", "API.ja.md")


def release_notes():
    """Ship the exact document used as the GitHub release body."""
    sdk = ROOT / "ladder_sdk"
    # Read the same version setuptools uses, without importing a local
    # checkout or picking up a different SDK from the build environment.
    tree = ast.parse((sdk / "__init__.py").read_text(encoding="utf-8"))
    versions = [ast.literal_eval(node.value) for node in tree.body if isinstance(node, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == "__version__" for t in node.targets)]
    if len(versions) != 1 or not isinstance(versions[0], str) or not re.fullmatch(r"[0-9]+(?:\.[0-9]+){1,2}", versions[0]):
        raise ValueError("expected one literal SDK version")
    title = f"# Agent Ladder SDK {versions[0]}"
    path = sdk / "RELEASE_NOTES.md"
    if not path.is_file() or path.is_symlink():
        raise ValueError(f"missing ladder_sdk/RELEASE_NOTES.md for SDK {versions[0]}")
    raw = path.read_bytes()
    lines = raw.decode("utf-8").splitlines()
    body = re.sub(r"<!--.*?(?:-->|$)", "", "\n".join(lines[1:]), flags=re.DOTALL)
    # A history section must not satisfy the current version's requirement.
    sections = re.split(r"(?m)^ {0,3}##[ \t]+", body)
    versions_in_notes = {}
    for section in sections[1:]:
        heading, _, details = section.partition("\n")
        match = re.match(r"([0-9]+(?:\.[0-9]+){1,2})(?:\s|$)", heading)
        if match:
            versions_in_notes[match[1]] = details
    if versions_in_notes:
        body = versions_in_notes.get(versions[0], "")
    changes = any(not s.lstrip().startswith("#") and any(ch.isalnum() for ch in s) for s in body.splitlines())
    if not lines or lines[0] != title or not changes:
        raise ValueError(f"expected {title!r} and a description of changes in ladder_sdk/RELEASE_NOTES.md")
    return raw


def contents():
    found = {name: ROOT / name for name in (
        "example_agent.py", "example.ydk", "LICENSE", "THIRD_PARTY_NOTICES.md", "pyproject.toml"
    )}
    # The archive's guides and an installed wheel should both resolve the
    # API references printed by CheckError. Keep a single source per language.
    for name in REFERENCES:
        source = ROOT / "ladder_sdk" / name
        if not source.is_file() or source.is_symlink():
            raise ValueError(f"missing ladder_sdk/{name}")
        found[name] = found["ladder_sdk/" + name] = source
    for path in (ROOT / "ladder_sdk").rglob("*"):
        if (path.is_file() and not path.is_symlink() and "__pycache__" not in path.parts
                and (path.suffix == ".py" or path.name in GUIDES or path.name == "recorded.json.gz")):
            name = path.relative_to(ROOT).as_posix()
            found[path.name if path.parent == ROOT / "ladder_sdk" and path.name in GUIDES else name] = path
    found = {name: path.read_bytes() for name, path in found.items()}
    found["RELEASE_NOTES.md"] = release_notes()
    found["MANIFEST.json"] = (json.dumps({name: hashlib.sha256(raw).hexdigest() for name, raw in sorted(found.items())},
                                         indent=1) + "\n").encode()
    return found


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("zip", type=Path)
    args = parser.parse_args()
    found = contents()
    args.zip.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(args.zip, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, raw in sorted(found.items()):
            archive.writestr(zipfile.ZipInfo("agent-ladder-sdk/" + name, (2026, 1, 1, 0, 0, 0)), raw, zipfile.ZIP_DEFLATED)
    print(json.dumps({"files": len(found), "bytes": sum(map(len, found.values()))}))


if __name__ == "__main__":
    main()
