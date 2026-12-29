"""Roots-whitelist locks for doc_reader (2026-12-29 audit phase-2 #6).

Baseline: _candidate_paths tried any absolute path verbatim (step 1), so a
model-supplied absolute path outside the user's workspace/media dirs was
read as-is — cross-boundary document read.
"""
import pytest

from coapis.agents.tools import doc_reader
from coapis.config import context as ctx
from coapis import constant


@pytest.fixture()
def env(monkeypatch, tmp_path):
    ws = tmp_path / "ws"
    (ws / "files").mkdir(parents=True)
    (ws / "files" / "inside.txt").write_text("ok", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("top", encoding="utf-8")
    media = tmp_path / "media"
    media.mkdir()
    monkeypatch.setattr(ctx, "get_current_workspace_dir", lambda: str(ws))
    monkeypatch.setattr(ctx, "get_current_folder_ref", lambda: None)
    monkeypatch.setattr(constant, "DEFAULT_MEDIA_DIR", str(media))
    return ws, outside, media


def test_absolute_inside_workspace_resolves(env):
    ws, outside, media = env
    target = ws / "files" / "inside.txt"
    resolved, _cands = doc_reader._resolve_existing(str(target))
    assert resolved == target.resolve() or resolved == target


def test_absolute_outside_workspace_denied(env):
    ws, outside, media = env
    secret = outside / "secret.txt"
    cands = doc_reader._candidate_paths(str(secret))
    assert not any(str(c).startswith(str(outside) + "/") for c in cands)
    assert doc_reader._path_denied(str(secret)) is True
    resolved, _cands = doc_reader._resolve_existing(str(secret))
    assert resolved is None


def test_relative_escape_filtered(env):
    ws, outside, media = env
    cands = doc_reader._candidate_paths("../../../etc/passwd")
    assert all("etc/passwd" not in str(c) for c in cands)


def test_relative_name_inside_still_works(env):
    ws, outside, media = env
    resolved, _cands = doc_reader._resolve_existing("inside.txt")
    assert resolved is not None
    assert resolved.name == "inside.txt"


def test_media_dir_still_readable(env):
    ws, outside, media = env
    m = media / "clip.txt"
    m.write_text("hi", encoding="utf-8")
    resolved, _cands = doc_reader._resolve_existing(str(m))
    assert resolved == m.resolve() or resolved == m


async def test_core_returns_403_for_denied_path(env):
    ws, outside, media = env
    res = await doc_reader._doc_reader_core(
        file_path=str(outside / "secret.txt"))
    assert res.get("permission_denied") is True
    assert res.get("code") == 403


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))