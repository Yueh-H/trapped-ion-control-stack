"""SSOT 的自我審計。

三份 YAML 是唯一真相源；README 與 capability map 由它們生成。
這個檔案檢查兩件事：SSOT 本身合法，以及生成物沒有漂移。
"""

import importlib.util
import re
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
shipped_demo_entrypoints = _RENDER_MODULE.shipped_demo_entrypoints

CLAIM_LEVELS = {
    "planned_only", "implemented", "unit_tested", "integration_tested",
    "software_simulated", "photon_simulated", "electrically_verified", "physical_ion_verified",
}
STRATEGIES = {
    "reuse_with_license", "clean_room_reimplementation", "sanitized_recreation",
    "description_only", "withhold", "requires_permission",
}
AUTOMATED_TEST_STATUSES = {"current", "planned"}
STATUSES = {"not_started", "planned", "in_progress", "shipped"}
CLAIM_ORDER = (
    "planned_only", "implemented", "unit_tested", "integration_tested",
    "software_simulated", "photon_simulated", "electrically_verified",
    "physical_ion_verified",
)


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


def test_shipped_capabilities_point_to_current_repo_code_and_tests(caps):
    """Shipped means reproducible in this checkout, not implemented elsewhere."""
    assert caps["meta"]["schema_version"] >= 2
    for cap in caps["capabilities"]:
        if cap["implementation_status"] != "shipped":
            continue
        assert cap["source_system"] == "tisl", (
            f"{cap['id']} is shipped but cites {cap['source_system']!r} instead of this repo"
        )
        assert cap["tests"], f"{cap['id']} is shipped without a current-repo test"
        for field in ("source_paths", "tests"):
            for reference in cap[field]:
                relative = str(reference).split(":", 1)[0]
                assert (ROOT / relative).exists(), (
                    f"{cap['id']}.{field} cites missing current-repo path {reference!r}"
                )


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


def test_shipped_high_claims_require_local_evidence_artifacts(caps):
    """A current-repo simulation/electrical claim needs more than source and tests."""
    evidence = {item["id"]: item for item in caps["evidence_items"]}
    software_floor = CLAIM_ORDER.index("software_simulated")
    electrical_floor = CLAIM_ORDER.index("electrically_verified")
    for cap in caps["capabilities"]:
        if cap["implementation_status"] != "shipped":
            continue
        rank = CLAIM_ORDER.index(cap["claim_level"])
        if rank >= software_floor:
            assert cap["evidence"], (
                f"{cap['id']} is a shipped {cap['claim_level']} claim without evidence"
            )
        if rank >= electrical_floor:
            for evidence_id in cap["evidence"]:
                artifact = evidence[evidence_id].get("artifact_path")
                assert artifact and (ROOT / artifact).exists(), (
                    f"{cap['id']} cites no local artifact for {evidence_id}"
                )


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


def test_runnable_demo_cli_paths_name_the_discovered_entrypoint(demos):
    declared = {demo["id"]: demo for demo in demos["demos"]}
    for demo_id, entrypoint in shipped_demo_entrypoints().items():
        command = declared[demo_id].get("cli_path", "")
        if command.startswith("python "):
            assert f"python {entrypoint}" in command, (
                f"{demo_id}.cli_path does not name runnable entry point {entrypoint}"
            )


def test_every_quality_attribute_has_a_mechanism_and_a_test(qas):
    """只有形容詞、沒有 mechanism 的條目不得存在。"""
    for qa in qas["quality_attributes"]:
        for field in ("mechanism", "automated_test", "metric", "acceptance",
                      "failure_mode", "known_limitation"):
            assert str(qa.get(field, "")).strip(), f"{qa['id']} is missing {field}"


def test_current_quality_attribute_checks_point_to_existing_repo_paths(qas):
    """A planned check is a spec; only current may claim executable evidence."""

    for qa in qas["quality_attributes"]:
        status = qa.get("automated_test_status")
        assert status in AUTOMATED_TEST_STATUSES, (
            f"{qa['id']}.automated_test_status = {status!r}"
        )
        paths = qa.get("automated_test_paths")
        assert isinstance(paths, list), f"{qa['id']}.automated_test_paths must be a list"
        if qa.get("implementation_status") == "shipped":
            assert status == "current", (
                f"{qa['id']} is shipped but its automated check is {status!r}"
            )
        if status != "current":
            continue
        assert paths, f"{qa['id']} claims a current check without a repo path"
        for reference in paths:
            relative = str(reference).split(":", 1)[0]
            assert (ROOT / relative).is_file(), (
                f"{qa['id']} claims missing current check path {reference!r}"
            )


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


# ---------------------------------------------------------------------------
# 手寫敘述文件裡的數字，釘住 SSOT／程式碼的量測值。
#
# 生成物（README、CAPABILITY_MAP、demos/README）由 --check 防漂移；docs/ 的
# 手寫敘述不在那道防線內，而且真的漂移過：route 從 41 變 42 時，三份文件
# 與 capabilities.yaml 的 counts 都沒跟上。這一節讓下一次成長（新 route、
# 新 demo、新 shipped NFR）直接紅在指出該改哪一行的測試上。
# 新增一個手寫的數字宣稱時，在這裡補一條對應的釘。


def _doc_numbers(path: str, pattern: str) -> list[int]:
    text = (ROOT / path).read_text(encoding="utf-8")
    found = [int(value) for value in re.findall(pattern, text, flags=re.MULTILINE)]
    assert found, f"{path} 找不到 {pattern!r}；宣稱句被改寫時請同步更新這條釘"
    return found


def test_route_count_claims_in_prose_docs_match_the_service_table():
    from tisl.service import ROUTE_COUNT

    claims = {
        "docs/IMPLEMENTATION_ROADMAP.md": [r"(\d+) table-driven routes"],
        "docs/PRE_HARDWARE_READINESS.md": [r"All (\d+) routes declare"],
        "docs/CONTROL_STACK.html": [
            r"(\d+)-route headless",
            r"(\d+) 個 route 都宣告",
            r"全部 (\d+) routes",
        ],
    }
    for path, patterns in claims.items():
        for pattern in patterns:
            assert _doc_numbers(path, pattern) == [ROUTE_COUNT], (
                f"{path} 的 route 數與 len(service.ROUTES) 不符"
            )


def test_capabilities_route_counts_match_the_service_table(caps):
    """counts 欄位附了 count_command 不代表有人重跑過；這裡代跑。"""

    from tisl.service import ROUTE_COUNT

    by_id = {cap["id"]: cap for cap in caps["capabilities"]}
    assert by_id["service.http_api"]["counts"]["application_routes"] == ROUTE_COUNT
    assert by_id["service.api_contract"]["counts"]["routes"] == ROUTE_COUNT


def test_demo_catalog_narrative_matches_the_demo_ssot(demos):
    entries = demos["demos"]
    assert _doc_numbers("docs/DEMO_CATALOG.md", r"^(\d+) 個展示案例") == [len(entries)]
    assert _doc_numbers("docs/DEMO_CATALOG.md", r"\*\*(\d+) 人天\*\*") == [
        sum(demo["effort_days"] for demo in entries)
    ]
    text = (ROOT / "docs/DEMO_CATALOG.md").read_text(encoding="utf-8")
    for demo in entries:
        number = demo["id"].removeprefix("D")
        assert re.search(rf"\| {demo['id']} \||## Demo {number} ", text), (
            f"{demo['id']} 沒有出現在 DEMO_CATALOG.md（摘要表或完整規格擇一）"
        )


def test_quality_attributes_narrative_matches_the_ssot(qas):
    text = (ROOT / "docs/QUALITY_ATTRIBUTES.md").read_text(encoding="utf-8")
    match = re.search(
        r"(\d+) 項中 (\d+) 項為 `shipped/current`，(\d+) 項仍是 `planned`", text
    )
    assert match, "QUALITY_ATTRIBUTES.md 的 current-status 句被改寫；請同步更新這條釘"
    total, shipped, planned = (int(value) for value in match.groups())
    entries = qas["quality_attributes"]
    assert total == len(entries)
    assert shipped == sum(qa["implementation_status"] == "shipped" for qa in entries)
    assert planned == sum(qa["implementation_status"] == "planned" for qa in entries)
