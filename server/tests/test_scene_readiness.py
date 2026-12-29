# -*- coding: utf-8 -*-
"""Tests for the read-only scene readiness view.

Assertions are anchored on the real gate (``check_scene_prompt``) instead of
guessed section names, so the tests cannot drift away from the ruler.
"""

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from coapis.services import scene_readiness as sr  # noqa: E402


def _scene(prompt="", skills=None, scene_id="s1", name="测试场景"):
    return SimpleNamespace(
        id=scene_id,
        name=name,
        category="coding",
        system_prompt=prompt,
        skills=skills if skills is not None else [],
    )


# --------------------------------------------------------------------------
# Skills inventory
# --------------------------------------------------------------------------

def test_list_installed_skill_names_requires_skill_md(tmp_path):
    pool = tmp_path / "skills"
    pool.mkdir()
    (pool / "pdf").mkdir()
    (pool / "pdf" / "SKILL.md").write_text("# pdf\n", encoding="utf-8")
    (pool / "empty-skill").mkdir()  # no SKILL.md -> not a skill
    (pool / "_draft").mkdir()
    (pool / "_draft" / "SKILL.md").write_text("# draft\n", encoding="utf-8")
    (pool / ".hidden").mkdir()
    (pool / ".hidden" / "SKILL.md").write_text("# hidden\n", encoding="utf-8")
    assert sr.list_installed_skill_names([pool]) == {"pdf"}


def test_list_installed_skill_names_survives_bad_dirs():
    assert sr.list_installed_skill_names(["/nonexistent/pool"]) == set()


@pytest.mark.parametrize("raw,expected", [
    (["pdf", "docx"], ["pdf", "docx"]),
    ([{"name": "pdf"}, {"id": "xlsx"}], ["pdf", "xlsx"]),
    ([SimpleNamespace(name="pdf")], ["pdf"]),
    ("pdf", ["pdf"]),
    (None, []),
    ([], []),
])
def test_as_names_accepts_all_shapes(raw, expected):
    assert sr._as_names(raw) == expected


# --------------------------------------------------------------------------
# Readiness view
# --------------------------------------------------------------------------

def test_readiness_passes_through_gate_verdict_exactly():
    """The view must report what the gate says - not its own opinion."""
    from coapis.models.scene_spec import check_scene_prompt

    for prompt in ("", "只有一句话", "## 角色与目标\n写代码。"):
        scene = _scene(prompt=prompt)
        view = sr.scene_readiness(scene, installed_skills=set())
        expected = list(check_scene_prompt(prompt, name=None, skills=None))
        assert view["missing_sections"] == expected, prompt


def test_readiness_arithmetic_with_gate_faked_empty(monkeypatch):
    """ready/score math is isolated from the gate by faking a clean verdict."""
    monkeypatch.setattr(
        "coapis.models.scene_spec.check_scene_prompt", lambda *a, **k: [],
    )
    view = sr.scene_readiness(_scene("x", skills=["pdf"]), installed_skills={"pdf"})
    assert view["ready"] is True
    assert view["issues"] == 0
    assert view["score"] == 100
    assert view["top_issue"] == ""
    assert view["missing_sections"] == []


def test_missing_skill_is_penalised_harder_than_missing_section(monkeypatch):
    monkeypatch.setattr(
        "coapis.models.scene_spec.check_scene_prompt",
        lambda *a, **k: ["剧本缺『工作流程』：说明步骤。"],
    )
    view = sr.scene_readiness(_scene("x", skills=["pdf"]), installed_skills={"docx"})
    assert view["skills_missing"] == ["pdf"]
    assert view["ready"] is False
    assert view["issues"] == 2
    assert view["score"] == 100 - sr.SECTION_PENALTY - sr.MISSING_SKILL_PENALTY
    # Playbook gaps outrank skill gaps in the headline, but both stay visible.
    assert view["missing_sections"]
    assert "pdf" in view["skills_missing"]
    assert view["top_issue"]


def test_skill_gap_headlines_when_playbook_is_clean(monkeypatch):
    monkeypatch.setattr(
        "coapis.models.scene_spec.check_scene_prompt", lambda *a, **k: [],
    )
    view = sr.scene_readiness(_scene("x", skills=["pdf"]), installed_skills={"docx"})
    assert view["missing_sections"] == []
    assert "pdf" in view["top_issue"]
    assert view["score"] == 100 - sr.MISSING_SKILL_PENALTY


def test_empty_skill_pool_does_not_fabricate_missing_skills():
    """An unscannable pool must not be reported as "every skill is missing"."""
    view = sr.scene_readiness(_scene("x", skills=["pdf", "docx"]), installed_skills=set())
    assert view["skills_declared"] == ["pdf", "docx"]
    assert view["skills_missing"] == []
    assert view["skills_checked"] is False


def test_readiness_never_raises_on_broken_scene():
    view = sr.scene_readiness(object(), installed_skills={"pdf"})
    assert view["scene_id"] == ""
    assert view["ready"] is False
    assert view["score"] <= 100


def test_sections_come_from_the_ruler_not_a_local_copy():
    """Guard against drifting a hardcoded section list."""
    from coapis.models.scene_spec import SCENE_SECTIONS

    assert sr.scene_sections() == tuple(SCENE_SECTIONS)


# --------------------------------------------------------------------------
# Board
# --------------------------------------------------------------------------

def test_board_sorts_worst_first_and_summarises(monkeypatch):
    monkeypatch.setattr(
        "coapis.models.scene_spec.check_scene_prompt", lambda *a, **k: [],
    )
    scenes = [
        _scene("ok", skills=["pdf"], scene_id="a-good"),
        _scene("x", skills=["missing-skill"], scene_id="b-bad"),
        _scene("y", skills=[], scene_id="c-mid"),
    ]
    board = sr.readiness_board(scenes, installed_skills={"pdf"})
    assert board["total"] == 3
    assert board["ready"] == 2
    assert board["not_ready"] == 1
    assert board["installed_skills"] == 1
    # worst first
    assert board["scenes"][0]["scene_id"] == "b-bad"
    assert board["scenes"][-1]["score"] == 100
    assert 0.0 <= board["ready_ratio"] <= 1.0


def test_board_survives_non_iterable_and_broken_rows():
    assert sr.readiness_board([], installed_skills=set())["total"] == 0
    board = sr.readiness_board([object(), None], installed_skills=set())
    assert isinstance(board["scenes"], list)


def test_default_skill_search_dirs_never_raises():
    dirs = sr.default_skill_search_dirs("default")
    assert isinstance(dirs, list)
    for d in dirs:
        assert isinstance(d, Path)


def test_bundled_skill_pool_is_searched_first():
    """The platform's own skills live in the package (agent/skills/<name>-zh)."""
    import coapis

    bundled = Path(coapis.__file__).parent / "agent" / "skills"
    assert sr.default_skill_search_dirs()[0] == bundled


@pytest.mark.parametrize("raw,expected", [
    ("pdf-zh", "pdf"),
    ("browser_cdp-en", "browser_cdp"),
    ("docx_cn", "docx"),
    ("pdf", ""),
    ("", ""),
])
def test_strip_lang_suffix(raw, expected):
    assert sr._strip_lang_suffix(raw) == expected


def _make_scene_db(tmp_path):
    import sqlite3

    path = tmp_path / "coapis.db"
    con = sqlite3.connect(str(path))
    con.execute(
        "create table scenes (scene_id text, name text, category text,"
        " system_prompt text, skills text, status text)"
    )
    con.execute(
        "insert into scenes values (?,?,?,?,?,?)",
        ("s1", "场景A", "coding", "", '["pdf","ghost-skill"]', "active"),
    )
    con.execute(
        "insert into scenes values (?,?,?,?,?,?)",
        ("s2", "坏JSON", "coding", "x", "not-json", "active"),
    )
    con.commit()
    con.close()
    return path


def test_load_scenes_from_sqlite_parses_skills_json(tmp_path):
    scenes = sr.load_scenes_from_sqlite(_make_scene_db(tmp_path))
    assert len(scenes) == 2
    assert scenes[0].name == "场景A"
    assert scenes[0].skills == ["pdf", "ghost-skill"]
    assert scenes[1].skills == []   # 坏 JSON 退空列表，不抛


def _make_scene_db_with_deleted(tmp_path):
    """在 _make_scene_db 之上多插一行软删场景（dev 实锤：57=active51+deleted6）。"""
    import sqlite3

    path = _make_scene_db(tmp_path)
    con = sqlite3.connect(str(path))
    con.execute(
        "insert into scenes values (?,?,?,?,?,?)",
        ("s9", "已删场景", "coding", "x", "[]", "deleted"),
    )
    con.commit()
    con.close()
    return path


def test_load_scenes_from_sqlite_excludes_soft_deleted(tmp_path):
    """SQL 尺子：软删场景不该进 readiness 取数，否则看板与列表两把尺子。"""
    scenes = sr.load_scenes_from_sqlite(_make_scene_db_with_deleted(tmp_path))
    assert [s.name for s in scenes] == ["场景A", "坏JSON"]
    assert all(getattr(s, "status", "") != "deleted" for s in scenes)


def test_readiness_board_excludes_deleted_scene_dict_and_object():
    """两条取数路径都要过滤：dict 行与 SimpleNamespace 对象（sqlite 读法）一视同仁。"""
    from types import SimpleNamespace

    def _row(sid, name, status):
        return SimpleNamespace(id=sid, name=name, category="coding",
                               system_prompt="x" * 200, skills=["pdf"],
                               status=status)

    board = sr.readiness_board(
        [_row("a", "在用", "active"), _row("b", "已删", "deleted"),
         _row("c", "大写已删", "DELETED")],
        installed_skills={"pdf"},
    )
    assert board["total"] == 1
    assert [row["name"] for row in board["scenes"]] == ["在用"]


def test_scene_status_helper_defaults_active():
    """缺 status 字段不能被判成已删（否则存量场景会从看板上凭空消失）。"""
    assert sr._scene_status({"id": "x"}) == "active"
    assert sr._scene_status({"status": None}) == "active"
    assert sr._scene_status({"status": "Deleted"}) == "deleted"


def test_load_scenes_from_sqlite_missing_db_returns_empty(tmp_path):
    assert sr.load_scenes_from_sqlite(tmp_path / "nope.db") == []


def test_scenes_db_path_none_when_store_absent(monkeypatch, tmp_path):
    import coapis.constant as const

    monkeypatch.setattr(const, "SYSTEM_DIR", tmp_path / "nowhere", raising=False)
    assert sr.scenes_db_path() is None


def test_collect_scenes_prefers_service_result():
    class _Listed:
        scenes = [_scene("x", scene_id="from-service")]

    class _Svc:
        def list_scenes(self):
            return _Listed()

    got = sr.collect_scenes(_Svc())
    assert len(got) == 1
    assert got[0].id == "from-service"


def test_collect_scenes_falls_back_to_sqlite(monkeypatch, tmp_path):
    path = _make_scene_db(tmp_path)
    monkeypatch.setattr(sr, "scenes_db_path", lambda: path)

    class _Empty:
        class _Listed:
            scenes = []

        def list_scenes(self):
            return self._Listed()

    got = sr.collect_scenes(_Empty())
    assert len(got) == 2
    assert got[0].skills == ["pdf", "ghost-skill"]


def test_board_on_sqlite_rows_reports_ghost_skill(tmp_path, monkeypatch):
    """End-to-end shape over the real store schema."""
    monkeypatch.setattr(
        "coapis.models.scene_spec.check_scene_prompt",
        lambda *a, **k: ["剧本缺『角色与目标』：说明职责。"],
    )
    scenes = sr.load_scenes_from_sqlite(_make_scene_db(tmp_path))
    board = sr.readiness_board(scenes, installed_skills={"pdf"})
    assert board["total"] == 2
    rows = {r["scene_id"]: r for r in board["scenes"]}
    assert rows["s1"]["skills_missing"] == ["ghost-skill"]
    assert rows["s1"]["ready"] is False
    assert rows["s2"]["skills_missing"] == []


def test_language_suffixed_pool_matches_bare_declaration(tmp_path):
    """A scene declaring ``pdf`` must match an installed ``pdf-zh`` folder."""
    pool = tmp_path / "skills"
    pool.mkdir()
    (pool / "pdf-zh").mkdir()
    (pool / "pdf-zh" / "SKILL.md").write_text("# pdf\n", encoding="utf-8")
    installed = sr.list_installed_skill_names([pool])
    assert installed == {"pdf-zh", "pdf"}
    monkey_scene = _scene("x", skills=["pdf"])
    view = sr.scene_readiness(monkey_scene, installed_skills=installed)
    assert view["skills_missing"] == []
    assert view["skills_checked"] is True
