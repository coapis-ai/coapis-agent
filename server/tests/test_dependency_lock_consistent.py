"""依赖锁一致性守卫。

锁文件 server/deploy/requirements.lock.txt 是镜像构建的 PIP_CONSTRAINT 来源。
它一旦和声明漂移、或者内容本身自相矛盾，构建会在很后面才炸，或者干脆悄悄
装出另一个世界 —— 这两条路我们都踩过，所以把它们钉在测试里。

四个断言：
  1) 锁文件格式合法（name==version）
  2) requirements.txt 声明的包在锁里都有落点（漏了就会跟着 latest 飘）
  3) 锁里的版本满足 pyproject / requirements.txt / Dockerfile / constraints.txt 的下限与上限
  4) 声明里的版本号必须是 PyPI 真发布过的（sounddevice>=0.24.0 那种幽灵下限的 watchdog）
另外附带一条：dev 容器在跑时，实装版本必须与锁一致（跑在容器里没 docker 命令则跳过）。
"""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest

SERVER_DIR = Path(__file__).resolve().parent.parent
LOCK_PATH = SERVER_DIR / "deploy" / "requirements.lock.txt"
REQUIREMENTS_PATH = SERVER_DIR / "requirements.txt"
PYPROJECT_PATH = SERVER_DIR / "pyproject.toml"
DOCKERFILE_PATH = SERVER_DIR / "deploy" / "Dockerfile"
CONSTRAINTS_PATH = SERVER_DIR / "constraints.txt"

_SPEC_RE = re.compile(
    r"^\s*([A-Za-z0-9_.\-]+)\s*(?:\[[^\]]*\])?\s*((?:[<>~=!]+\s*[0-9A-Za-z_.\-!+]+(?:\s*,\s*[<>~=!]+\s*[0-9A-Za-z_.\-!+]+)*)?)",
)


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


# 构建工具不入锁：pip/setuptools/wheel 来自 build-system requires 与解析环境，
# 而 PIP_CONSTRAINT 只约束「被安装的包」，不会把镜像自带的 pip 升到约束值。
# 留着它们会让「运行镜像 == 锁」这把尺子恒红（实测 镜像 pip 24.0 / 锁 26.1.2）。
_BUILD_TOOLS = {"pip", "setuptools", "wheel"}


def _ver_key(value: str) -> list:
    parts = [int(x) for x in re.findall(r"\d+", value)[:5]]
    return parts + [0] * (5 - len(parts))


def _parse_specs(lines) -> list:
    """从若干行里抽出 (包名, 版本约束串)。"""
    out = []
    for line in lines:
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        m = _SPEC_RE.match(s)
        if not m:
            continue
        spec = m.group(2).strip()
        if spec:
            out.append((m.group(1), spec))
    return out


def _lock_map() -> dict:
    rows = {}
    for line in LOCK_PATH.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        assert "==" in s, f"锁文件行必须是 name==version：{s!r}"
        name, _, version = s.partition("==")
        rows[_norm(name)] = version.strip()
    return rows


def _satisfies(installed: str, spec: str) -> list:
    """返回违反的比较子句列表；空列表代表全部满足。"""
    bad = []
    for op, want in re.findall(r"(<=|>=|==|~=|<|>)\s*([0-9A-Za-z_.\-!+]+)", spec):
        try:
            a, b = _ver_key(installed), _ver_key(want)
        except ValueError:
            continue
        ok = {
            "<": a < b,
            "<=": a <= b,
            ">": a > b,
            ">=": a >= b,
            "==": installed == want,
            "~=": a >= b and a[0] == b[0],
        }[op]
        if not ok:
            bad.append(f"{op}{want}")
    return bad


def _all_declared_specs() -> list:
    """四个文件里所有带版本约束的声明 -> (来源, 包名, 约束)。"""
    out = []
    for label, path in (("requirements.txt", REQUIREMENTS_PATH),
                        ("constraints.txt", CONSTRAINTS_PATH)):
        for name, spec in _parse_specs(path.read_text(encoding="utf-8").splitlines()):
            out.append((label, name, spec))
    # pyproject：dependencies / extras 里的字符串项
    src = PYPROJECT_PATH.read_text(encoding="utf-8").split("[tool.", 1)[0]
    for item in re.findall(r'"([A-Za-z0-9_.\-\[\]]+\s*[<>~=!][^"]*)"', src):
        parsed = _parse_specs([item])
        if parsed:
            out.append(("pyproject.toml", parsed[0][0], parsed[0][1]))
    # Dockerfile：RUN pip install 的引号串与裸包名
    for line in DOCKERFILE_PATH.read_text(encoding="utf-8").splitlines():
        if "pip install" not in line and "pip," not in line:
            continue
        for chunk in re.findall(r"([A-Za-z0-9_.\-]+(?:\[[^\]]*\])?[<>~=!]+[0-9A-Za-z_.\-!+]+(?:[<>~=!,]+[0-9A-Za-z_.\-!+]+)*)", line):
            parsed = _parse_specs([chunk])
            if parsed:
                out.append(("Dockerfile", parsed[0][0], parsed[0][1]))
    return out


def test_lock_file_exists_and_wellformed():
    assert LOCK_PATH.is_file(), f"缺少依赖锁：{LOCK_PATH}"
    rows = _lock_map()
    assert len(rows) > 150, f"锁文件条目异常少（{len(rows)}），像是被截断"
    build_tools = sorted(k for k in rows if k in _BUILD_TOOLS)
    assert not build_tools, f"锁文件混入构建工具 {build_tools}：生成后必须剔除"
    bad = [ln.strip() for ln in LOCK_PATH.read_text(encoding="utf-8").splitlines()
           if ln.strip() and not ln.startswith("#")
           and not re.match(r"^[A-Za-z0-9_.\-]+==[0-9A-Za-z_.\-!+]+$", ln.strip())]
    assert not bad, f"锁文件存在非法行: {bad[:5]}"
    # 锁必须自证来历：注释里写清来源和升级办法，否则后人只会当垃圾删掉
    head = "\n".join(LOCK_PATH.read_text(encoding="utf-8").splitlines()[:40])
    for token in ("PIP_CONSTRAINT", "升级"):
        assert token in head, f"锁文件头注释缺少 {token!r} 说明"


def test_lock_covers_requirements():
    rows = _lock_map()
    declared = [n for n, _ in _parse_specs(REQUIREMENTS_PATH.read_text(encoding="utf-8").splitlines())]
    assert declared, "requirements.txt 没解析出任何包，检查格式"
    missing = [n for n in declared if _norm(n) not in rows]
    assert not missing, (
        f"requirements.txt 声明了 {len(declared)} 个包，锁里缺 {len(missing)} 个: {missing[:10]} "
        "—— 缺的包构建时会跟着 PyPI latest 飘，等于没锁"
    )


def test_lock_versions_satisfy_declared_ranges():
    rows = _lock_map()
    violations = []
    for label, name, spec in _all_declared_specs():
        installed = rows.get(_norm(name))
        if installed is None:
            continue
        bad = _satisfies(installed, spec)
        if bad:
            violations.append(f"{label}: {name}{spec} 但锁里是 {installed}（违反 {bad}）")
    assert not violations, "锁与声明冲突：\n  " + "\n  ".join(violations[:15])


def test_declared_versions_exist_on_pypi():
    """无解声明 watchdog：包名必须存在，且下限必须在 PyPI 上有可满足的版本。

    历史教训：pyproject 里 sounddevice>=0.24.0 —— PyPI 上 sounddevice 最高只到 0.5.6，
    0.24.0 从来没发布过，于是 .[sip] / .[local] 在任何机器上都解析无解，
    而测试一直是绿的，因为根本没人装过那个 extra。
    注意 >=1.13 这种写法本身合法（不必等于某个发布版本号），所以这里判断的是
    "有没有任何一个发布版本能满足下限"，不是"这个版本号是否被发布过"。
    """
    # 仓内 vendored 包不在 PyPI 上，名字允许查不到
    vendored = {"c2a-protocol", "c2a-tools", "c2a-sdk"}
    wanted = {}
    for _, name, spec in _all_declared_specs():
        for m in re.finditer(r"(>=|~=)\s*([0-9][0-9A-Za-z_.\-!+]*)", spec):
            wanted.setdefault(name.lower(), set()).add(m.group(2))
    assert wanted, "没收集到任何版本下限，检查解析逻辑"

    missing = []
    import urllib.error
    import urllib.request
    for name, floors in sorted(wanted.items()):
        try:
            with urllib.request.urlopen(f"https://pypi.org/pypi/{name}/json", timeout=20) as resp:
                releases = set(json.load(resp)["releases"].keys())
        except urllib.error.HTTPError as exc:
            if exc.code == 404 and _norm(name) in vendored:
                continue
            if exc.code == 404:
                missing.append(f"{name}: PyPI 上查无此包名（404）")
                continue
            pytest.skip(f"PyPI 返回 HTTP {exc.code}，跳过无解声明检测")
        except Exception as exc:  # 断网/超时不算失败，离线跑测不能被它拖红
            pytest.skip(f"无法访问 PyPI（{type(exc).__name__}），跳过无解声明检测")
        keys = [_ver_key(r) for r in releases]
        if not keys:
            missing.append(f"{name}: PyPI 上没有任何发布版本")
            continue
        highest = max(keys)
        for floor in sorted(floors):
            if _ver_key(floor) > highest:
                missing.append(
                    f"{name}>= {floor} 永远无法满足：PyPI 上最高只有 "
                    f"{max(releases, key=_ver_key)}"
                )
    assert not missing, "无解依赖声明：\n  " + "\n  ".join(missing[:10])


def _container_closure():
    """dev 运行镜像的实装闭包；拿不到就返回 None。"""
    try:
        out = subprocess.run(
            ["docker", "exec", "coapis-server-dev", "python", "-c",
             "import importlib.metadata as m, json; "
             "print(json.dumps({d.metadata['Name']: d.version for d in m.distributions()}))"],
            capture_output=True, text=True, timeout=120,
        )
        if out.returncode != 0:
            return None
        data = json.loads(out.stdout.strip())
        return {_norm(k): v for k, v in data.items()} or None
    except Exception:
        return None


def test_running_image_matches_lock():
    closure = _container_closure()
    if closure is None:
        pytest.skip("dev 容器 coapis-server-dev 不可用，跳过实装对账")
    rows = _lock_map()
    drift = {k: (v, closure.get(k, "未装")) for k, v in rows.items() if closure.get(k) != v}
    assert not drift, (
        f"运行镜像与锁不一致 {len(drift)} 项（前 10）: "
        f"{list(drift.items())[:10]} —— 说明容器跑的是旧镜像，或有人绕锁装了包"
    )
