"""Static and API tests for the enhanced profile picker, group management, and mode-aware launch params."""

import json
from pathlib import Path
import pytest
from fastapi.testclient import TestClient

import server
from runtime_deck.launch_params import resolve_launch_params
from runtime_deck.state import StateManager

ROOT_DIR = Path(__file__).parent.parent
STATIC_DIR = ROOT_DIR / "static"


def test_profile_picker_dom_contract():
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    for elem_id in (
        'id="profileGroupTabs"',
        'id="profileSearchInput"',
        'id="btnClearProfileSearch"',
        'id="profileFilterChips"',
        'id="profilePickerList"',
        'id="selectedProfileSummary"',
        'id="selectedProfileGroupSelect"',
        'id="profileSelect"',
        'id="profileCountLabel"',
        'id="btnToggleGroupManager"',
        'id="groupManagerPanel"',
        'id="newGroupInput"',
        'id="btnCreateGroup"',
        'id="groupManagerList"',
        'id="tabInspectorParams"',
        'id="tabInspectorScript"',
        'id="inspectorParamsPane"',
        'id="instanceCountBadge"',
        'id="btnSaveLaunchDefaults"',
        'id="launchDefaultsStatus"',
    ):
        assert elem_id in html, f"Missing {elem_id} in static/index.html"


def test_profile_picker_js_and_css_contract():
    js = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    css = (STATIC_DIR / "styles.css").read_text(encoding="utf-8")

    for symbol in (
        "extractProfileMeta",
        "matchesProfileFilter",
        "renderProfileGroupTabs",
        "renderProfileFilterChips",
        "renderProfilePickerList",
        "renderSelectedProfileSummary",
        "setInspectorTab",
        "renderInstanceDetailCard",
        "togglePinnedProfile",
        "recordRecentProfile",
        "getRunningPortMap",
        "default_by_mode",
        "renderGroupManager",
        "createGroup",
        "renameGroup",
        "moveGroup",
        "deleteGroup",
        "assignProfileGroup",
    ):
        assert symbol in js, f"Missing {symbol} in static/app.js"

    for selector in (
        ".bento-instances-card",
        ".bento-workspace",
        ".bento-inspector-panel",
        ".profile-group-tabs",
        ".profile-option-row",
        ".inspector-tabs",
        ".filter-chip",
        ".profile-picker-list",
        ".selected-profile-summary",
        ".profile-pin-btn",
        ".group-manager-panel",
        ".group-manager-item",
    ):
        assert selector in css, f"Missing {selector} in static/styles.css"


@pytest.fixture
def group_test_env(tmp_path: Path, monkeypatch):
    config_file = tmp_path / "runtimes.json"
    state_file = tmp_path / "state.json"
    test_config = {
        "gpus": {"3080": {"name": "RTX 3080 20G", "uuid": "GPU-1"}},
        "groups": ["主力推理", "轻量常驻"],
        "profiles": {
            "p_qwen": {
                "name": "Qwen 27B",
                "category": "主力推理",
                "default_gpu": "3080",
                "cwd": "C:\\Runtimes",
                "executable": "cmd.exe",
                "args": ["qwen.cmd"],
            },
            "p_small": {
                "name": "Small 2B",
                "category": "轻量常驻",
                "default_gpu": "3080",
                "cwd": "C:\\Runtimes",
                "executable": "cmd.exe",
                "args": ["small.cmd"],
            },
        },
    }
    config_file.write_text(json.dumps(test_config, ensure_ascii=False, indent=2), encoding="utf-8")
    state_file.write_text(json.dumps({"instances": {}}, indent=2), encoding="utf-8")
    monkeypatch.setattr(server, "CONFIG_FILE", config_file)
    monkeypatch.setattr(server, "STATE_FILE", state_file)
    monkeypatch.setattr(server, "state_manager", StateManager(state_file))
    return {"client": TestClient(server.app), "config_file": config_file}


def test_group_crud_reorder_and_profile_assignment(group_test_env):
    client = group_test_env["client"]
    config_file = group_test_env["config_file"]

    # 1. Create group
    r = client.post("/api/groups", json={"name": "视觉测试"})
    assert r.status_code == 200
    assert r.json()["groups"] == ["主力推理", "轻量常驻", "视觉测试"]

    # Duplicate / reserved / empty rejected
    assert client.post("/api/groups", json={"name": "视觉测试"}).status_code == 400
    assert client.post("/api/groups", json={"name": "未分组"}).status_code == 400
    assert client.post("/api/groups", json={"name": "   "}).status_code == 400

    # 2. Assign profile to new group (and auto-add unknown group)
    r = client.patch("/api/profiles/p_small/group", json={"category": "视觉测试"})
    assert r.status_code == 200
    assert r.json()["category"] == "视觉测试"

    r_auto = client.patch("/api/profiles/p_qwen/group", json={"category": "临时实验"})
    assert r_auto.status_code == 200
    assert "临时实验" in r_auto.json()["groups"]

    # 3. Rename group migrates assigned profiles
    r_ren = client.patch("/api/groups/视觉测试", json={"new_name": "多模态"})
    assert r_ren.status_code == 200
    assert "多模态" in r_ren.json()["groups"]
    assert "视觉测试" not in r_ren.json()["groups"]
    cfg = client.get("/api/config").json()
    assert cfg["profiles"]["p_small"]["category"] == "多模态"

    # 4. Reorder groups
    r_ord = client.put("/api/groups/order", json={"groups": ["多模态", "主力推理"]})
    assert r_ord.status_code == 200
    assert r_ord.json()["groups"][:2] == ["多模态", "主力推理"]

    # 5. Delete group preserves profiles and unassigns them
    r_del = client.delete("/api/groups/多模态")
    assert r_del.status_code == 200
    assert r_del.json()["unassigned_count"] == 1
    assert "多模态" not in r_del.json()["groups"]

    disk_cfg = json.loads(config_file.read_text(encoding="utf-8"))
    assert "p_small" in disk_cfg["profiles"]
    assert "category" not in disk_cfg["profiles"]["p_small"]

    # 6. Clear profile group explicitly
    r_clr = client.patch("/api/profiles/p_qwen/group", json={"category": None})
    assert r_clr.status_code == 200
    assert r_clr.json()["category"] is None
    assert client.patch("/api/profiles/no_such_id/group", json={"category": "主力推理"}).status_code == 404


def test_save_profile_launch_defaults_api(tmp_path: Path, monkeypatch):
    config_file = tmp_path / "runtimes.json"
    state_file = tmp_path / "state.json"
    test_config = {
        "gpus": {
            "3080": {"name": "RTX 3080 20G", "uuid": "GPU-1"},
            "3070": {"name": "RTX 3070 8G", "uuid": "GPU-2"},
        },
        "profiles": {
            "p_qwen": {
                "name": "Qwen 27B",
                "default_gpu": "3080",
                "context_size": "120K",
                "kv_quant": "K Q8_0 / V Q4_0",
                "cwd": "C:\\Runtimes",
                "executable": "cmd.exe",
                "args": ["qwen.cmd"],
                "launch_params": [
                    {"key": "mode", "label": "运行模式", "env": "RD_MODE", "type": "select", "options": ["vision", "text"], "default": "vision"},
                    {"key": "ctx", "label": "上下文", "env": "RD_CTX", "type": "int", "role": "context_size", "default": "122880", "default_by_mode": {"vision": "122880", "text": "194560"}, "min": 2048, "max": 262144},
                    {"key": "ctk", "label": "K", "env": "RD_CTK", "type": "select", "role": "kv_k", "options": ["f16", "q8_0"], "default": "q8_0"},
                    {"key": "ctv", "label": "V", "env": "RD_CTV", "type": "select", "role": "kv_v", "options": ["f16", "q8_0", "q4_0"], "default": "q4_0"},
                ],
            }
        },
    }
    config_file.write_text(json.dumps(test_config, ensure_ascii=False, indent=2), encoding="utf-8")
    state_file.write_text(json.dumps({"instances": {}}, indent=2), encoding="utf-8")
    monkeypatch.setattr(server, "CONFIG_FILE", config_file)
    monkeypatch.setattr(server, "STATE_FILE", state_file)
    monkeypatch.setattr(server, "state_manager", StateManager(state_file))
    client = TestClient(server.app)

    resp = client.patch(
        "/api/profiles/p_qwen/launch-defaults",
        json={"default_gpu": "3070", "params": {"mode": "text", "ctx": "131072", "ctk": "f16", "ctv": "q8_0"}},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["default_gpu"] == "3070"
    assert body["context_size"] == "128K"
    assert body["kv_quant"] == "K F16 / V Q8_0"

    disk = json.loads(config_file.read_text(encoding="utf-8"))
    prof = disk["profiles"]["p_qwen"]
    assert prof["default_gpu"] == "3070"
    assert prof["context_size"] == "128K"
    assert prof["kv_quant"] == "K F16 / V Q8_0"
    lp_map = {item["key"]: item for item in prof["launch_params"]}
    assert lp_map["mode"]["default"] == "text"
    assert lp_map["ctx"]["default"] == "131072"
    assert lp_map["ctx"]["default_by_mode"]["text"] == "131072"
    assert lp_map["ctk"]["default"] == "f16"
    assert lp_map["ctv"]["default"] == "q8_0"

    # Reject invalid param / unknown gpu / unknown profile
    assert client.patch("/api/profiles/p_qwen/launch-defaults", json={"params": {"ctx": "9999999"}}).status_code == 400
    assert client.patch("/api/profiles/p_qwen/launch-defaults", json={"default_gpu": "9999"}).status_code == 400
    assert client.patch("/api/profiles/missing/launch-defaults", json={"default_gpu": "3080"}).status_code == 404


def test_default_by_mode_schema_compatible_with_launch_params_resolver():
    profile = {
        "launch_params": [
            {
                "key": "mode",
                "label": "运行模式",
                "env": "RD_MODE",
                "type": "select",
                "options": ["vision", "text"],
                "default": "vision",
            },
            {
                "key": "ctx",
                "label": "上下文",
                "env": "RD_CTX",
                "type": "int",
                "role": "context_size",
                "default": "122880",
                "default_by_mode": {"vision": "122880", "text": "194560"},
                "min": 2048,
                "max": 262144,
            },
        ]
    }
    env_v, _, eff_v, roles_v = resolve_launch_params(profile, None, "qwen27b")
    assert env_v == {"RD_MODE": "vision", "RD_CTX": "122880"}
    assert eff_v == {"mode": "vision", "ctx": "122880"}
    assert roles_v == {"context_size": "122880"}

    env_t, _, eff_t, roles_t = resolve_launch_params(
        profile, {"mode": "text", "ctx": "194560"}, "qwen27b"
    )
    assert env_t == {"RD_MODE": "text", "RD_CTX": "194560"}
    assert eff_t == {"mode": "text", "ctx": "194560"}
    assert roles_t == {"context_size": "194560"}


def test_local_runtimes_scripts_readable_if_present():
    runtimes_file = ROOT_DIR / "runtimes.json"
    if not runtimes_file.is_file():
        return
    client = TestClient(server.app)
    cfg_resp = client.get("/api/config")
    assert cfg_resp.status_code == 200
    profiles = cfg_resp.json().get("profiles", {})
    for pid in ("Huihui_Qwen3_VL_8B", "huihui-Qwen_27B-Q4K_120K", "strata-hy4-flash-uncensored"):
        if pid in profiles:
            script_resp = client.get(f"/api/profiles/{pid}/script")
            assert script_resp.status_code == 200
            assert script_resp.json()["editable"] is True
