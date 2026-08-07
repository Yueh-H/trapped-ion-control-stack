"""SSOT 的自我審計。

三份 YAML 是唯一真相源；README 與 capability map 由它們生成。
這個檔案檢查兩件事：SSOT 本身合法，以及生成物沒有漂移。
"""

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

yaml = pytest.importorskip(
    "pyyaml" if False else "yaml",
    reason="pyyaml is a declared dev dependency: pip install -e '.[dev]'",
)

ROOT = Path(__file__).resolve().parents[2]
_RENDER_SPEC = importlib.util.spec_from_file_location(
    "tisl_render_ssot", ROOT / "tools" / "render_ssot.py"
)
assert _RENDER_SPEC is not None and _RENDER_SPEC.loader is not None
_RENDER_MODULE = importlib.util.module_from_spec(_RENDER_SPEC)
_RENDER_SPEC.loader.exec_module(_RENDER_MODULE)
count_test_functions = _RENDER_MODULE.count_test_functions

CLAIM_LEVELS = {
    "planned_only", "implemented", "unit_tested", "integration_tested",
    "software_simulated", "photon_simulated", "electrically_verified", "physical_ion_verified",
}
STRATEGIES = {
    "reuse_with_license", "clean_room_reimplementation", "sanitized_recreation",
    "description_only", "withhold", "requires_permission",
}
STATUSES = {"not_started", "planned", "in_progress", "shipped"}


@pytest.fixture(scope="module")
def caps():
    return yaml.safe_load((ROOT / "capabilities.yaml").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def demos():
    return yaml.safe_load((ROOT / "demos.yaml").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def qas():
    return yaml.safe_load((ROOT / "quality_attributes.yaml").read_text(encoding="utf-8"))


def test_capability_ids_are_unique(caps):
    ids = [c["id"] for c in caps["capabilities"]]
    assert len(ids) == len(set(ids))


@pytest.mark.parametrize("field,allowed", [
    ("claim_level", CLAIM_LEVELS),
    ("public_strategy", STRATEGIES),
    ("implementation_status", STATUSES),
])
def test_capability_enums_are_valid(caps, field, allowed):
    for cap in caps["capabilities"]:
        assert cap[field] in allowed, f"{cap['id']}.{field} = {cap[field]!r}"


def test_every_capability_cites_a_source_path(caps):
    """每項能力都必須有實際的 source path —— 沒有出處的宣稱不進 SSOT。"""
    for cap in caps["capabilities"]:
        assert cap["source_paths"], f"{cap['id']} has no source_paths"


def test_every_evidence_item_states_what_it_cannot_prove(caps):
    """這是最重要的一條：沒有邊界的證據，遲早會被過度引用。"""
    for item in caps["evidence_items"]:
        assert item["does_not_prove"], f"{item['id']} has an empty does_not_prove"
        assert all(str(x).strip() for x in item["does_not_prove"])


def test_no_capability_claims_physical_ion_verification(caps):
    """目前沒有真離子證據。如果哪天有了，這個測試會失敗——那時候再改它。

    刻意做成「有了就失敗」而不是「有了就通過」：
    升級一個 claim level 應該是一個需要明確動作的決定。
    """
    physical = [c["id"] for c in caps["capabilities"] if c["claim_level"] == "physical_ion_verified"]
    assert physical == [], f"{physical} claims physical-ion verification; where is the artifact?"


def test_global_facts_match_the_capability_table(caps):
    declared = caps["meta"]["global_facts"]["physical_ion_verified_count"]
    actual = sum(1 for c in caps["capabilities"] if c["claim_level"] == "physical_ion_verified")
    assert declared == actual


def test_demo_ids_referenced_by_capabilities_exist(caps, demos):
    known = {d["id"] for d in demos["demos"]}
    for cap in caps["capabilities"]:
        unknown = set(cap.get("demo_ids", [])) - known
        assert not unknown, f"{cap['id']} references unknown demos {unknown}"


def test_capabilities_referenced_by_demos_exist(caps, demos):
    known = {c["id"] for c in caps["capabilities"]}
    for demo in demos["demos"]:
        refs = set(demo.get("source_evidence", {}).get("capabilities", []))
        assert refs <= known, f"{demo['id']} references unknown capabilities {refs - known}"


def test_evidence_ids_referenced_by_capabilities_exist(caps):
    known = {e["id"] for e in caps["evidence_items"]}
    for cap in caps["capabilities"]:
        unknown = set(cap.get("evidence", [])) - known
        assert not unknown, f"{cap['id']} references unknown evidence {unknown}"


def test_redaction_categories_referenced_exist(caps):
    known = set(caps["redaction_categories"])
    for cap in caps["capabilities"]:
        unknown = set(cap.get("redaction_requirements", [])) - known
        assert not unknown, f"{cap['id']} references unknown redaction categories {unknown}"


def test_every_demo_has_failure_injection(demos):
    """只有 happy path 的 demo 不算 demo。"""
    for demo in demos["demos"]:
        has = demo.get("failure_injection") or demo.get("failure_catalog")
        assert has, f"{demo['id']} has no failure injection"


def test_every_demo_has_acceptance_criteria(demos):
    for demo in demos["demos"]:
        assert demo.get("acceptance_criteria"), f"{demo['id']} has no acceptance criteria"


def test_every_quality_attribute_has_a_mechanism_and_a_test(qas):
    """只有形容詞、沒有 mechanism 的條目不得存在。"""
    for qa in qas["quality_attributes"]:
        for field in ("mechanism", "automated_test", "metric", "acceptance",
                      "failure_mode", "known_limitation"):
            assert str(qa.get(field, "")).strip(), f"{qa['id']} is missing {field}"


def test_test_function_count_ignores_cache_and_non_python_artifacts(tmp_path):
    tests = tmp_path / "tests"
    cache = tests / "__pycache__"
    cache.mkdir(parents=True)
    (tests / "test_source.py").write_text(
        "def test_top_level():\n    pass\n\n"
        "class TestGroup:\n    def test_method(self):\n        pass\n",
        encoding="utf-8",
    )
    (tests / "notes.txt").write_text("def test_not_python(): pass\n", encoding="utf-8")
    (cache / "test_source.pyc").write_bytes(b"def test_not_source(): pass\n")

    assert count_test_functions(tmp_path) == 2


def test_generated_files_are_in_sync_with_the_ssot():
    """README 的數字必須是生成的。手寫的數字必然漂移。"""
    proc = subprocess.run(
        [sys.executable, "tools/render_ssot.py", "--check"],
        cwd=ROOT, capture_output=True, text=True,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
