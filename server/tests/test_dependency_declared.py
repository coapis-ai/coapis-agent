"""依赖口径守卫（2026-12-05）

锁住三件此前会漂移的事：

1. ``deps_check.PLATFORM_OPTIONAL_DEPS`` 是平台向智能体承诺的"这些库可用"清单，
   但历史上 pandas / PyPDF2 / pdfplumber / xlrd / xlwt 只出现在这份运行时清单里，
   pyproject 没有任何 extras 能把它们装出来 —— 承诺与安装口径脱节，智能体照着
   承诺写的代码必然 ModuleNotFound。
2. requirements.txt 是影子清单，历史上和 pyproject 各写各的（下限不一致、
   单边声明），导致镜像与 pip 装法行为不同。
3. ``c2a-protocol`` / ``c2a-tools`` 是私有包，公共 PyPI 上不存在（实测
   ``pip index versions c2a-protocol`` 报 No matching distribution found）。
   一旦误写进 pyproject，``pip install -e ./server`` 会直接失败。
"""

import re
import sys
from pathlib import Path

import pytest

SERVER_DIR = Path(__file__).resolve().parents[1]
PYPROJECT = SERVER_DIR / "pyproject.toml"
REQUIREMENTS = SERVER_DIR / "requirements.txt"

if sys.version_info < (3, 11):  # tomllib
    pytest.skip("needs tomllib (Python >= 3.11)", allow_module_level=True)

import tomllib  # noqa: E402


def _norm(name):
    return re.sub(r"[-_.]+", "-", name.lower())


def _req_name(text):
    """从一条 PEP 508 声明里取包名（去掉 extras / 版本 / marker）。"""
    head = re.split(r"[\[<>=!~;]", text.strip(), maxsplit=1)[0]
    return _norm(head)


def _load_pyproject():
    with PYPROJECT.open("rb") as fh:
        return tomllib.load(fh)


def _declared_names():
    """pyproject 里声明过的全部包名（核心 + 所有 extras），已归一化。"""
    data = _load_pyproject()
    names = {_req_name(d) for d in data["project"]["dependencies"]}
    for extras in data["project"].get("optional-dependencies", {}).values():
        names |= {_req_name(d) for d in extras}
    return names


def _extra_names(extra):
    data = _load_pyproject()
    extras = data["project"].get("optional-dependencies", {})
    assert extra in extras, "missing extra: %s" % extra
    return {_req_name(d) for d in extras[extra]}


def _requirements_names():
    """requirements.txt 中生效（未注释）的包名集合。"""
    names = set()
    for line in REQUIREMENTS.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        names.add(_req_name(stripped))
    return names


def test_platform_optional_deps_are_installable():
    """运行时承诺的每一个库，都必须能被 pyproject 的某个安装口径装出来。"""
    from coapis.utils.deps_check import PLATFORM_OPTIONAL_DEPS

    assert PLATFORM_OPTIONAL_DEPS, "runtime promise list became empty"
    declared = _declared_names()
    missing = sorted(
        name for name in PLATFORM_OPTIONAL_DEPS if _norm(name) not in declared
    )
    assert not missing, (
        "PLATFORM_OPTIONAL_DEPS 承诺了这些库，但 pyproject 没有任何 extras 装得出来: "
        "%s" % ", ".join(missing)
    )


def test_requirements_are_covered_by_pyproject():
    """影子清单不得出现 pyproject 未声明的包（否则镜像与 pip 装法不一致）。"""
    declared = _declared_names()
    only_req = sorted(n for n in _requirements_names() if n not in declared)
    assert not only_req, (
        "requirements.txt 里有 pyproject 未声明的包: %s" % ", ".join(only_req)
    )


def test_document_toolchain_packages_declared():
    """文档处理链真实 import 的库必须显式声明，不许靠上游传递依赖兜着。"""
    documents = _extra_names("documents")
    for pkg in ("pymupdf", "pymupdf4llm", "markitdown", "pandas", "openpyxl",
                "python-docx", "python-pptx", "reportlab"):
        assert pkg in documents, "documents extra 缺 %s" % pkg


def test_runtime_lazy_packages_have_declared_extra():
    """函数内懒加载的能力包，也必须有一个安装口径能拿到。"""
    assert "alibabacloud-tea" in _extra_names("channels")
    assert "sounddevice" in _extra_names("sip")
    assert "playwright" in _extra_names("browser")


def test_private_packages_not_declared():
    """c2a-* 是私有包，公共 PyPI 不存在；误写进 pyproject 会让 pip 安装直接失败。"""
    declared = _declared_names()
    for pkg in ("c2a-protocol", "c2a-tools"):
        assert pkg not in declared, (
            "%s 不在公共 PyPI，不得写进 pyproject 依赖" % pkg
        )


def test_no_empty_extra_declared():
    """不得再出现内容为空的 extra（历史上 full 就是这么来的：写一堆解析不出来的名字）。"""
    data = _load_pyproject()
    for extra, items in data["project"].get("optional-dependencies", {}).items():
        assert items, "extra %s 为空" % extra
        assert all(_req_name(d) for d in items), "extra %s 含解析不出包名的条目" % extra


def test_no_bom_in_tracked_text_files():
    """禁止 BOM（D9，2026-12-05 拍板）。

    requirements.txt / constraints.txt 历史上反复被写进 BOM，pip 会把首行注释
    当成包名解析，报 "Invalid requirement" —— 整条 pip install 直接失败。
    这里对整个 server 与 tech_docs 的文本文件做全量扫描，锁住复发路径。
    """
    suffixes = (".py", ".toml", ".txt", ".md", ".json", ".yaml", ".yml")
    roots = [SERVER_DIR, SERVER_DIR.parent / "tech_docs"]
    offenders = []
    for root in roots:
        if not root.is_dir():
            continue
        for path in root.rglob("*"):
            if not path.is_file() or path.suffix not in suffixes:
                continue
            parts = set(path.parts)
            if "__pycache__" in parts or "node_modules" in parts:
                continue
            with path.open("rb") as fh:
                if fh.read(3) == b"\xef\xbb\xbf":
                    offenders.append(str(path.relative_to(SERVER_DIR.parent)))
    assert not offenders, "这些文件开头带 BOM，必须剥掉: %s" % ", ".join(offenders)
