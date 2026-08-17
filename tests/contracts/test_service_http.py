"""HTTP / SSE 邊界的真實測試——實際起一個 server，不是 mock。

刻意用真的 socket：SSE 的行為（串流、事件邊界、連線關閉）在 mock 底下
測不出來，而那正是最容易寫壞的部分。
"""

import json
import threading
import time
import urllib.error
import urllib.request
from contextlib import closing

import pytest

from tisl.contracts import RunConfig, ScanAxis
from tisl.contracts.plugin import (
    EXECUTION_ADAPTER_ENTRY_POINT_GROUP,
    PLUGIN_CATALOG_PATH,
    PLUGIN_CATALOG_SCHEMA,
    PluginContractError,
)
from tisl.service import (
    API_PREFIX,
    API_ROUTE_COUNT,
    ROUTE_COUNT,
    ROUTES,
    RunManager,
    SqliteControlStore,
    make_server,
)
from tisl.service import run_execution, runs as run_service
from tisl.service.app import Handler
from tisl.public_errors import GENERIC_INTERNAL_ERROR_MESSAGE


@pytest.fixture()
def server():
    manager = RunManager(source_commit="0" * 40)
    httpd = make_server(manager, host="127.0.0.1", port=0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        yield base, manager
    finally:
        httpd.shutdown()
        httpd.server_close()


def _get(base: str, path: str):
    with urllib.request.urlopen(base + path, timeout=5) as r:
        return r.status, json.loads(r.read())


def _post(base: str, path: str, payload: dict | None = None):
    data = json.dumps(payload or {}).encode()
    req = urllib.request.Request(base + path, data=data, method="POST",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=5) as r:
        return r.status, json.loads(r.read())


BODY = {
    "profile_id": "rabi_time_scan", "adapter": "sim", "label": "http",
    "shots": 50, "seed": 7, "analysis": "rabi",
    "axes": [{"block": "raman", "param": "time", "start": 0, "stop": 12, "points": 8}],
}


# --- 契約本身 ----------------------------------------------------------------

def test_the_api_documents_itself_from_the_same_table_the_router_uses(server):
    """文件與路由器如果是兩份資料，它們就會漂移。這裡它們是同一份。"""
    base, _ = server
    status, payload = _get(base, API_PREFIX)
    assert status == 200
    assert payload["api_version"] == "v1"
    assert {r["path"] for r in payload["routes"]} == {r.path for r in ROUTES}
    assert payload["route_count"] == ROUTE_COUNT == len(ROUTES)
    assert payload["schemas"]["device_call"]["kwargs"].startswith("optional JSON object")
    assert set(payload["schemas"]["run_request"]["registered_analyses"]) >= {
        "rabi", "ramsey", "lorentzian", "exponential_decay",
    }
    assert payload["schemas"]["optimization_request"]["passes"] == [
        "normalize_rotations", "fold_adjacent_rotations"
    ]
    assert payload["schemas"]["control_optimization_request"]["registered_optimizers"] == [
        "rabi_pi_pulse", "ms_phase_robustness"
    ]
    assert payload["schemas"]["sequence_request"]["registered_blocks"] == [
        "precooling", "doppler_cooling", "initialization", "gate_operation", "detection"
    ]
    assert payload["schemas"]["automation_request"]["registered_profiles"] == [
        "segmented-awg-reference"
    ]
    assert payload["schemas"]["autocalibration_preview"]["registered_recipes"] == [
        "detection_freq", "doppler_freq", "qubit_freq", "rabi_pi_time", "ms_sideband_freq", "ms_detuning",
    ]


def test_the_route_count_is_measured_not_declared():
    """在這次重構之前，ROUTE_COUNT 是一個手寫的 9，由一個斷言 == 9 的測試
    「保護」——那只證明兩個手寫的 9 相等。現在它是 len(ROUTES)。
    """
    from tisl.service import api

    assert api.ROUTE_COUNT == len(api.ROUTES)
    assert api.API_ROUTE_COUNT == sum(1 for r in api.ROUTES if r.path.startswith(API_PREFIX))
    assert API_ROUTE_COUNT == ROUTE_COUNT, "PyQt frontend routes must not be mounted in the API"


def test_every_route_carries_a_summary():
    """沒有說明的路由等於沒有文件的路由。這條規則由型別強制，這裡只是確認。"""
    assert all(route.summary.strip() for route in ROUTES)


def test_health_reports_the_measured_route_count(server):
    base, _ = server
    status, payload = _get(base, f"{API_PREFIX}/health")
    assert status == 200 and payload["status"] == "ok"
    assert payload["routes"] == ROUTE_COUNT


def test_unexpected_http_500_does_not_disclose_exception_details(server, monkeypatch):
    base, _ = server
    probe_value = "synthetic-" + "redaction-probe"
    probe_host = "private" + ".invalid"
    probe_path = "/" + "private/service.sock"
    diagnostic = (
        "to" + "ken=" + probe_value
        + " endpoint=https://" + probe_host
        + " path=" + probe_path
    )

    def fail_health(_self, _params, _payload):
        # This type is safe for expected admission rejections, but a generic
        # HTTP 500 must never expose its deployment-specific message.
        raise PluginContractError(diagnostic)

    monkeypatch.setattr(Handler, "_h_health", fail_health)
    with pytest.raises(urllib.error.HTTPError) as exc:
        _get(base, f"{API_PREFIX}/health")
    with closing(exc.value) as response:
        assert response.code == 500
        raw = response.read().decode()
    assert json.loads(raw) == {"error": GENERIC_INTERNAL_ERROR_MESSAGE}
    assert probe_value not in raw
    assert probe_host not in raw
    assert probe_path not in raw


def test_a_wrong_method_is_405_not_404(server):
    """「路徑不存在」與「方法不對」是兩件事；混成 404 會讓前端猜不到要修什麼。"""
    base, _ = server
    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(base, f"{API_PREFIX}/lanes", {})
    with closing(exc.value) as response:
        assert response.code == 405
        assert "GET" in response.headers.get("Allow", "")


def test_an_unknown_path_points_at_the_descriptor(server):
    base, _ = server
    with pytest.raises(urllib.error.HTTPError) as exc:
        _get(base, f"{API_PREFIX}/nope")
    with closing(exc.value) as response:
        assert response.code == 404
        assert API_PREFIX in json.loads(response.read())["hint"]


def test_a_run_id_does_not_swallow_the_stream_suffix(server):
    """/runs/{id} 與 /runs/{id}/stream 的優先序。搞錯的症狀是串流端點回 JSON 404。"""
    from tisl.service import match

    route, params = match("GET", f"{API_PREFIX}/runs/abc/stream")
    assert route.handler == "stream_run" and params == {"run_id": "abc"}
    route, params = match("GET", f"{API_PREFIX}/runs/abc")
    assert route.handler == "get_run" and params == {"run_id": "abc"}


# --- 唯讀查詢 ----------------------------------------------------------------

def test_lanes_expose_their_claim_ceiling(server):
    base, _ = server
    _, payload = _get(base, f"{API_PREFIX}/lanes")
    by_id = {d["backend_id"]: d for d in payload}
    assert by_id["sim"]["max_claim_level"] == "software_simulated"
    assert by_id["sim"]["accepted_program_kinds"] == ["none"]
    assert by_id["artiq_program"]["accepted_program_kinds"] == ["qasm"]
    assert by_id["artiq_sim"]["min_dimensions"] == 1
    assert by_id["artiq_sim"]["max_dimensions"] == 1
    assert by_id["artiq_sim"]["supports_explicit_axes"] is False
    assert by_id["sim"]["synthetic"] is True


def test_lanes_expose_their_own_blind_spots(server):
    """能力上限相同的兩條 lane 可以有不同的盲點；前端要看得到。"""
    base, _ = server
    _, payload = _get(base, f"{API_PREFIX}/lanes")
    by_id = {d["backend_id"]: d for d in payload}
    assert by_id["artiq_sim"]["extra_limits"], "clean-room compatibility lane 必須宣告自身限制"
    assert by_id["sim"]["extra_limits"] == []


def test_versioned_plugin_catalog_is_json_safe_and_data_only(server):
    base, _ = server
    status, payload = _get(base, PLUGIN_CATALOG_PATH)

    assert status == 200
    assert payload["schema_version"] == PLUGIN_CATALOG_SCHEMA
    assert payload["contract_version"] == "v1"
    assert payload["entry_point_group"] == EXECUTION_ADAPTER_ENTRY_POINT_GROUP
    by_id = {plugin["plugin_id"]: plugin for plugin in payload["plugins"]}
    assert set(by_id) >= {"sim", "artiq_sim"}
    assert by_id["sim"]["plugin_kind"] == "execution_adapter"
    assert by_id["sim"]["implementation_version"]
    assert by_id["sim"]["config_schema"] == {
        "parameters": [], "additional_properties": False,
    }
    assert by_id["sim"]["capabilities"]["max_claim_level"] == "software_simulated"
    assert by_id["sim"]["limits"] == {}
    assert "make" not in by_id["sim"]
    json.dumps(payload, allow_nan=False)


def test_profiles_are_listed_with_their_content_hash(server):
    base, _ = server
    _, payload = _get(base, f"{API_PREFIX}/profiles")
    by_id = {p["device_id"]: p for p in payload}
    assert {"magic-reference", "raman-reference"} <= set(by_id)
    assert len(by_id["magic-reference"]["sha256"]) == 64
    assert by_id["magic-reference"]["laser_free_scope"] == "gates"
    assert by_id["magic-reference"]["notes"], "profile 必須帶著它的出處與限制"
    assert by_id["software-reference-8q"]["n_qubits"] == 8
    assert any(
        "synthetic extrapolation" in note
        for note in by_id["software-reference-8q"]["notes"]
    )

    _, eight_qubit = _get(base, f"{API_PREFIX}/profiles/software-reference-8q")
    assert len(eight_qubit["profile"]["qubits"]) == 8
    assert eight_qubit["profile"]["device_id"] == "software-reference-8q"


def test_one_profile_returns_its_full_document(server):
    base, _ = server
    _, payload = _get(base, f"{API_PREFIX}/profiles/raman-reference")
    assert payload["profile"]["device_id"] == "raman-reference"
    assert payload["profile"]["qubits"]


def test_reference_devices_and_aliases_are_described_without_hardware_claims(server):
    base, _ = server
    _, payload = _get(base, f"{API_PREFIX}/devices")
    by_id = {device["device_id"]: device for device in payload["devices"]}
    assert {"core", "microwave0", "detector0"} <= set(by_id)
    assert payload["aliases"]["mw0"] == "microwave0"
    assert payload["simulated"] is True
    assert payload["reference"] is True
    assert payload["vendor_certified"] is False

    _, alias = _get(base, f"{API_PREFIX}/devices/mw0")
    assert alias["canonical_name"] == "microwave0"
    assert alias["alias_chain"] == ["mw0"]
    assert {method["name"] for method in alias["spec"]["methods"]} == {
        "set_frequency", "set_amplitude", "set_phase", "output", "pulse", "status"
    }


def test_device_calls_are_typed_allowlisted_and_deterministic(server):
    base, _ = server
    path = f"{API_PREFIX}/devices/mw0/calls"
    _, amplitude = _post(base, f"{path}/set_amplitude", {"kwargs": {"value": 0.5}})
    assert amplitude["value"] == {"amplitude": 0.5}
    _, pulse = _post(base, f"{path}/pulse", {"kwargs": {"duration_us": 10}})
    assert pulse["value"]["clock_us"] == 10.0

    detector = f"{API_PREFIX}/devices/detector0/calls/sample"
    _, first = _post(base, detector, {"kwargs": {"shots": 20, "seed": 7}})
    _, second = _post(base, detector, {"kwargs": {"shots": 20, "seed": 7}})
    assert first == second
    assert sum(first["value"]["counts"].values()) == 20

    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(base, f"{path}/hidden_reset", {})
    with closing(exc.value) as response:
        assert response.code == 400
        assert "does not declare" in json.loads(response.read())["error"]


def test_device_calls_reject_unknown_devices_and_non_object_kwargs(server):
    base, _ = server
    with pytest.raises(urllib.error.HTTPError) as exc:
        _get(base, f"{API_PREFIX}/devices/not-registered")
    with closing(exc.value) as response:
        assert response.code == 404
    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(base, f"{API_PREFIX}/devices/core/calls/reset", {"kwargs": []})
    with closing(exc.value) as response:
        assert response.code == 400


def test_device_methods_are_exposed_as_typed_automation_blocks(server):
    base, _ = server
    status, payload = _get(base, f"{API_PREFIX}/automation/blocks")
    assert status == 200
    by_id = {item["block_id"]: item for item in payload}
    assert "device:microwave0.set_frequency" in by_id
    assert "device:dc_supply0.safe_state" in by_id
    assert "device:awg0.configure_segments" in by_id
    segment_parameter = by_id["device:awg0.configure_segments"]["parameters"][0]
    assert {
        "name": segment_parameter["name"],
        "kind": segment_parameter["kind"],
        "required": segment_parameter["required"],
    } == {"name": "segments", "kind": "json", "required": True}
    assert segment_parameter["schema"]["max_items"] == 32


def test_automation_profile_compiles_without_io_and_executes_with_safe_final_state(server):
    base, _ = server
    _, profiles = _get(base, f"{API_PREFIX}/automation/profiles")
    assert [item["profile_id"] for item in profiles] == ["segmented-awg-reference"]
    assert len(profiles[0]["sha256"]) == 64

    _, before = _post(base, f"{API_PREFIX}/devices/awg0/calls/status", {})
    assert before["value"]["configured"] is False
    status, compiled = _post(base, f"{API_PREFIX}/automation/plans/compile", {
        "profile_id": "segmented-awg-reference",
        "parameters": {"dc_bias_v": 0.75},
    })
    assert status == 200 and compiled["executed"] is False
    assert compiled["plan"]["resources"] == ["awg0", "dc_supply0", "microwave0"]
    assert len(compiled["plan"]["plan_sha256"]) == 64
    _, after_compile = _post(base, f"{API_PREFIX}/devices/awg0/calls/status", {})
    assert after_compile["value"]["configured"] is False

    _, executed = _post(base, f"{API_PREFIX}/automation/plans/execute", {
        "profile_id": "segmented-awg-reference",
        "parameters": {"dc_bias_v": 0.75},
        "plan_sha256": compiled["plan"]["plan_sha256"],
    })
    assert executed["status"] == "completed"
    assert executed["synthetic"] is True
    assert len(executed["trace"]) == 13
    assert executed["does_not_prove"]
    _, dc = _post(base, f"{API_PREFIX}/devices/dc_supply0/calls/measure", {
        "kwargs": {"channel": 0},
    })
    _, rf = _post(base, f"{API_PREFIX}/devices/microwave0/calls/status", {})
    _, awg = _post(base, f"{API_PREFIX}/devices/awg0/calls/status", {})
    assert dc["value"]["output_enabled"] is False
    assert dc["value"]["set_voltage_v"] == 0.0
    assert rf["value"]["output_enabled"] is False
    assert awg["value"]["armed"] is False


@pytest.mark.parametrize("body", [
    {},
    {"profile_id": "unknown"},
    {"profile_id": "segmented-awg-reference", "parameters": {"dc_bias_v": 99.0}},
    {"profile_id": "segmented-awg-reference", "dry_run": "true"},
])
def test_invalid_automation_requests_fail_closed(server, body):
    base, _ = server
    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(base, f"{API_PREFIX}/automation/plans/execute", body)
    with closing(exc.value) as response:
        assert response.code in (400, 404)


def test_execute_rejects_a_profile_changed_after_compile(
    server, tmp_path, monkeypatch,
):
    base, _ = server
    profile_path = tmp_path / "toctou-profile.json"

    def profile(amplitude: float) -> dict:
        return {
            "schema_version": "tisl.automation-profile/v1",
            "profile_id": "toctou-profile",
            "label": "TOCTOU profile",
            "description": "Prove execution is bound to the preflighted content hash.",
            "parameters": [],
            "steps": [{
                "instance_id": "set_amplitude",
                "block_id": "device:microwave0.set_amplitude",
                "phase": "run",
                "arguments": {"value": amplitude},
                "timeout_s": 1.0,
                "compensation": {
                    "block_id": "device:microwave0.output",
                    "arguments": {"enabled": False},
                },
            }],
            "notes": ["test-only external profile"],
        }

    monkeypatch.setenv("TISL_AUTOMATION_PROFILE_DIR", str(tmp_path))
    profile_path.write_text(json.dumps(profile(0.2)), encoding="utf-8")
    _, compiled = _post(base, f"{API_PREFIX}/automation/plans/compile", {
        "profile_id": "toctou-profile", "parameters": {},
    })
    profile_path.write_text(json.dumps(profile(0.9)), encoding="utf-8")
    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(base, f"{API_PREFIX}/automation/plans/execute", {
            "profile_id": "toctou-profile",
            "parameters": {},
            "plan_sha256": compiled["plan"]["plan_sha256"],
        })
    with closing(exc.value) as response:
        assert response.code == 409
        assert "stale" in json.loads(response.read())["error"]
    _, status = _post(base, f"{API_PREFIX}/devices/microwave0/calls/status", {})
    assert status["value"]["amplitude"] == 0.0


def test_saved_scans_are_listed(server):
    base, _ = server
    _, payload = _get(base, f"{API_PREFIX}/scans")
    by_id = {s["id"]: s for s in payload}
    assert "01_rabi_time_sim" in by_id
    assert by_id["01_rabi_time_sim"]["axes"], "一個沒有軸的掃描設定不是掃描設定"


def test_one_saved_scan_is_shaped_like_a_run_body(server):
    base, _ = server
    _, scan = _get(base, f"{API_PREFIX}/scans/03_magic_single_qubit_rabi")
    assert scan["adapter"] == "artiq_program"
    assert scan["qasm"] and scan["profile"]
    assert scan["axes"][0]["block"] == "op:0"


def test_an_unknown_scan_is_404(server):
    base, _ = server
    with pytest.raises(urllib.error.HTTPError) as exc:
        _get(base, f"{API_PREFIX}/scans/nope")
    with closing(exc.value) as response:
        assert response.code == 404


def test_there_are_no_write_endpoints_for_scans_or_profiles():
    """這個服務沒有認證。在補上之前，它不該有任何匿名可寫的端點。"""
    writable = [r.path for r in ROUTES
                if r.method == "POST" and ("/scans" in r.path or "/profiles" in r.path)]
    assert writable == []


def test_an_unknown_profile_is_404_and_lists_what_exists(server):
    base, _ = server
    with pytest.raises(urllib.error.HTTPError) as exc:
        _get(base, f"{API_PREFIX}/profiles/not-a-machine")
    with closing(exc.value) as response:
        assert response.code == 404
        assert "available" in json.loads(response.read())["error"]


def test_autocalibration_catalog_and_dependency_plan_are_explicit(server):
    base, _ = server
    _, recipes = _get(base, f"{API_PREFIX}/autocalibration/recipes")
    # Recipes are the projection of the bundled declarative graph: every node that
    # submits a run and produces a parameter, in dependency order.
    assert [item["recipe_id"] for item in recipes] == [
        "detection_freq", "doppler_freq", "qubit_freq", "rabi_pi_time", "ms_sideband_freq", "ms_detuning",
    ]
    rabi = next(item for item in recipes if item["recipe_id"] == "rabi_pi_time")
    assert rabi["fit_field"] == "t_pi" and rabi["scope"] == "per_qubit" and rabi["target_key"] == "qubit:{q}.t_pi_us"
    assert {item["graph_sha256"] for item in recipes} == {recipes[0]["graph_sha256"]}
    _, graph = _get(base, f"{API_PREFIX}/autocalibration/graph")
    assert graph["graph_id"] == "reference" and graph["graph_sha256"] == recipes[0]["graph_sha256"]
    # With no states supplied the dependency preview reports every node missing, in order.
    assert graph["recalibration_plan"] == [node["key"] for node in graph["nodes"]]
    assert graph["nodes"][0]["key"] == "detection_freq"
    assert graph["nodes"][1]["dependencies"] == ["detection_freq"]
    assert graph["nodes"][1]["stale_reasons"] == ["missing"]  # a missing node reports only that


def test_autocalibration_preview_uses_server_run_and_writeback_is_rejected(server):
    base, _ = server
    _, submitted = _post(base, f"{API_PREFIX}/runs", BODY)
    run_id = submitted["run_id"]
    for _ in range(100):
        _, run = _get(base, f"{API_PREFIX}/runs/{run_id}")
        if run["done"]:
            break
        time.sleep(0.05)
    else:
        pytest.fail("run did not finish in time")

    _, candidate = _post(base, f"{API_PREFIX}/autocalibration/previews", {
        "recipe_id": "rabi_pi_time",
        "run_id": run_id,
        "fit": {"value": 999999.0, "r_squared": 1.0},
    })
    assert candidate["value"] == pytest.approx(run["fit"]["t_pi"])
    assert candidate["provenance"]["data_source"] == "software_sim"
    assert candidate["commit_eligible"] is False
    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(base, f"{API_PREFIX}/autocalibration/commits", {
            "candidate": candidate,
            "data_source": "real",
        })
    with closing(exc.value) as response:
        assert response.code == 409
        assert "request payloads cannot grant" in json.loads(response.read())["error"]


# --- 編譯（不執行）-----------------------------------------------------------

QASM = "qubit[2] q;\nrx(pi) q[0];\ncx q[0], q[1];\nmeasure q[0];\nmeasure q[1];\n"
OPTIMIZABLE_QASM = (
    "qubit[2] q;\nrx(pi/4) q[0];\nrx(-pi/4) q[0];\n"
    "measure q[0];\nmeasure q[1];\n"
)


def test_optimization_returns_before_after_trace_and_ideal_fidelity(server):
    base, _ = server
    status, payload = _post(base, f"{API_PREFIX}/optimizations", {
        "qasm": OPTIMIZABLE_QASM,
        "profile": "magic-reference",
        "passes": ["normalize_rotations", "fold_adjacent_rotations"],
        "seed": 17,
    })
    assert status == 200
    assert payload["before"]["operations"] > payload["after"]["operations"]
    assert payload["before"]["pulses"] > payload["after"]["pulses"]
    assert payload["before"]["duration_us"] > payload["after"]["duration_us"]
    assert [entry["pass_id"] for entry in payload["trace"]] == [
        "normalize_rotations", "fold_adjacent_rotations"
    ]
    assert payload["fidelity"] == pytest.approx(1.0, abs=1e-12)
    assert payload["simulation_model"] == "ideal_statevector"
    assert any("hardware fidelity" in limit for limit in payload["does_not_prove"])


@pytest.mark.parametrize("body", [
    {"qasm": OPTIMIZABLE_QASM, "profile": "magic-reference", "passes": ["unknown"]},
    {"qasm": "not qasm", "profile": "magic-reference"},
    {"qasm": OPTIMIZABLE_QASM, "profile": "magic-reference", "seed": -1},
])
def test_invalid_optimization_requests_fail_closed(server, body):
    base, _ = server
    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(base, f"{API_PREFIX}/optimizations", body)
    with closing(exc.value) as response:
        assert response.code == 400


def test_control_optimizer_catalog_exposes_input_schemas(server):
    base, _ = server
    status, payload = _get(base, f"{API_PREFIX}/control-optimizers")
    assert status == 200
    assert [item["optimizer_id"] for item in payload] == [
        "rabi_pi_pulse", "ms_phase_robustness",
    ]
    assert all(item["parameters"] for item in payload)


@pytest.mark.parametrize("optimizer_id,profile,parameters,direction", [
    ("rabi_pi_pulse", "magic-reference", {}, "maximize"),
    ("ms_phase_robustness", "raman-reference", {"segments": 4}, "minimize"),
])
def test_control_optimization_returns_trace_curves_and_claim_limits(
    server, optimizer_id, profile, parameters, direction,
):
    base, manager = server
    status, payload = _post(base, f"{API_PREFIX}/control-optimizations", {
        "optimizer_id": optimizer_id,
        "profile": profile,
        "parameters": parameters,
    })
    assert status == 200
    assert payload["optimizer_id"] == optimizer_id
    assert payload["objective"]["direction"] == direction
    assert payload["objective"]["improvement"] > 0.0
    assert payload["trace"]
    assert set(payload["curves"]) == {"initial", "optimized"}
    assert payload["does_not_prove"]
    assert manager.list_runs() == [], "host-side optimization must execute no run"


@pytest.mark.parametrize("body", [
    {},
    {"optimizer_id": "unknown", "profile": "magic-reference"},
    {"optimizer_id": "rabi_pi_pulse", "profile": "magic-reference",
     "parameters": {"detuning_span_khz": float("nan")}},
    {"optimizer_id": "ms_phase_robustness", "profile": "magic-reference"},
])
def test_invalid_control_optimization_requests_are_400(server, body):
    base, _ = server
    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(base, f"{API_PREFIX}/control-optimizations", body)
    with closing(exc.value) as response:
        assert response.code == 400


def test_ms_backend_rejects_a_microwave_profile_even_with_raman_globals(server):
    from tisl.compiler.profiles import magic_reference

    profile = magic_reference().to_dict()
    profile["globals"].update({
        "motional_mode_khz": 1000.0,
        "ms_detuning_khz": 5.0,
        "lamb_dicke_eta": 0.07,
    })
    base, _ = server
    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(base, f"{API_PREFIX}/control-optimizations", {
            "optimizer_id": "ms_phase_robustness",
            "profile": profile,
        })
    with closing(exc.value) as response:
        assert response.code == 400
        assert "incompatible with modality" in json.loads(response.read())["error"]


@pytest.mark.parametrize("global_name", ["motional_mode_khz", "ms_detuning_khz"])
def test_ms_non_finite_profile_globals_are_standard_json_400(server, global_name):
    from tisl.compiler.profiles import raman_reference

    profile = raman_reference().to_dict()
    profile["globals"][global_name] = float("nan")
    base, _ = server
    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(base, f"{API_PREFIX}/control-optimizations", {
            "optimizer_id": "ms_phase_robustness",
            "profile": profile,
        })
    with closing(exc.value) as response:
        assert response.code == 400
        raw = response.read()
    assert b"NaN" not in raw and b"Infinity" not in raw
    assert "finite" in json.loads(raw)["error"]


def test_compiling_returns_the_scannable_addresses(server):
    """掃描軸要指到編譯產物的位址，而那些位址編譯之前不存在。"""
    base, _ = server
    status, payload = _post(base, f"{API_PREFIX}/programs/compile",
                            {"qasm": QASM, "profile": "magic-reference"})
    assert status == 200
    assert payload["pulses"] > 0 and payload["duration_us"] > 0
    assert payload["addresses_total"] > 0
    assert any(a.startswith("gate:") for a in payload["addresses"])
    assert payload["notes"], "編譯產物必須帶著它不能證明什麼"


def test_compiling_exposes_abstract_and_primitive_circuit_layers(server):
    base, _ = server
    _, payload = _post(base, f"{API_PREFIX}/programs/compile",
                       {"qasm": QASM, "profile": "magic-reference"})
    abstract = payload["abstract_circuit"]
    primitive = payload["primitive_circuit"]

    assert abstract["representation"] == "abstract"
    assert [operation["kind"] for operation in abstract["operations"]] == [
        "rx", "cx", "measure", "measure",
    ]
    assert primitive["representation"] == "primitive"
    assert primitive["operation_count"] > abstract["operation_count"]
    assert {operation["kind"] for operation in primitive["operations"]} <= set(
        primitive["target_gate_set"]
    )
    assert len(primitive["kernel_event_table"]["gate_code"]) == primitive["operation_count"]


def test_compiling_returns_a_timing_table_the_ui_can_render(server):
    """時序表是這個介面的主體。它必須逐列附上自己的位址——

    否則表格上那一格與掃描軸指到的東西，只能靠使用者自己對照。
    """
    base, _ = server
    _, payload = _post(base, f"{API_PREFIX}/programs/compile",
                       {"qasm": QASM, "profile": "magic-reference"})
    assert len(payload["timing"]) == payload["pulses"]
    first = payload["timing"][0]
    assert first["address_prefix"] == "op:0"
    for field in ("origin_kind", "channel", "start_us", "duration_us", "freq_mhz",
                  "amplitude", "phase_turns", "pm_depth", "detuning_mhz"):
        assert field in first
    # 表格上每一格的位址都必須真的存在於可掃描位址空間裡
    for field in payload["sweepable_fields"]:
        assert f"op:0.{field}" in payload["addresses"]


def test_an_override_changes_the_preview_and_pushes_later_pulses_back(server):
    """預覽與執行走同一個 apply。預覽走另一條路徑，「我改的那格有沒有生效」
    就只能靠跑一次來確認。
    """
    base, _ = server
    _, plain = _post(base, f"{API_PREFIX}/programs/compile",
                     {"qasm": QASM, "profile": "magic-reference"})
    _, tweaked = _post(base, f"{API_PREFIX}/programs/compile",
                       {"qasm": QASM, "profile": "magic-reference",
                        "overrides": {"op:0.duration_us": 7.5}})
    assert tweaked["timing"][0]["duration_us"] == pytest.approx(7.5)
    assert tweaked["timing"][1]["start_us"] > plain["timing"][1]["start_us"]
    assert tweaked["duration_us"] > plain["duration_us"]


def test_a_bad_override_address_is_400(server):
    base, _ = server
    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(base, f"{API_PREFIX}/programs/compile",
              {"qasm": QASM, "profile": "magic-reference",
               "overrides": {"op:0.durationn_us": 1.0}})
    with closing(exc.value) as response:
        assert response.code == 400


def test_compiling_executes_nothing(server):
    base, manager = server
    _post(base, f"{API_PREFIX}/programs/compile", {"qasm": QASM, "profile": "magic-reference"})
    assert manager.list_runs() == []


SEQUENCE = {
    "qasm": QASM,
    "qubits": [0, 1],
    "blocks": [
        {"block_id": block_id, "instance_id": block_id, "enabled": True, "parameters": {}}
        for block_id in (
            "precooling", "doppler_cooling", "initialization", "gate_operation", "detection"
        )
    ],
}


def test_sequence_blocks_are_discovered_with_four_sweep_parameters(server):
    base, _ = server
    status, payload = _get(base, f"{API_PREFIX}/blocks")
    assert status == 200
    assert [item["block_id"] for item in payload] == [
        "precooling", "doppler_cooling", "initialization", "gate_operation", "detection"
    ]
    for item in payload:
        ids = {parameter["parameter_id"] for parameter in item["parameters"]}
        assert {"freq_mhz", "duration_us", "phase_turns", "amplitude"} <= ids


def test_sequence_compile_returns_block_timing_and_scan_addresses(server):
    base, manager = server
    status, payload = _post(base, f"{API_PREFIX}/sequences/compile", {
        "profile": "magic-reference", "sequence": SEQUENCE,
    })
    assert status == 200
    assert [item["instance_id"] for item in payload["blocks"]] == [
        "precooling", "doppler_cooling", "initialization", "gate_operation", "detection"
    ]
    assert "block:doppler_cooling.freq_mhz" in payload["addresses"]
    assert {row["block_id"] for row in payload["timing"]} == {
        "precooling", "doppler_cooling", "initialization", "gate_operation", "detection"
    }
    assert manager.list_runs() == [], "compile endpoint must execute nothing"


def test_sequence_override_uses_the_same_block_address_space(server):
    base, _ = server
    _, plain = _post(base, f"{API_PREFIX}/sequences/compile", {
        "profile": "magic-reference", "sequence": SEQUENCE,
    })
    _, changed = _post(base, f"{API_PREFIX}/sequences/compile", {
        "profile": "magic-reference",
        "sequence": SEQUENCE,
        "overrides": {"block:doppler_cooling.duration_us": 350.0},
    })
    before_gate = next(row for row in plain["timing"] if row["block_id"] == "gate_operation")
    after_gate = next(row for row in changed["timing"] if row["block_id"] == "gate_operation")
    assert after_gate["start_us"] == pytest.approx(before_gate["start_us"] + 150.0)


def test_unknown_sequence_block_is_a_client_error(server):
    base, _ = server
    broken = {**SEQUENCE, "blocks": [
        {"block_id": "not_registered", "instance_id": "not_registered"}
    ]}
    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(base, f"{API_PREFIX}/sequences/compile", {
            "profile": "magic-reference", "sequence": broken,
        })
    with closing(exc.value) as response:
        assert response.code == 400


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_sequence_compile_rejects_non_finite_block_parameters(server, value):
    base, _ = server
    broken = {**SEQUENCE, "blocks": [
        {
            **SEQUENCE["blocks"][0],
            "parameters": {"duration_us": value},
        },
        *SEQUENCE["blocks"][1:],
    ]}
    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(base, f"{API_PREFIX}/sequences/compile", {
            "profile": "magic-reference", "sequence": broken,
        })
    with closing(exc.value) as response:
        assert response.code == 400
        assert "finite" in json.loads(response.read())["error"]


def test_sequence_compile_rejects_string_enabled_and_out_of_range_qubits(server):
    base, _ = server
    string_enabled = {**SEQUENCE, "blocks": [
        {**SEQUENCE["blocks"][0], "enabled": "false"},
        *SEQUENCE["blocks"][1:],
    ]}
    for broken, expected in (
        (string_enabled, "JSON boolean"),
        ({**SEQUENCE, "qubits": [99]}, "exceed the QASM register"),
    ):
        with pytest.raises(urllib.error.HTTPError) as exc:
            _post(base, f"{API_PREFIX}/sequences/compile", {
                "profile": "magic-reference", "sequence": broken,
            })
        with closing(exc.value) as response:
            assert response.code == 400
            assert expected in json.loads(response.read())["error"]


def test_a_broken_circuit_is_400_with_the_line_number(server):
    base, _ = server
    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(base, f"{API_PREFIX}/programs/compile",
              {"qasm": "qubit[1] q;\ntoffoli q[0];\n", "profile": "magic-reference"})
    with closing(exc.value) as response:
        assert response.code == 400
        assert "line 2" in json.loads(response.read())["error"]


def test_compiling_without_a_circuit_is_400(server):
    base, _ = server
    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(base, f"{API_PREFIX}/programs/compile", {"profile": "magic-reference"})
    with closing(exc.value) as response:
        assert response.code == 400


# --- 執行 --------------------------------------------------------------------

def test_submit_then_poll_until_done(server):
    base, _ = server
    status, payload = _post(base, f"{API_PREFIX}/runs", BODY)
    assert status == 202
    run_id = payload["run_id"]

    for _ in range(100):
        _, info = _get(base, f"{API_PREFIX}/runs/{run_id}")
        if info["done"]:
            break
        time.sleep(0.05)
    else:
        pytest.fail("run did not finish in time")

    assert info["terminal_state"] == "completed"
    assert info["evidence"]["claim_level"] == "software_simulated"
    assert info["evidence"]["hardware_claim_eligible"] is False
    assert info["evidence"]["does_not_prove"]


def test_zero_axis_request_without_analysis_completes_as_snapshot(server):
    base, _ = server
    status, payload = _post(base, f"{API_PREFIX}/runs", {
        "profile_id": "one-shot-default",
        "adapter": "sim",
        "axes": [],
        "shots": 20,
        "seed": 7,
    })
    assert status == 202

    for _ in range(100):
        _, info = _get(base, f"{API_PREFIX}/runs/{payload['run_id']}")
        if info["done"]:
            break
        time.sleep(0.05)
    else:
        pytest.fail("zero-axis run did not finish in time")

    assert info["terminal_state"] == "completed"
    assert info["completed_points"] == info["total_points"] == 1
    assert set(info["fit"]) == {
        "max_probability",
        "mean_probability",
        "min_probability",
    }


def test_async_run_status_does_not_disclose_worker_exception_details(
    server, monkeypatch,
):
    base, _ = server
    probe_value = "synthetic-" + "redaction-probe"
    probe_host = "private" + ".invalid"
    probe_path = "/" + "private/device.map"
    diagnostic = (
        "to" + "ken=" + probe_value
        + " endpoint=https://" + probe_host
        + " path=" + probe_path
    )

    def fail_run(_self, _cfg, *, run_id):
        del run_id
        raise RuntimeError(diagnostic)

    monkeypatch.setattr(run_execution.Pipeline, "run", fail_run)
    status, submitted = _post(base, f"{API_PREFIX}/runs", BODY)
    assert status == 202

    for _ in range(100):
        _, info = _get(base, f"{API_PREFIX}/runs/{submitted['run_id']}")
        if info["done"]:
            break
        time.sleep(0.05)
    else:
        pytest.fail("run did not finish in time")

    public_status = json.dumps(info)
    assert info["error"] == GENERIC_INTERNAL_ERROR_MESSAGE
    assert probe_value not in public_status
    assert probe_host not in public_status
    assert probe_path not in public_status


def test_async_analyzer_exception_is_redacted_from_every_durable_run_sink(
    tmp_path, monkeypatch,
):
    probe_value = "synthetic-" + "redaction-probe"
    probe_host = "private" + ".invalid"
    probe_path = "/" + "private/analyzer.json"
    diagnostic = (
        "to" + "ken=" + probe_value
        + " endpoint=https://" + probe_host
        + " path=" + probe_path
    )

    def fail_analysis(_xs, _ys):
        raise RuntimeError(diagnostic)

    monkeypatch.setattr(run_service, "get_fitter", lambda _name: fail_analysis)
    store = SqliteControlStore(tmp_path / "analyzer-redaction.sqlite3")
    manager = RunManager(source_commit="0" * 40, store=store)
    httpd = make_server(manager, host="127.0.0.1", port=0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        status, submitted = _post(base, f"{API_PREFIX}/runs", BODY)
        assert status == 202
        for _ in range(100):
            _, public_status = _get(
                base, f"{API_PREFIX}/runs/{submitted['run_id']}",
            )
            if public_status["done"]:
                break
            time.sleep(0.05)
        else:
            pytest.fail("run did not finish in time")
        _, public_events = _get(
            base, f"{API_PREFIX}/runs/{submitted['run_id']}/events",
        )
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)

    durable = store.load_run_row(submitted["run_id"])
    assert durable is not None
    assert public_status["evidence"]["acceptance"]["reasons"] == [
        "Analysis failed unexpectedly."
    ]
    lifecycle = [
        event["payload"] for event in public_events
        if event["event_type"] == "lifecycle"
    ]
    assert lifecycle[-1]["detail"]["fault"]["user_message"] == (
        "Analysis failed unexpectedly."
    )
    all_sinks = json.dumps({
        "status": public_status,
        "list": manager.list_runs(),
        "durable": durable,
        "events": public_events,
    })
    assert probe_value not in all_sinks
    assert probe_host not in all_sinks
    assert probe_path not in all_sinks


def test_pre_start_resolver_exception_is_a_redacted_http_500(server):
    base, manager = server
    probe_value = "synthetic-" + "redaction-probe"
    probe_host = "private" + ".invalid"
    probe_path = "/" + "private/adapter.sock"
    diagnostic = (
        "to" + "ken=" + probe_value
        + " endpoint=https://" + probe_host
        + " path=" + probe_path
    )

    def fail_resolver(_adapter_id):
        raise RuntimeError(diagnostic)

    manager._adapter_resolver = fail_resolver
    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(base, f"{API_PREFIX}/runs", {**BODY, "adapter": "resolver-probe"})
    with closing(exc.value) as response:
        assert response.code == 500
        raw = response.read().decode()
    assert json.loads(raw) == {"error": GENERIC_INTERNAL_ERROR_MESSAGE}
    assert probe_value not in raw
    assert probe_host not in raw
    assert probe_path not in raw
    assert manager.list_runs() == []


def test_unknown_run_is_404(server):
    base, _ = server
    with pytest.raises(urllib.error.HTTPError) as exc:
        _get(base, f"{API_PREFIX}/runs/20260806-000000-nope-0000")
    with closing(exc.value) as response:
        assert response.code == 404


def test_invalid_config_is_rejected_with_400(server):
    base, _ = server
    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(base, f"{API_PREFIX}/runs", {**BODY, "shots": 0})
    with closing(exc.value) as response:
        assert response.code == 400


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_run_rejects_non_finite_axes_as_standard_json(server, value):
    base, manager = server
    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(base, f"{API_PREFIX}/runs", {
            **BODY,
            "axes": [{
                "block": "raman", "param": "time",
                "start": value, "stop": 12, "points": 8,
            }],
        })
    with closing(exc.value) as response:
        assert response.code == 400
        raw = response.read()
    json.loads(
        raw,
        parse_constant=lambda constant: pytest.fail(
            f"response contained bare non-standard constant {constant}"
        ),
    )
    assert manager.list_runs() == []


@pytest.mark.parametrize(
    "change",
    [
        {"shots": "10"},
        {"axes": [{
            "block": "raman", "param": "time",
            "start": "0", "stop": 12, "points": 8,
        }]},
        {"axes": [{
            "block": "raman", "param": "time",
            "start": 0, "stop": 12, "points": True,
        }]},
    ],
)
def test_run_request_does_not_coerce_wrong_json_types(server, change):
    base, manager = server
    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(base, f"{API_PREFIX}/runs", {**BODY, **change})
    with closing(exc.value) as response:
        assert response.code == 400
    assert manager.list_runs() == []


@pytest.mark.parametrize(
    "change",
    [
        {"profile_id": 3},
        {"adapter": 3},
        {"analysis": 3},
        {"label": 7},
        {"extras": [["point_delay_s", 0.01]]},
        {"extras": {"nested": {"overflow": float("inf")}}},
    ],
)
def test_run_request_rejects_malformed_identity_and_extras_without_side_effects(
    server, change,
):
    base, manager = server
    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(base, f"{API_PREFIX}/runs", {**BODY, **change})
    with closing(exc.value) as response:
        assert response.code == 400
    assert manager.list_runs() == []


def test_standard_json_overflow_inside_extras_is_rejected_without_a_run(server):
    base, manager = server
    raw = json.dumps({**BODY, "extras": {"overflow": 0}}).replace(
        '"overflow": 0', '"overflow": 1e400',
    ).encode()
    request = urllib.request.Request(
        base + f"{API_PREFIX}/runs", data=raw, method="POST",
        headers={"Content-Type": "application/json"},
    )

    with pytest.raises(urllib.error.HTTPError) as exc:
        urllib.request.urlopen(request, timeout=5)
    with closing(exc.value) as response:
        assert response.code == 400
    assert manager.list_runs() == []


def test_run_rejects_exponential_joint_readout_before_starting_a_worker(server):
    base, manager = server
    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(base, f"{API_PREFIX}/runs", {
            **BODY,
            "qubits": list(range(30)),
            "axes": [{
                "block": "raman", "param": "time",
                "start": 0, "stop": 0, "points": 1,
            }],
        })
    with closing(exc.value) as response:
        assert response.code == 400
    assert manager.list_runs() == []


def test_terminate_unknown_run_is_404(server):
    base, _ = server
    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(base, f"{API_PREFIX}/runs/20260806-000000-nope-0000/terminate")
    with closing(exc.value) as response:
        assert response.code == 404


def test_sse_stream_carries_run_id_on_every_event(server):
    """這是 Demo 1 的核心驗收：每個事件都帶身分。"""
    base, _ = server
    _, payload = _post(base, f"{API_PREFIX}/runs", {**BODY, "axes": [
        {"block": "raman", "param": "time", "start": 0, "stop": 12, "points": 20}]})
    run_id = payload["run_id"]

    events = []
    with urllib.request.urlopen(f"{base}{API_PREFIX}/runs/{run_id}/stream", timeout=10) as resp:
        buf = ""
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            chunk = resp.readline().decode()
            if not chunk:
                break
            buf += chunk
            if chunk == "\n" and "data:" in buf:
                for line in buf.splitlines():
                    if line.startswith("data:"):
                        events.append(json.loads(line[5:].strip()))
                buf = ""
                if events and events[-1].get("type") == "terminal":
                    break

    assert events, "no SSE events received"
    assert all(e["run_id"] == run_id for e in events), "每個事件都必須帶正確的 run_id"
    point = next(e for e in events if e["type"] == "point")
    assert point["readout_qubits"] == [0]
    histogram = point["per_qubit"][0]["histogram"]
    assert histogram["0"] + histogram["1"] == 50
    assert point["per_qubit"][0]["probability"] == point["per_qubit"][0]["bright_count"] / 50
    photon_histogram = point["per_qubit"][0]["photon_histogram"]
    assert sum(photon_histogram.values()) == 50
    assert point["photon_count_threshold"] == 6
    assert point["per_qubit"][0]["mean_count"] == pytest.approx(
        sum(int(photon_count) * frequency
            for photon_count, frequency in photon_histogram.items()) / 50
    )
    assert events[-1]["type"] == "terminal"


@pytest.mark.parametrize(
    ("run_id", "expected_status", "expected_error"),
    [
        ("20260808-000000-missing-dead", 404, "unknown run"),
        ("not-a-run-id", 400, "malformed run id"),
    ],
)
def test_run_sse_rejects_unknown_or_malformed_identity_before_stream_headers(
    server, run_id, expected_status, expected_error,
):
    base, _ = server
    with pytest.raises(urllib.error.HTTPError) as exc:
        urllib.request.urlopen(
            f"{base}{API_PREFIX}/runs/{run_id}/stream", timeout=5,
        )
    with closing(exc.value) as response:
        assert response.code == expected_status
        assert not response.headers.get("Content-Type", "").startswith(
            "text/event-stream"
        )
        assert expected_error in json.loads(response.read())["error"]


def test_recovered_run_requires_durable_events_instead_of_phantom_live_stream(
    tmp_path,
):
    store = SqliteControlStore(tmp_path / "control.sqlite3")
    original = RunManager(source_commit="before-restart", store=store)
    config = RunConfig(
        profile_id="rabi_time_scan",
        adapter="sim",
        axes=(ScanAxis("raman", "time", 0.0, 1.0, 2),),
        shots=10,
        seed=7,
        analysis="rabi",
        label="recovered-sse",
    )
    handle = original.submit(config, now="20260808-000000", blocking=True)
    assert handle.durable_finalized is True

    recovered = RunManager(source_commit="after-restart", store=store)
    assert recovered.get(str(handle.run_id)) is not None
    assert recovered.broker.view(handle.run_id) is None
    httpd = make_server(recovered, host="127.0.0.1", port=0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(
                f"{base}{API_PREFIX}/runs/{handle.run_id}/stream", timeout=5,
            )
        with closing(exc.value) as response:
            assert response.code == 409
            body = json.loads(response.read())
        assert "durable events endpoint" in body["error"]
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def test_cancellation_produces_a_partial_run(server):
    base, manager = server
    # 每點 10 ms 的模擬採集耗時：讓「執行中」是一段真實存在的時間，
    # 否則這個測試會退化成一場賽跑（而賽跑的測試遲早會 flaky）。
    big = {**BODY, "shots": 20,
           "axes": [{"block": "raman", "param": "time", "start": 0, "stop": 12, "points": 60}],
           "extras": {"point_delay_s": 0.01}}
    _, payload = _post(base, f"{API_PREFIX}/runs", big)
    run_id = payload["run_id"]

    for _ in range(200):
        view = manager.broker.view(run_id)
        if view and view.points:
            break
        time.sleep(0.01)
    status, body = _post(base, f"{API_PREFIX}/runs/{run_id}/terminate")
    assert status == 200 and body["cancelled"] is True

    for _ in range(200):
        _, info = _get(base, f"{API_PREFIX}/runs/{run_id}")
        if info["done"]:
            break
        time.sleep(0.05)
    assert info["terminal_state"] == "interrupted"
    assert info["is_partial"] is True


# --- API-only backend ---------------------------------------------------------

def test_browser_frontend_routes_are_not_exposed_by_the_api_only_service(server):
    base, _ = server
    for attempt in ("/", "/ui/app.js", "/ui/app.css"):
        with pytest.raises(urllib.error.HTTPError) as exc:
            _get(base, attempt)
        with closing(exc.value) as response:
            assert response.code == 404
            payload = json.loads(response.read())
        assert payload["error"] == "no such route"
