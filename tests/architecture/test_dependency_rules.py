"""架構規則。

**任何一條規則，如果只寫在文件裡而沒有對應的自動檢查，就當它不存在。**
這個檔案就是那些檢查。規則編號對應 docs/REPOSITORY_BLUEPRINT.md §3。
"""

import ast
import re
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[2] / "src" / "tisl"


def modules_under(*parts: str) -> list[Path]:
    root = SRC.joinpath(*parts)
    return sorted(p for p in root.rglob("*.py"))


def imports_of(path: Path) -> set[str]:
    """回傳這個檔案 import 到的 tisl 內部模組（已解析相對匯入）。"""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    package_parts = path.relative_to(SRC).parts[:-1]
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.level:
                base = list(package_parts[: len(package_parts) - (node.level - 1)])
                if node.module:
                    base += node.module.split(".")
                found.add(".".join(base))
            elif node.module and node.module.startswith("tisl"):
                found.add(node.module[len("tisl."):])
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("tisl."):
                    found.add(alias.name[len("tisl."):])
    return {m for m in found if m}


# --- A1 --------------------------------------------------------------------

def test_a1_contracts_import_nothing_from_this_repo():
    """共同語言不能有方向。"""
    for path in modules_under("contracts"):
        internal = {m for m in imports_of(path) if not m.startswith("contracts")}
        assert not internal, f"{path.name} imports {internal}; contracts must stay dependency-free"


def test_public_error_projection_is_a_leaf_and_service_does_not_import_control_runtime():
    leaf = SRC / "public_errors.py"
    assert imports_of(leaf) == set()
    for name in ("app.py", "http_run_routes.py", "run_execution.py"):
        imported = imports_of(SRC / "service" / name)
        assert "control.runtime" not in imported, name


# --- A2 --------------------------------------------------------------------

def test_a2_core_does_not_import_any_concrete_adapter():
    """「同一個 core、不同 adapter」的結構保證。

    core 只認識 core.ports 定義的 protocol；一旦它 import 了具體 adapter，
    那句話就只是宣傳詞。
    """
    for path in modules_under("core"):
        offenders = {m for m in imports_of(path) if m.startswith("adapters")}
        assert not offenders, f"{path.name} imports {offenders}"


def test_a2_core_does_not_touch_the_filesystem():
    """core 不做 I/O——這讓它可以被完整地單元測試。

    原始資料的落盤是注入進來的 writer 做的，不是 core 自己做的。
    """
    banned = re.compile(r"\b(open\(|Path\(|\.write_text\(|\.read_text\(|os\.makedirs)")
    for path in modules_under("core"):
        text = path.read_text(encoding="utf-8")
        hits = [line for line in text.splitlines()
                if banned.search(line) and not line.strip().startswith("#")]
        assert not hits, f"{path.name} appears to touch the filesystem: {hits}"


# --- A3 --------------------------------------------------------------------

def test_a3_service_contains_no_business_rules():
    """服務層一旦開始做判斷，HTTP 與 CLI 就會有兩套行為。"""
    banned = ("Acceptance(", "derive_public_status", "RunLifecycle(", "run_all(")
    for path in modules_under("service"):
        text = path.read_text(encoding="utf-8")
        for token in banned:
            assert token not in text, f"{path.name} contains business logic marker {token!r}"


# --- A4 --------------------------------------------------------------------

def test_a4_demos_define_no_new_contracts():
    """demo 必須是 platform 的用法，不是第二個平台。"""
    demos = Path(__file__).resolve().parents[2] / "demos"
    if not demos.exists():
        pytest.fail("demos/ is missing; the blueprint requires it")
    for path in sorted(demos.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        classes = [n.name for n in ast.walk(tree) if isinstance(n, ast.ClassDef)]
        assert not classes, f"{path} defines classes {classes}; demos should compose, not define"


# --- A5 --------------------------------------------------------------------

def test_a5_no_hardcoded_hosts_or_addresses():
    """換一台機器就要改十幾個檔，是可攜性問題；把內部網段寫進公開 repo，是洩漏問題。

    比對樣式定義在這裡（測試程式），刻意不寫進任何文件——
    否則規則本身會讓檢查在自己身上失敗。
    """
    ipv4 = re.compile(r"\b\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b")
    allowed = {"127.0.0.1", "0.0.0.0"}
    root = Path(__file__).resolve().parents[2]
    excluded = {".git", ".venv", "build", "site-packages"}
    targets = [p for p in root.rglob("*.py") if excluded.isdisjoint(p.parts)]
    targets += [p for p in (root / "src").rglob("*.html")]
    for path in targets:
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            for hit in ipv4.findall(line):
                assert hit in allowed, f"{path}:{n} hardcodes address {hit}"


# --- A6 --------------------------------------------------------------------

def test_a6_every_result_path_goes_through_a_claim_level():
    """核心不變式：沒有 claim level 的結果在型別上不存在。

    唯一組裝 EvidenceBundle 的地方是 core.evidence.build_bundle；
    如果別處也能組，這個不變式就有旁路。
    """
    builders = []
    for path in SRC.rglob("*.py"):
        if path.name == "evidence.py" and path.parent.name in {"core", "contracts"}:
            continue
        if "EvidenceBundle(" in path.read_text(encoding="utf-8"):
            builders.append(str(path.relative_to(SRC)))
    assert not builders, f"EvidenceBundle is constructed outside core.evidence: {builders}"


# --- A7 --------------------------------------------------------------------

#: The calibration *engine*: it may only reach concrete procedure kinds, strategies
#: and fitters through their registries.  The moment it imports one, "add a kind
#: without touching the engine" is a slogan instead of a property.
CALIBRATION_ENGINE = ("graph.py", "dag.py", "staleness.py", "planner.py", "runner.py", "repository.py")
BUILTIN_KIND_IDS = ("scan_fit", "check", "derive")


def test_a7_calibration_engine_ignores_concrete_procedure_kinds():
    engine_root = SRC / "calibration"
    for name in CALIBRATION_ENGINE:
        path = engine_root / name
        if not path.exists():
            continue
        imported = imports_of(path)
        offenders = {m for m in imported if m.startswith("calibration.procedures.")}
        assert not offenders, f"{name} imports concrete procedure kinds {offenders}"
        text = path.read_text(encoding="utf-8")
        # Special-casing means *branching on the kind id* (kind == "check", kind in {...});
        # a plan role or a log label that happens to share the word is not dispatch.
        pattern = re.compile(
            r"kind\s*(==|!=|in|not in)\s*[\(\{\[]?\s*[\"'](" + "|".join(BUILTIN_KIND_IDS) + r")[\"']"
        )
        hits = pattern.findall(text)
        assert not hits, (
            f"{name} branches on procedure kind ids {sorted({kind for _, kind in hits})}; "
            "dispatch through the registry instead"
        )


def test_package_name_does_not_shadow_the_stdlib():
    """套件叫 tisl 而不是 platform —— 後者會遮蔽標準函式庫的 platform 模組。"""
    import platform as stdlib_platform

    assert stdlib_platform.__name__ == "platform"
    assert not (SRC.parent / "platform").exists()
