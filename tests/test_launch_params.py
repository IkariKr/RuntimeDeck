"""Tests for declarative launch_params: resolver, start-API injection, and labels."""

import json
from pathlib import Path
from unittest.mock import MagicMock, patch
import psutil
import pytest
from fastapi.testclient import TestClient

import server
from runtime_deck.launch_params import (
    LaunchParamError,
    format_context_size_label,
    format_kv_quant_label,
    parse_script_launch_hints,
    resolve_launch_params,
)
from runtime_deck.state import StateManager

SCHEMA = [
    {"key": "ctx", "label": "上下文", "env": "RD_CTX", "type": "select",
     "role": "context_size", "options": ["8192", "32768", "65536"], "default": "65536"},
    {"key": "ctk", "label": "K 量化", "env": "RD_CTK", "type": "select",
     "role": "kv_k", "options": ["f16", "q8_0"], "default": "q8_0"},
    {"key": "ctv", "label": "V 量化", "env": "RD_CTV", "type": "select",
     "role": "kv_v", "options": ["f16", "q8_0", "q4_0"], "default": "q4_0"},
]


# ---- Pure resolver tests ----

def test_resolver_defaults_when_no_params():
    env, extra, effective, roles = resolve_launch_params({"launch_params": SCHEMA}, None)
    assert env == {"RD_CTX": "65536", "RD_CTK": "q8_0", "RD_CTV": "q4_0"}
    assert extra == []
    assert effective == {"ctx": "65536", "ctk": "q8_0", "ctv": "q4_0"}
    assert roles == {"context_size": "65536", "kv_k": "q8_0", "kv_v": "q4_0"}


def test_resolver_partial_override():
    env, extra, effective, roles = resolve_launch_params({"launch_params": SCHEMA}, {"ctx": "32768"})
    assert env["RD_CTX"] == "32768"
    assert env["RD_CTK"] == "q8_0"
    assert extra == []
    assert roles["context_size"] == "32768"


def test_resolver_rejects_unknown_key():
    with pytest.raises(LaunchParamError, match="未声明的启动参数"):
        resolve_launch_params({"launch_params": SCHEMA}, {"hacker": "1"})


def test_resolver_rejects_out_of_list_value():
    with pytest.raises(LaunchParamError, match="不在允许列表"):
        resolve_launch_params({"launch_params": SCHEMA}, {"ctx": "1) & del C:\\"})


def test_resolver_rejects_params_when_schema_absent():
    with pytest.raises(LaunchParamError, match="未声明 launch_params"):
        resolve_launch_params({}, {"ctx": "8192"})


def test_resolver_bool_coercion():
    schema = [{"key": "vision", "env": "RD_VISION", "type": "bool", "default": "1"}]
    env, extra, effective, _ = resolve_launch_params({"launch_params": schema}, {"vision": "false"})
    assert env == {"RD_VISION": "0"}
    assert effective == {"vision": "0"}
    env, _, _, _ = resolve_launch_params({"launch_params": schema}, None)
    assert env == {"RD_VISION": "1"}


def test_resolver_flag_schema_builds_extra_args():
    schema = [
        {"key": "ctx_size", "label": "上下文", "flag": "--ctx-size", "type": "select",
         "role": "context_size", "options": ["4096", "8192", "16384"], "default": "8192"},
        {"key": "cache_type_v", "label": "V 量化", "flag": "--cache-type-v", "type": "select",
         "role": "kv_v", "options": ["f16", "q8_0", "q4_0"], "default": "q4_0"},
    ]
    env, extra, effective, roles = resolve_launch_params(
        {}, {"ctx_size": "16384"}, schema_override=schema
    )
    assert env == {}
    assert extra == ["--ctx-size", "16384", "--cache-type-v", "q4_0"]
    assert effective == {"ctx_size": "16384", "cache_type_v": "q4_0"}
    assert roles == {"context_size": "16384", "kv_v": "q4_0"}


def test_resolver_flag_schema_rejects_flag_in_declared():
    declared = [{"key": "x", "flag": "--ctx-size", "type": "select", "options": ["1"], "default": "1"}]
    with pytest.raises(LaunchParamError, match="不允许携带 flag"):
        resolve_launch_params({"launch_params": declared}, None)


def test_resolver_invalid_schema_env_name():
    bad = [{"key": "x", "env": "bad-name", "type": "select", "options": ["a"], "default": "a"}]
    with pytest.raises(LaunchParamError, match="env 名非法"):
        resolve_launch_params({"launch_params": bad}, None)


def test_format_labels():
    assert format_context_size_label("65536") == "64K"
    assert format_context_size_label("4096") == "4K"
    assert format_context_size_label("100000") == "100000"
    assert format_kv_quant_label("q8_0", "q4_0") == "K Q8_0 / V Q4_0"
    assert format_kv_quant_label(None, None) is None


# ---- Script hint parsing (generic auto-derivation) ----

GEMMA_STYLE_SCRIPT = '''@echo off
set "LLAMA=G:\\App\\llama.cpp\\llama-server.exe"
set "CTX=65536"
"%LLAMA%" -m "%MODEL%" --mmproj "%MMPROJ%" --ctx-size %CTX% --cache-type-k q8_0 --cache-type-v q4_0 --port 8091 --jinja %*
'''

QWEN_STYLE_SCRIPT = '''@echo off
set "CTX=16384"
start "Qwen - llama.cpp" /min "%LLAMA_DIR%\\llama-server.exe" ^
  --model "%MODEL%" ^
  --ctx-size %CTX% ^
  --flash-attn on ^
  --cache-type-k q4_0 ^
  --cache-type-v q4_0 ^
  --host 0.0.0.0 ^
  --port %LLAMA_PORT% ^
  --jinja ^
  --log-file "%LOG_FILE%" %*
'''

NO_FORWARD_SCRIPT = '''@echo off
"%LLAMA%" -m model.gguf --ctx-size 4096 --cache-type-k q8_0
'''


def test_parse_hints_gemma_style_single_line():
    hints = parse_script_launch_hints(GEMMA_STYLE_SCRIPT)
    by_key = {h["key"]: h for h in hints}
    assert set(by_key) == {"ctx_size", "cache_type_k", "cache_type_v"}
    assert by_key["ctx_size"]["default"] == "65536"
    assert by_key["ctx_size"]["flag"] == "--ctx-size"
    assert by_key["ctx_size"]["type"] == "int"
    assert by_key["ctx_size"]["min"] == 1024
    assert by_key["ctx_size"]["max"] == 262144
    assert by_key["cache_type_k"]["default"] == "q8_0"
    assert "q4_0" in by_key["cache_type_v"]["options"]


def test_parse_hints_qwen_style_multiline_var_resolution():
    hints = parse_script_launch_hints(QWEN_STYLE_SCRIPT)
    by_key = {h["key"]: h for h in hints}
    assert by_key["ctx_size"]["default"] == "16384"  # %CTX% resolved from set line
    assert by_key["cache_type_k"]["default"] == "q4_0"


def test_parse_hints_requires_arg_forwarding():
    assert parse_script_launch_hints(NO_FORWARD_SCRIPT) == []
    assert parse_script_launch_hints("") == []


def test_parse_hints_skips_unknown_quant():
    script = GEMMA_STYLE_SCRIPT.replace("--cache-type-k q8_0", "--cache-type-k q3_xxs")
    hints = parse_script_launch_hints(script)
    assert "cache_type_k" not in {h["key"] for h in hints}


# ---- API integration tests (mirror test_api.py style) ----

@pytest.fixture
def client_env(tmp_path: Path, monkeypatch):
    temp_config_file = tmp_path / "runtimes.json"
    temp_state_file = tmp_path / "state.json"

    test_config = {
        "gpus": {
            "3080": {"name": "RTX 3080 20G", "uuid": "GPU-00000000-0000-0000-0000-000000000001"},
        },
        "profiles": {
            "gemma_test": {
                "name": "Gemma4 Test",
                "default_gpu": "3080",
                "cwd": "G:\\App",
                "executable": "cmd.exe",
                "args": ["/d", "/c", "call", "launcher.cmd"],
                "model_id": "gemma4-test",
                "context_size": "4K",
                "kv_quant": "-",
                "launch_params": SCHEMA,
                "managed_process": {
                    "executable": "llama-server.exe",
                    "cmd_markers": ["gemma4-test", "8091"],
                },
            },
        },
    }
    temp_config_file.write_text(json.dumps(test_config, indent=2), encoding="utf-8")
    temp_state_file.write_text(json.dumps({"instances": {}}, indent=2), encoding="utf-8")

    temp_state_mgr = StateManager(temp_state_file)
    monkeypatch.setattr(server, "CONFIG_FILE", temp_config_file)
    monkeypatch.setattr(server, "STATE_FILE", temp_state_file)
    monkeypatch.setattr(server, "state_manager", temp_state_mgr)
    monkeypatch.setattr(server, "find_port_listener", lambda port: None)

    test_client = TestClient(server.app)
    return {"client": test_client, "state_mgr": temp_state_mgr, "config_file": temp_config_file}


def _popen_mocks():
    mock_popen = MagicMock()
    mock_popen.pid = 8888
    mock_psutil_proc = MagicMock(spec=psutil.Process)
    mock_psutil_proc.create_time.return_value = 1725805555.0
    return mock_popen, mock_psutil_proc


def _real_service_mocks():
    """Mocks for wrapper launcher: baseline PIDs + deterministic real-service discovery."""
    real = MagicMock(spec=psutil.Process)
    real.pid = 8889
    real.create_time.return_value = 101.0
    real.exe.return_value = "G:\\App\\llama.cpp\\llama-server.exe"
    real.cmdline.return_value = ["llama-server.exe", "--ctx-size", "65536"]
    return patch("server.get_process_baseline_pids", return_value={1, 2}), \
        patch("server.discover_real_service", return_value=("found", real, None))


def test_start_with_params_injects_env_and_labels(client_env):
    client = client_env["client"]
    state_mgr = client_env["state_mgr"]
    mock_popen, mock_psutil_proc = _popen_mocks()
    baseline_patch, discover_patch = _real_service_mocks()

    with baseline_patch, discover_patch, \
            patch("subprocess.Popen", return_value=mock_popen) as mock_sub, \
            patch("psutil.Process", return_value=mock_psutil_proc):
        resp = client.post("/api/instances/start", json={
            "profile": "gemma_test", "gpu": "3080", "params": {"ctx": "32768", "ctv": "q8_0"},
        })

    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "success"
    assert data["params_applied"] == {"ctx": "32768", "ctk": "q8_0", "ctv": "q8_0"}

    # Env overrides reached the launcher process
    sent_env = mock_sub.call_args.kwargs["env"]
    assert sent_env["RD_CTX"] == "32768"
    assert sent_env["RD_CTK"] == "q8_0"
    assert sent_env["RD_CTV"] == "q8_0"
    assert sent_env["CUDA_VISIBLE_DEVICES"] == "GPU-00000000-0000-0000-0000-000000000001"

    # Effective labels override the static profile metadata in the record
    record = state_mgr.load_state()["instances"]["inst_8889"]
    assert record["context_size"] == "32K"
    assert record["kv_quant"] == "K Q8_0 / V Q8_0"
    assert record["launch_params"] == {"ctx": "32768", "ctk": "q8_0", "ctv": "q8_0"}


def test_start_without_params_uses_schema_defaults(client_env):
    client = client_env["client"]
    state_mgr = client_env["state_mgr"]
    mock_popen, mock_psutil_proc = _popen_mocks()
    baseline_patch, discover_patch = _real_service_mocks()

    with baseline_patch, discover_patch, \
            patch("subprocess.Popen", return_value=mock_popen) as mock_sub, \
            patch("psutil.Process", return_value=mock_psutil_proc):
        resp = client.post("/api/instances/start", json={"profile": "gemma_test", "gpu": "3080"})

    assert resp.status_code == 200
    sent_env = mock_sub.call_args.kwargs["env"]
    assert sent_env["RD_CTX"] == "65536"
    record = state_mgr.load_state()["instances"]["inst_8889"]
    assert record["context_size"] == "64K"
    assert record["kv_quant"] == "K Q8_0 / V Q4_0"


def test_start_with_invalid_param_returns_400(client_env):
    client = client_env["client"]
    mock_popen, mock_psutil_proc = _popen_mocks()
    with patch("subprocess.Popen", return_value=mock_popen), \
            patch("psutil.Process", return_value=mock_psutil_proc):
        resp = client.post("/api/instances/start", json={
            "profile": "gemma_test", "gpu": "3080", "params": {"ctx": "999999"},
        })
    assert resp.status_code == 400
    assert "不在允许列表" in resp.json()["detail"]


def test_start_params_on_profile_without_schema_rejected(client_env):
    client = client_env["client"]
    config_file = client_env["config_file"]
    config = json.loads(config_file.read_text(encoding="utf-8"))
    config["profiles"]["plain"] = {
        "name": "Plain", "default_gpu": "3080", "cwd": "G:\\App",
        "executable": "cmd.exe", "args": ["/d", "/c", "call", "plain.cmd"],
    }
    config_file.write_text(json.dumps(config), encoding="utf-8")
    mock_popen, mock_psutil_proc = _popen_mocks()
    with patch("subprocess.Popen", return_value=mock_popen), \
            patch("psutil.Process", return_value=mock_psutil_proc):
        resp = client.post("/api/instances/start", json={
            "profile": "plain", "gpu": "3080", "params": {"ctx": "8192"},
        })
    assert resp.status_code == 400
    assert "未声明 launch_params" in resp.json()["detail"]


def test_start_trailing_args_via_parsed_script_hints(client_env):
    """Profile without declared launch_params: hints auto-parsed from the script,
    values appended as trailing CLI args (llama.cpp last-wins)."""
    client = client_env["client"]
    state_mgr = client_env["state_mgr"]
    config_file = client_env["config_file"]
    config = json.loads(config_file.read_text(encoding="utf-8"))
    config["profiles"]["auto_profile"] = {
        "name": "Auto Parsed", "default_gpu": "3080", "cwd": "G:\\App",
        "executable": "cmd.exe", "args": ["/d", "/c", "call", "auto.cmd"],
        "context_size": "8K",
        "managed_process": {"executable": "llama-server.exe", "cmd_markers": ["auto", "8094"]},
    }
    config_file.write_text(json.dumps(config), encoding="utf-8")

    fake_doc = MagicMock()
    fake_doc.content = GEMMA_STYLE_SCRIPT
    mock_popen, mock_psutil_proc = _popen_mocks()
    baseline_patch, discover_patch = _real_service_mocks()

    with patch("server.read_script", return_value=fake_doc), \
            baseline_patch, discover_patch, \
            patch("subprocess.Popen", return_value=mock_popen) as mock_sub, \
            patch("psutil.Process", return_value=mock_psutil_proc):
        resp = client.post("/api/instances/start", json={
            "profile": "auto_profile", "gpu": "3080", "params": {"ctx_size": "32768", "cache_type_v": "q8_0"},
        })

    assert resp.status_code == 200
    sent_cmd = mock_sub.call_args.args[0]
    assert sent_cmd[-6:] == ["--ctx-size", "32768", "--cache-type-k", "q8_0", "--cache-type-v", "q8_0"]

    record = state_mgr.load_state()["instances"]["inst_8889"]
    assert record["context_size"] == "32K"  # role label overrides static 8K
    assert record["kv_quant"] == "K Q8_0 / V Q8_0"
    assert record["launch_params"] == {"ctx_size": "32768", "cache_type_k": "q8_0", "cache_type_v": "q8_0"}


def test_start_invalid_param_against_parsed_hints_returns_400(client_env):
    client = client_env["client"]
    config_file = client_env["config_file"]
    config = json.loads(config_file.read_text(encoding="utf-8"))
    config["profiles"]["auto_profile"] = {
        "name": "Auto Parsed", "default_gpu": "3080", "cwd": "G:\\App",
        "executable": "cmd.exe", "args": ["/d", "/c", "call", "auto.cmd"],
        "managed_process": {"executable": "llama-server.exe", "cmd_markers": ["auto", "8094"]},
    }
    config_file.write_text(json.dumps(config), encoding="utf-8")

    fake_doc = MagicMock()
    fake_doc.content = GEMMA_STYLE_SCRIPT
    mock_popen, mock_psutil_proc = _popen_mocks()
    with patch("server.read_script", return_value=fake_doc), \
            patch("subprocess.Popen", return_value=mock_popen), \
            patch("psutil.Process", return_value=mock_psutil_proc):
        resp = client.post("/api/instances/start", json={
            "profile": "auto_profile", "gpu": "3080", "params": {"ctx_size": "999"},
        })
    assert resp.status_code == 400
    assert "不能小于" in resp.json()["detail"]


def test_resolver_int_bounds_and_coercion():
    schema = [{"key": "ctx", "flag": "--ctx-size", "type": "int", "min": 2048, "max": 262144, "default": "65536"}]
    env, extra, effective, _ = resolve_launch_params({}, {"ctx": " 98304 "}, schema_override=schema)
    assert extra == ["--ctx-size", "98304"]
    with pytest.raises(LaunchParamError, match="不能大于"):
        resolve_launch_params({}, {"ctx": "999999"}, schema_override=schema)
    with pytest.raises(LaunchParamError, match="需要整数"):
        resolve_launch_params({}, {"ctx": "32k"}, schema_override=schema)


def test_status_view_exposes_launch_params(client_env):
    client = client_env["client"]
    mock_popen, mock_psutil_proc = _popen_mocks()
    baseline_patch, discover_patch = _real_service_mocks()
    with baseline_patch, discover_patch, \
            patch("subprocess.Popen", return_value=mock_popen), \
            patch("psutil.Process", return_value=mock_psutil_proc):
        client.post("/api/instances/start", json={"profile": "gemma_test", "gpu": "3080"})

    mock_proc = MagicMock(spec=psutil.Process)
    mock_proc.create_time.return_value = 101.0
    with patch("server.get_gpu_metrics", return_value=([], [])), \
            patch("server.check_process_identity", return_value=("match", mock_proc)):
        status = client.get("/api/status").json()

    view = status["instances"]["inst_8889"]
    assert view["launch_params"] == {"ctx": "65536", "ctk": "q8_0", "ctv": "q4_0"}
    assert view["context_size"] == "64K"
