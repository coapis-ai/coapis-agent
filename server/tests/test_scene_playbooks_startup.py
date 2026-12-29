"""内置场景剧本升级链的反证测试。

尺子来自实测符号与实测行为（勿凭印象增删）：
  coapis.services.scene_playbooks: load_playbook_pack / _merge_skills / apply_scene_playbooks
  coapis.models.scene_spec:        SCENE_SECTIONS / check_scene_prompt

实测行为（scene_playbooks.py:115-203）：
  stats = {scanned, updated, skill_updated, skip_missing, skip_user, skip_ok,
           skip_bad_pack, errors}
  幂等靠「现文已过闸门则 skip_ok」，源码里没有 playbook 标记位；
  数据目录缺失返回全零；表结构异常走 except 累加 errors，绝不抛出。
"""
import json
import sqlite3

import pytest

from coapis.models.scene_spec import SCENE_SECTIONS, check_scene_prompt
from coapis.services.scene_playbooks import (
    _merge_skills,
    apply_scene_playbooks,
    load_playbook_pack,
)


def _good_prompt(tag="台账"):
    """确定能过闸门的剧本：六个真段名 + 各段超 30 字 + 具体名词 + 点名 docx。"""
    secs = {
        SCENE_SECTIONS[0]: (
            "我是%s整理助手，服务于业务科室经办人，目标是在 30 日内交付《%s台账表》"
            "与季度分析说明，交付物可直接归档，不需要二次改写。" % (tag, tag)
        ),
        SCENE_SECTIONS[1]: (
            "当用户交来一批原始记录要求成表、要求补建台账、或要求按季度口径出分析"
            "说明时启用；只是询问政策条文含义时不启用，直接作答即可不必走流程。"
        ),
        SCENE_SECTIONS[2]: (
            "我使用 docx 技能产出可交付文档，使用 xlsx 技能生成附表；依据《地表水环境"
            "质量标准》GB 3838-2002 的字段口径做校验，缺字段先出待补清单再动笔。"
        ),
        SCENE_SECTIONS[3]: (
            "1. 清点字段是否齐备并出体检表；2. 统一单位与编码，异常值单列不删行；"
            "3. 按周期统计并复核合计；4. 生成台账与说明；5. 交付前自查缺项与重复行。"
        ),
        SCENE_SECTIONS[4]: (
            "交付骨架固定为：一、概况；二、明细表；三、异常清单；四、结论建议。明细"
            "表列名为「序号｜名称｜数值｜单位｜备注」，缺项写「未采集」而不是留空。"
        ),
        SCENE_SECTIONS[5]: (
            "缺字段率高于 5% 时不出结论，改出待补清单；不得编造未提供的数值；重复"
            "记录必须合并并在备注注明；超过 200 行时分批交付并说明批次边界。"
        ),
    }
    return "\n\n".join("## %s\n%s" % (k, v) for k, v in secs.items())


def _entry(prompt=None, skills=None, name="甲"):
    return {"name": name, "prompt": _good_prompt() if prompt is None else prompt,
            "skills": skills or []}


def _pack_dir(tmp_path, scene_id="alpha", **kw):
    d = tmp_path / "pack"
    d.mkdir(exist_ok=True)
    body = kw.get("prompt") if kw.get("prompt") is not None else _good_prompt()
    (d / ("%s.md" % scene_id)).write_text(body, encoding="utf-8")
    (d / "index.json").write_text(
        json.dumps({scene_id: {"skills": kw.get("skills") or []}}, ensure_ascii=False),
        encoding="utf-8",
    )
    return str(d)


def _db(tmp_path, rows=None, columns=("scene_id", "name", "skills",
                                      "system_prompt", "created_by"), name="t.db"):
    path = str(tmp_path / name)
    conn = sqlite3.connect(path)
    conn.execute("create table scenes (%s)" % ", ".join(c for c in columns))
    for r in rows or []:
        conn.execute(
            "insert into scenes (%s) values (%s)"
            % (", ".join(r), ", ".join("?" for _ in r)),
            [r[k] for k in r],
        )
    conn.commit()
    conn.close()
    return path


def _sysrow(prompt="旧剧本", skills="[]"):
    return {"scene_id": "alpha", "name": "甲", "skills": skills,
            "system_prompt": prompt, "created_by": "system"}


def _read(db_path, scene_id="alpha"):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    row = conn.execute("select * from scenes where scene_id=?", (scene_id,)).fetchone()
    conn.close()
    return dict(row) if row else None


def test_pack_dir_missing_returns_all_zero(tmp_path):
    """数据目录不存在必须安静返回零计数——这是启动期钩子，抛异常会拖死整个服务。"""
    db = _db(tmp_path, [_sysrow()])
    stats = apply_scene_playbooks(db, pack_dir=str(tmp_path / "nope"))
    assert stats["scanned"] == 0
    assert stats["updated"] == 0
    assert stats["errors"] == 0


def test_backfills_unqualified_prompt(tmp_path):
    db = _db(tmp_path, [_sysrow()])
    stats = apply_scene_playbooks(db, pack={"alpha": _entry()})
    assert stats["updated"] == 1, stats
    row = _read(db)
    assert check_scene_prompt(row["system_prompt"], name="甲", skills=[]) == []


def test_second_run_is_no_op(tmp_path):
    db = _db(tmp_path, [_sysrow()])
    pack = {"alpha": _entry()}
    apply_scene_playbooks(db, pack=pack)
    second = apply_scene_playbooks(db, pack=pack)
    assert second["updated"] == 0
    assert second["skip_ok"] == 1, second


def test_dry_run_writes_nothing(tmp_path):
    db = _db(tmp_path, [_sysrow()])
    stats = apply_scene_playbooks(db, pack={"alpha": _entry()}, dry_run=True)
    assert stats["updated"] == 1
    assert _read(db)["system_prompt"] == "旧剧本"


def test_never_touches_non_system_scene(tmp_path):
    row = _sysrow()
    row["created_by"] = "admin"
    db = _db(tmp_path, [row])
    stats = apply_scene_playbooks(db, pack={"alpha": _entry()})
    assert stats["skip_user"] == 1
    assert stats["updated"] == 0
    assert _read(db)["system_prompt"] == "旧剧本"


def test_scene_missing_in_db_is_skipped(tmp_path):
    db = _db(tmp_path, [])
    stats = apply_scene_playbooks(db, pack={"alpha": _entry()})
    assert stats["skip_missing"] == 1
    assert stats["updated"] == 0


def test_entry_without_prompt_is_skipped(tmp_path):
    db = _db(tmp_path, [_sysrow()])
    stats = apply_scene_playbooks(db, pack={"alpha": {"name": "甲", "skills": []}})
    assert stats["skip_bad_pack"] == 1
    assert _read(db)["system_prompt"] == "旧剧本"


def test_playbook_that_fails_gate_is_not_written(tmp_path):
    """随包剧本自己不过闸门时宁可不写，不能把不合格内容推上线。"""
    db = _db(tmp_path, [_sysrow()])
    stats = apply_scene_playbooks(db, pack={"alpha": _entry(prompt="很短的剧本")})
    assert stats["skip_bad_pack"] == 1
    assert _read(db)["system_prompt"] == "旧剧本"


def test_declared_skill_absent_from_body_blocks_write(tmp_path):
    """库里声明了技能、正文却没点名，闸门判不合格，升级必须跳过而不是硬写。

    实测：declared 取自 DB 行 skills 列（scene_playbooks.py:164-173），不是 pack entry。
    """
    db = _db(tmp_path, [_sysrow(skills='["docx"]')])
    body = _good_prompt().replace("docx", "某个工具")
    stats = apply_scene_playbooks(db, pack={"alpha": _entry(prompt=body, skills=["docx"])},
                                  installed_skills=frozenset({"docx"}))
    assert stats["skip_bad_pack"] == 1


def test_skill_mounted_only_when_installed(tmp_path):
    # 库里没挂、运行时可用 → 应挂上
    db = _db(tmp_path, [_sysrow(skills="[]")])
    stats = apply_scene_playbooks(db, pack={"alpha": _entry(skills=["docx"])},
                                  installed_skills=frozenset({"docx"}))
    assert stats["skill_updated"] == 1
    assert json.loads(_read(db)["skills"]) == ["docx"]

    # 库里已挂上 → 无变化不计数（幂等）
    db3 = _db(tmp_path, [_sysrow(skills='["docx"]')], name="t3.db")
    stats3 = apply_scene_playbooks(db3, pack={"alpha": _entry(skills=["docx"])},
                                   installed_skills=frozenset({"docx"}))
    assert stats3["skill_updated"] == 0

    # 技能运行时不存在 → 不得挂载，也不得清掉原有声明
    db2 = _db(tmp_path, [_sysrow(skills='["docx"]')], name="t2.db")
    stats2 = apply_scene_playbooks(db2, pack={"alpha": _entry(skills=["xlsx"])},
                                   installed_skills=frozenset({"pdf"}))
    assert stats2["skill_updated"] == 0
    assert json.loads(_read(db2)["skills"]) == ["docx"]


def test_dirty_skills_column_is_not_emptied(tmp_path):
    """skills 列是脏数据时不得清空，只能追加。"""
    db = _db(tmp_path, [_sysrow(skills="docx,,[")])
    apply_scene_playbooks(db, pack={"alpha": _entry(skills=["xlsx"])},
                          installed_skills=frozenset({"xlsx"}))
    raw = _read(db)["skills"]
    assert "docx" in raw and "xlsx" in raw


def test_merge_skills_semantics():
    assert _merge_skills('["docx"]', ["docx", "xlsx"]) is not None
    assert json.loads(_merge_skills('["docx"]', ["docx", "xlsx"])) == ["docx", "xlsx"]
    assert _merge_skills('["docx"]', ["docx"]) is None  # 无变化返回 None
    out = _merge_skills("不是JSON", ["pdf"])
    assert out is not None and "pdf" in json.loads(out)


def test_missing_columns_raises_instead_of_silent_zero(tmp_path):
    """实测行为：scenes 缺列时 select 抛 OperationalError（scene_playbooks.py:135 的
    try 只带 finally）。启动期靠 repository_factory 的 except Exception 兜住，不崩服务。

    这里锁住两点：异常类型明确、且绝不写库。防止将来被改成「静默吞掉数据问题」。
    """
    db = _db(tmp_path, [], columns=("scene_id", "name", "system_prompt"))
    with pytest.raises(sqlite3.OperationalError):
        apply_scene_playbooks(db, pack={"alpha": _entry()})
    assert _read(db, "alpha") is None


def test_bundled_pack_all_playbooks_pass_gate():
    """随包剧本是这条链的唯一数据源；目录空或剧本不合格都算功能未完成。"""
    pack = load_playbook_pack()
    assert pack, "server/coapis/data/scene_playbooks 没有数据，剧本升级等于空转"
    for scene_id, entry in sorted(pack.items()):
        assert entry.get("prompt"), "剧本 %s 没有正文" % scene_id
        probs = check_scene_prompt(entry["prompt"], name=entry.get("name") or scene_id,
                                   skills=list(entry.get("skills") or []))
        assert probs == [], "随包剧本不合格 %s: %s" % (scene_id, probs)
