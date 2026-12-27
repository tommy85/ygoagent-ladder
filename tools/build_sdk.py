"""Assemble the SDK zip for participants: ladder_sdk, its guides, the license, the example agent and its deck. Standard library only."""

import argparse
import hashlib
import json
from pathlib import Path
import zipfile

ROOT = Path(__file__).resolve().parents[1]
GUIDES = ("README.md", "README.en.md", "README.ja.md", "AGENTS.md", "AGENTS.en.md", "AGENTS.ja.md")


def contents():
    found = {name: ROOT / name for name in (
        "example_agent.py", "example.ydk", "LICENSE", "THIRD_PARTY_NOTICES.md", "pyproject.toml"
    )}
    for path in (ROOT / "ladder_sdk").rglob("*"):
        if (path.is_file() and not path.is_symlink() and "__pycache__" not in path.parts
                and (path.suffix == ".py" or path.name in GUIDES or path.name == "recorded.json.gz")):
            name = path.relative_to(ROOT).as_posix()
            found[path.name if path.parent == ROOT / "ladder_sdk" and path.name in GUIDES else name] = path
    found = {name: path.read_bytes() for name, path in found.items()}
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
