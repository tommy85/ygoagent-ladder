"""The downloadable SDK and the dependency installed by clients have one source."""
import hashlib
import json
import shutil

import pytest

from tools import build_sdk


def test_sdk_contents_match_the_source_and_exclude_local_files(tmp_path, monkeypatch):
    for name in ("LICENSE", "example_agent.py", "example.ydk", "THIRD_PARTY_NOTICES.md", "pyproject.toml"):
        shutil.copyfile(build_sdk.ROOT / name, tmp_path / name)
    source = tmp_path / "ladder_sdk"
    shutil.copytree(build_sdk.ROOT / "ladder_sdk", source)
    (source / "private.key").write_text("test")
    (source / "trace.jsonl").write_text("test")
    (source / "cache.pyc").write_bytes(b"test")
    monkeypatch.setattr(build_sdk, "ROOT", tmp_path)
    files = build_sdk.contents()
    manifest = json.loads(files.pop("MANIFEST.json"))
    assert "pyproject.toml" in files
    assert files["RELEASE_NOTES.md"] == (source / "RELEASE_NOTES.md").read_bytes()
    assert b"IceYGO" in files["THIRD_PARTY_NOTICES.md"] and b"example.ydk" in files["THIRD_PARTY_NOTICES.md"]
    assert "ladder_sdk/recorded.json.gz" in files
    assert "ladder_sdk/observation.py" in files
    assert not any("private.key" in p or "trace.jsonl" in p or "cache.pyc" in p for p in files)
    assert manifest == {p: hashlib.sha256(data).hexdigest() for p, data in files.items()}
    for path in source.rglob("*.py"):
        assert files[path.relative_to(tmp_path).as_posix()] == path.read_bytes()


def test_sdk_requires_current_release_notes(tmp_path, monkeypatch):
    sdk = tmp_path / "ladder_sdk"
    sdk.mkdir()
    monkeypatch.setattr(build_sdk, "ROOT", tmp_path)
    (sdk / "__init__.py").write_text('__version__ = "2.1"\n')
    notes = sdk / "RELEASE_NOTES.md"
    with pytest.raises(ValueError, match="missing"):
        build_sdk.release_notes()
    for text in ("", "# Agent Ladder SDK 2.0\n- Older changes", "# Agent Ladder SDK 2.1\n## Changes\n",
                 "# Agent Ladder SDK 2.1\n  ## Changes\n<!-- explain\nchanges here -->\n- ",
                 "# Agent Ladder SDK 2.1\n## 2.0\n- Earlier changes.\n",
                 "# Agent Ladder SDK 2.1\n   ## 2.0\n- Earlier changes.\n",
                 "# Agent Ladder SDK 2.1\n## 2.0\n- History.\n## 2.1 · Changes\n### English\n## Example\nTest"):
        notes.write_text(text)
        with pytest.raises(ValueError, match="description"):
            build_sdk.release_notes()
    notes.write_text("# Agent Ladder SDK 2.1\n\n- A new option.\n")
    assert build_sdk.release_notes() == notes.read_bytes()
    (sdk / "__init__.py").write_text('__version__ = "2.1.1"\n')
    with pytest.raises(ValueError, match="2.1.1"):
        build_sdk.release_notes()
