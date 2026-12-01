import logging
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import psutil
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles

from runtime_deck.config import (
    assign_profile_group_config,
    collect_config_groups,
    create_group_config,
    delete_group_config,
    delete_profile_config,
    load_raw_config,
    rename_group_config,
    reorder_groups_config,
    save_profile_launch_defaults_config,
)
from runtime_deck.gpu import get_gpu_metrics, get_gpu_processes, get_system_memory
from runtime_deck.models import (
    AssignProfileGroupRequest,
    AssignProfileGroupResponse,
    CreateGroupRequest,
    DeleteProfileResponse,
    GpuProcessesResponse,
    GpuProcess,
    GroupsResponse,
    InstanceView,
    KillGpuProcessRequest,
    KillGpuProcessResponse,
    PortConflictDetail,
    RenameGroupRequest,
    ReorderGroupsRequest,
    RuntimeKind,
    SaveProfileLaunchDefaultsRequest,
    SaveProfileLaunchDefaultsResponse,
    StartRequest,
    StartResponse,
    StatusResponse,
    StopResponse,
    V1ProfileStatusResponse,
    V1ProfileSummary,
    V1ProfilesResponse,
    V1StartRequest,
    ScriptResponse,
    ScriptSaveRequest,
    ScriptSaveResponse,
    _coerce_port,
)
from runtime_deck.ports import (
    find_port_listener,
    is_port_listening,
    resolve_profile_port,
    wait_port_free,
)
from runtime_deck.process import (
    IS_WINDOWS,
    check_process_identity,
    discover_real_service,
    get_process_baseline_pids,
    get_service_spec_for_profile,
    is_legacy_wrapper_state,
    kill_process_tree,
    wait_process_exit,
)
from runtime_deck.security import redact_command_line, safe_error_detail
from runtime_deck.launch_params import (
    LaunchParamError,
    format_context_size_label,
    format_kv_quant_label,
    parse_script_launch_hints,
    resolve_launch_params,
)
from runtime_deck.scripts import (
    ScriptConflictError,
    ScriptError,
    ScriptNotFoundError,
    ScriptNotRegularFileError,
    ScriptReferenceError,
    ScriptSaveError,
    ScriptTooLargeError,
    ScriptEncodingError,
    read_script,
    save_script,
)
from runtime_deck.state import StateManager, resolve_default_state_file

# Logging setup
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("ai_dashboard")

app = FastAPI(title="AI Runtime Dashboard")


@app.middleware("http")
async def add_anti_indexing_headers(request: Request, call_next):
    response = await call_next(request)
    path = request.url.path
    content_type = response.headers.get("content-type", "")
    if path == "/" or path == "/robots.txt" or path.startswith("/api") or "text/html" in content_type:
        response.headers["X-Robots-Tag"] = "noindex, noarchive, nosnippet"
        response.headers["Cache-Control"] = "no-store"
    return response

ROOT_DIR = Path(__file__).parent.resolve()
CONFIG_FILE = ROOT_DIR / "runtimes.json"
LEGACY_STATE_FILE = ROOT_DIR / "state.json"
STATE_FILE = resolve_default_state_file(fallback_project_dir=ROOT_DIR)
STATIC_DIR = ROOT_DIR / "static"
INDEX_FILE = ROOT_DIR / "index.html"

# Thread-safe atomic state manager with legacy fallback
state_manager = StateManager(STATE_FILE, legacy_fallback_file=LEGACY_STATE_FILE)

# WebUI static assets if static dir exists
if STATIC_DIR.is_dir():
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


def get_current_config() -> Dict[str, Any]:
    return load_raw_config(CONFIG_FILE)


def infer_runtime_kind(profile_cfg: Dict[str, Any]) -> RuntimeKind:
    """Infer runtime_kind ('llama_cpp', 'comfyui', or 'unknown') from profile config."""
    mp = profile_cfg.get("managed_process") or {}
    role = str(mp.get("role") or mp.get("process_role") or "").lower()
    exe = str(mp.get("executable") or profile_cfg.get("executable") or "").lower()
    exe_names = [str(n).lower() for n in mp.get("exe_names") or []]
    cmd_markers = [str(m).lower() for m in mp.get("cmd_markers") or []]
    args_str = " ".join([str(a) for a in profile_cfg.get("args") or []]).lower()

    if "llama" in role or "llama-server" in exe or any("llama" in n for n in exe_names):
        return "llama_cpp"
    if "comfy" in role or "comfy" in exe or "comfy" in args_str or any("comfy" in m for m in cmd_markers):
        return "comfyui"

    # Secondary check on exe / args
    if "llama" in args_str:
        return "llama_cpp"
    if "python" in exe and ("main.py" in args_str or any("main.py" in m for m in cmd_markers)):
        return "comfyui"

    return "unknown"


def extract_endpoint_from_profile(profile_cfg: Dict[str, Any]) -> Optional[str]:
    """
    Extract host/port from profile configuration arguments.
    Always normalizes host to 127.0.0.1 for the external API contract.
    """
    args = profile_cfg.get("args") or []
    port: Optional[str] = None

    # Common flags: --port 8080, --port=8080, -p 8080, --listen 8188
    for i, arg in enumerate(args):
        arg_str = str(arg)
        if arg_str.startswith("--port="):
            port = arg_str.split("=", 1)[1]
        elif arg_str in ("--port", "-p") and i + 1 < len(args):
            port = str(args[i + 1])

    # If not explicitly in args, check managed_process cmd_markers or known defaults
    mp = profile_cfg.get("managed_process") or {}
    cmd_markers = mp.get("cmd_markers") or []
    if not port:
        for m in cmd_markers:
            if str(m).isdigit() and len(str(m)) in (4, 5):
                port = str(m)
                break

    kind = infer_runtime_kind(profile_cfg)
    if not port:
        if kind == "llama_cpp":
            port = "8080"
        elif kind == "comfyui":
            port = "8188"

    if port:
        return f"http://127.0.0.1:{port}"
    return None


def get_profile_live_status(profile_id: str) -> V1ProfileStatusResponse:
    """Internal helper to get sanitized stable status for a single profile."""
    cfg = get_current_config()
    profiles = cfg.get("profiles", {})
    if profile_id not in profiles:
        raise HTTPException(status_code=404, detail=safe_error_detail(f"未找到 Profile: {profile_id}"))

    p = profiles[profile_id]
    kind = infer_runtime_kind(p)
    endpoint = extract_endpoint_from_profile(p)
    default_gpu = p.get("default_gpu")

    state = state_manager.load_state()
    instances = state.get("instances", {})

    matching_inst_key = None
    matching_inst = None
    for k, inst in instances.items():
        if inst.get("profile") == profile_id:
            matching_inst_key = k
            matching_inst = inst
            break

    if not matching_inst:
        return V1ProfileStatusResponse(
            profile_id=profile_id,
            runtime_kind=kind,
            state="stopped",
            endpoint=endpoint,
            health="unknown",
            gpu=default_gpu,
        )

    # Legacy wrapper records are not treated as running
    if is_legacy_wrapper_state(matching_inst):
        return V1ProfileStatusResponse(
            profile_id=profile_id,
            runtime_kind=kind,
            state="stopped",
            endpoint=endpoint,
            health="unknown",
            gpu=matching_inst.get("gpu") or default_gpu,
        )

    identity_status, _ = check_process_identity(
        matching_inst["pid"], matching_inst.get("create_time", 0)
    )

    if identity_status == "match":
        return V1ProfileStatusResponse(
            profile_id=profile_id,
            runtime_kind=kind,
            state="running",
            endpoint=endpoint,
            health="unknown",
            gpu=matching_inst.get("gpu") or default_gpu,
        )
    elif identity_status in ("mismatch", "not_found"):
        return V1ProfileStatusResponse(
            profile_id=profile_id,
            runtime_kind=kind,
            state="stopped",
            endpoint=endpoint,
            health="unknown",
            gpu=default_gpu,
        )
    else:  # "error"
        return V1ProfileStatusResponse(
            profile_id=profile_id,
            runtime_kind=kind,
            state="error",
            endpoint=endpoint,
            health="error",
            gpu=default_gpu,
        )


# Robots.txt to prevent any crawler indexing
@app.get("/robots.txt", response_class=PlainTextResponse)
def robots_txt():
    return PlainTextResponse("User-agent: *\nDisallow: /\n")


# Root serves the complete local dashboard, with a small API-only fallback.
@app.get("/", response_class=HTMLResponse)
def index():
    dashboard_index = INDEX_FILE if INDEX_FILE.is_file() else STATIC_DIR / "index.html"
    if dashboard_index.is_file():
        return FileResponse(dashboard_index)
    return HTMLResponse(
        content="""<!DOCTYPE html>
<html>
<head><title>AI Runtime Dashboard</title></head>
<body style="font-family: sans-serif; background: #0b0f19; color: #f3f4f6; padding: 2rem;">
  <h2>AI Runtime Dashboard API</h2>
  <p>Status: operational</p>
  <p>Endpoints: <a href="/api/status" style="color: #60a5fa;">/api/status</a>, <a href="/api/config" style="color: #60a5fa;">/api/config</a></p>
</body>
</html>""",
        status_code=200,
    )


# 1. Hardware and running instance query (strictly read-only, no persistence write)
@app.get("/api/status", response_model=StatusResponse)
def get_status():
    state = state_manager.load_state()
    gpus, errors = get_gpu_metrics()
    memory = get_system_memory()

    safe_errors = [safe_error_detail(e) for e in errors]

    view_instances: Dict[str, InstanceView] = {}
    cfg = get_current_config()
    profiles_cfg = cfg.get("profiles", {})

    for inst_id, inst in state.get("instances", {}).items():
        # The dashboard lists only verifiably alive real service processes.
        # Legacy wrapper-only and stale records remain hidden until explicitly cleaned.
        if is_legacy_wrapper_state(inst):
            continue

        identity_status, proc = check_process_identity(inst["pid"], inst.get("create_time", 0))
        if identity_status != "match":
            continue

        rss_mb: Optional[int] = None
        if proc is not None:
            try:
                rss_mb = int(proc.memory_info().rss / (1024 * 1024))
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, OSError):
                rss_mb = None

        prof_meta = profiles_cfg.get(inst.get("profile"), {}) if isinstance(profiles_cfg, dict) else {}
        model_id = inst.get("model_id") or prof_meta.get("model_id")
        context_size = inst.get("context_size") or prof_meta.get("context_size")
        kv_quant = inst.get("kv_quant") or prof_meta.get("kv_quant")
        port = _coerce_port(inst.get("port")) or resolve_profile_port(prof_meta)

        # Explicit construction - no raw or redacted command line in the public API.
        view_instances[inst_id] = InstanceView(
            profile=inst["profile"],
            name=inst.get("name", inst["profile"]),
            pid=inst["pid"],
            create_time=inst.get("create_time", 0),
            executable=inst.get("executable", ""),
            gpu=inst.get("gpu", ""),
            gpu_name=inst.get("gpu_name", ""),
            started_at=inst.get("started_at", ""),
            process_role=inst.get("process_role"),
            launcher_pid=inst.get("launcher_pid"),
            launcher_create_time=inst.get("launcher_create_time"),
            launcher_executable=inst.get("launcher_executable"),
            model_id=model_id,
            context_size=context_size,
            kv_quant=kv_quant,
            launch_params=inst.get("launch_params"),
            port=port,
            memory_rss_mb=rss_mb,
            is_alive=True,
            identity_status="match",
            is_legacy=False,
        )

    return {
        "gpus": gpus,
        "instances": view_instances,
        "errors": safe_errors,
        "memory": memory,
    }


# 2. Query configuration presets (read-only)
@app.get("/api/config")
def get_config():
    cfg = dict(get_current_config())
    cfg["groups"] = collect_config_groups(cfg)
    return cfg


def _gpu_for_index(gpu_index: int) -> Dict[str, Any]:
    """Resolve a live GPU index and UUID without trusting client-supplied UUIDs."""
    gpus, errors = get_gpu_metrics()
    if errors:
        raise HTTPException(status_code=503, detail=safe_error_detail(errors[0]))
    for gpu in gpus:
        if gpu["index"] == gpu_index:
            return gpu
    raise HTTPException(status_code=404, detail=f"未找到 GPU {gpu_index}")


def _find_gpu_process(gpu_index: int, pid: int, create_time: Optional[float]) -> Tuple[Dict[str, Any], Dict[str, Any], psutil.Process]:
    """Re-query and identity-check a process before allowing termination."""
    gpu = _gpu_for_index(gpu_index)
    processes, errors = get_gpu_processes(gpu_index, gpu["uuid"])
    if errors:
        raise HTTPException(status_code=503, detail=safe_error_detail(errors[0]))
    target = next((item for item in processes if item["pid"] == pid), None)
    if target is None:
        raise HTTPException(status_code=409, detail="目标进程已不再占用该 GPU")

    if pid <= 4 or target.get("can_kill") is False:
        raise HTTPException(status_code=403, detail=target.get("kill_reason") or "目标进程不可结束")
    expected_create_time = create_time if create_time is not None else target.get("create_time")
    if expected_create_time is None:
        raise HTTPException(status_code=409, detail="无法确认目标进程身份，为防误杀已拒绝操作")
    identity_status, process = check_process_identity(pid, expected_create_time)
    if identity_status == "not_found":
        raise HTTPException(status_code=409, detail="目标进程已退出")
    if identity_status != "match" or process is None:
        raise HTTPException(status_code=409, detail="目标 PID 身份已变化，为防误杀已拒绝操作")
    return gpu, target, process


@app.get("/api/gpus/{gpu_index}/processes", response_model=GpuProcessesResponse)
def list_gpu_processes(gpu_index: int):
    """List current compute processes for a physical GPU."""
    gpu = _gpu_for_index(gpu_index)
    processes, errors = get_gpu_processes(gpu_index, gpu["uuid"])
    return GpuProcessesResponse(
        gpu_index=gpu_index,
        gpu_uuid=gpu["uuid"],
        processes=[GpuProcess(**process) for process in processes],
        errors=[safe_error_detail(error) for error in errors],
    )


@app.post("/api/gpus/{gpu_index}/processes/{pid}/kill", response_model=KillGpuProcessResponse)
def kill_gpu_process(gpu_index: int, pid: int, req: Optional[KillGpuProcessRequest] = None):
    """Explicitly terminate one currently GPU-bound process after identity checks."""
    request = req or KillGpuProcessRequest()
    gpu, target, process = _find_gpu_process(gpu_index, pid, request.create_time)

    state = state_manager.load_state()
    managed_instance_id = next(
        (
            instance_id
            for instance_id, instance in state.get("instances", {}).items()
            if instance.get("pid") == pid
        ),
        None,
    )
    if managed_instance_id:
        result = _internal_stop_instance_by_id(managed_instance_id)
        return KillGpuProcessResponse(
            status=result.status,
            gpu_index=gpu_index,
            pid=pid,
            exited=result.exited,
            message=result.message,
        )

    result = kill_process_tree(pid)
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip() or f"退出码 {result.returncode}"
        raise HTTPException(status_code=500, detail=safe_error_detail(f"进程终止失败: {detail}"))

    if not wait_process_exit(process, max_attempts=10, interval=0.5):
        raise HTTPException(status_code=409, detail="终止请求已发送，但未确认目标进程退出")

    return KillGpuProcessResponse(
        status="success",
        gpu_index=gpu_index,
        pid=pid,
        exited=True,
        message=f"已强制结束 {target.get('name') or target.get('executable') or '目标进程'} (PID {pid})",
    )


# Core internal start logic shared by legacy and v1 APIs
def _internal_start_profile(
    profile_name: str,
    target_gpu: Optional[str] = None,
    force_clean_port: bool = False,
    expected_port_pid: Optional[int] = None,
    params: Optional[Dict[str, Any]] = None,
) -> Tuple[str, int, Optional[Dict[str, str]]]:
    cfg = get_current_config()
    profiles = cfg.get("profiles", {})
    if profile_name not in profiles:
        raise HTTPException(status_code=400, detail="未知的 Profile 预设")

    p = profiles[profile_name]

    # Launch-param schema: declared launch_params win; otherwise auto-parse
    # the referenced launcher script (requires %* forwarding for the parsed
    # flags to actually take effect — parse_script_launch_hints enforces this).
    launch_schema = None
    if not p.get("launch_params"):
        try:
            script_doc = read_script(p)
            launch_schema = parse_script_launch_hints(script_doc.content) if script_doc is not None else None
        except ScriptError:
            launch_schema = None

    # Whitelisted launch params -> env overrides and/or trailing CLI args
    try:
        param_env, param_extra_args, param_effective, param_roles = resolve_launch_params(
            p, params, profile_name=profile_name, schema_override=launch_schema
        )
    except LaunchParamError as e:
        raise HTTPException(status_code=400, detail=f"启动参数校验失败: {e}")
    target_gpu_key = target_gpu or p.get("default_gpu", "3080")
    gpus_map = cfg.get("gpus", {})
    gpu_info = gpus_map.get(target_gpu_key)
    if not gpu_info:
        raise HTTPException(status_code=400, detail=safe_error_detail(f"未知的 GPU 设备: {target_gpu_key}"))

    # Pre-flight Port Conflict Check
    target_port = resolve_profile_port(p)
    if target_port:
        listener = find_port_listener(target_port)
        if listener:
            owner_pid = listener.get("pid")
            owner_name = listener.get("name") or "未知进程"
            is_sys = listener.get("is_system", False)

            if not force_clean_port:
                conflict_detail = PortConflictDetail(
                    conflict="port_in_use",
                    message=f"端口 {target_port} 已被外部进程 [{owner_name} (PID {owner_pid})] 占用",
                    port=target_port,
                    pid=owner_pid,
                    name=owner_name,
                    create_time=listener.get("create_time"),
                    can_force_clean=not is_sys and owner_pid is not None and owner_pid > 4,
                )
                logger.warning(
                    f"启动 Profile {profile_name} 中止: 端口 {target_port} 被占用 (PID {owner_pid}, name: {owner_name})"
                )
                raise HTTPException(status_code=409, detail=conflict_detail.model_dump())

            # force_clean_port is True: User explicitly authorized cleanup
            if is_sys or owner_pid is None or owner_pid <= 4:
                raise HTTPException(
                    status_code=403,
                    detail=safe_error_detail(
                        f"无法清理系统或受保护进程 (PID {owner_pid}) 占用的端口 {target_port}，请更改服务端口配置"
                    ),
                )

            if expected_port_pid is not None and owner_pid != expected_port_pid:
                raise HTTPException(
                    status_code=409,
                    detail=safe_error_detail(
                        f"端口占用者已变更 (预期 PID {expected_port_pid}，当前 PID {owner_pid})，已中止操作以防误杀"
                    ),
                )

            logger.info(f"显式清理端口 {target_port} 占用进程: PID {owner_pid} ({owner_name})")
            kill_res = kill_process_tree(owner_pid)
            if kill_res.returncode != 0:
                logger.warning(f"终止占用端口的进程树 PID {owner_pid} 返回码非 0: {kill_res.stderr or kill_res.stdout}")

            try:
                owner_proc = psutil.Process(owner_pid)
                if not wait_process_exit(owner_proc, max_attempts=10, interval=0.3):
                    raise HTTPException(status_code=409, detail=safe_error_detail(f"终止占用端口的进程 PID {owner_pid} 超时，端口未释放"))
            except (psutil.NoSuchProcess, psutil.ZombieProcess):
                pass

            if not wait_port_free(target_port, timeout=3.0, interval=0.2):
                raise HTTPException(
                    status_code=409,
                    detail=safe_error_detail(f"进程 PID {owner_pid} 已退出，但端口 {target_port} 在 3 秒内未完全释放，请稍后重试"),
                )
            logger.info(f"端口 {target_port} 已成功释放，继续拉起新实例")

    env = os.environ.copy()
    env["CUDA_DEVICE_ORDER"] = "PCI_BUS_ID"
    env["CUDA_VISIBLE_DEVICES"] = gpu_info.get("uuid", "")
    env.update(param_env)

    cmd = [p["executable"]] + p.get("args", []) + param_extra_args
    cwd = p.get("cwd")

    # Capture system PID baseline right before launch (fail closed if capture fails)
    try:
        baseline_pids = get_process_baseline_pids()
    except Exception as e:
        logger.error(f"启动前获取 PID 基线失败: {safe_error_detail(str(e))}")
        raise HTTPException(status_code=500, detail=safe_error_detail(f"启动前获取系统进程基线失败: {e}"))

    proc = None
    try:
        kwargs: Dict[str, Any] = {
            "cwd": cwd,
            "env": env,
        }
        if IS_WINDOWS:
            kwargs["creationflags"] = subprocess.CREATE_NEW_CONSOLE

        proc = subprocess.Popen(cmd, **kwargs)

        # Retrieve launcher process identity metadata
        p_proc = psutil.Process(proc.pid)
        launcher_create_time = p_proc.create_time()
        launcher_exe = p["executable"]
    except Exception as e:
        # Popen succeeded but identity metadata capture failed: clean up immediately to prevent untracked orphans
        if proc is not None:
            try:
                kill_process_tree(proc.pid)
            except Exception as kill_err:
                logger.error(f"清理孤儿进程 PID {proc.pid} 失败: {safe_error_detail(str(kill_err))}")
        logger.error(f"启动实例 {profile_name} 失败: {safe_error_detail(str(e))}")
        raise HTTPException(status_code=500, detail=safe_error_detail(f"拉起子进程失败: {e}"))

    launcher_exe_lower = os.path.basename(launcher_exe).lower()
    is_wrapper = launcher_exe_lower in ["cmd.exe", "powershell.exe", "pwsh.exe", "bash.exe", "sh.exe"]

    spec = get_service_spec_for_profile(
        profile_name,
        launcher_args=p.get("args", []),
        explicit_spec=p.get("managed_process"),
    )
    target_exe_names = spec["exe_names"]
    target_markers = spec["cmd_markers"]

    real_pid: int
    real_create_time: float
    real_exe_path: str
    redacted_cmdline: str

    if is_wrapper:
        disc_timeout = float(p.get("managed_process", {}).get("discover_timeout") or 15.0)
        disc_status, disc_proc, disc_err = discover_real_service(
            baseline_pids=baseline_pids,
            launcher_pid=proc.pid,
            expected_exe_names=target_exe_names,
            cmd_markers=target_markers,
            timeout=disc_timeout,
            poll_interval=0.5,
        )

        if disc_status != "found" or disc_proc is None:
            logger.error(f"未能唯一定位真实服务进程 ({disc_status}): {safe_error_detail(disc_err)}")
            try:
                kill_process_tree(proc.pid)
            except Exception as kill_err:
                logger.error(f"清理启动包装进程树 PID {proc.pid} 失败: {safe_error_detail(str(kill_err))}")
            raise HTTPException(
                status_code=500,
                detail=safe_error_detail(f"启动服务失败：未能唯一定位真实服务进程 ({disc_status}): {disc_err or '无详细信息'}"),
            )

        try:
            real_pid = disc_proc.pid
            real_create_time = disc_proc.create_time()
            try:
                real_exe_path = disc_proc.exe()
            except Exception:
                real_exe_path = disc_proc.name()
            try:
                raw_command_line = " ".join(disc_proc.cmdline())
                redacted_cmdline = redact_command_line(raw_command_line)
            except Exception as cmd_err:
                raise RuntimeError(f"无法读取真实服务命令行: {cmd_err}") from cmd_err
        except Exception as meta_err:
            logger.error(f"获取真实服务进程元数据异常: {safe_error_detail(str(meta_err))}")
            try:
                kill_process_tree(proc.pid)
            except Exception:
                pass
            raise HTTPException(status_code=500, detail=safe_error_detail(f"获取真实服务进程元数据失败: {meta_err}"))
    else:
        real_pid = proc.pid
        real_create_time = launcher_create_time
        real_exe_path = launcher_exe
        try:
            raw_command_line = " ".join(proc.args if isinstance(proc.args, list) else [str(proc.args)])
            redacted_cmdline = redact_command_line(raw_command_line)
        except Exception:
            redacted_cmdline = ""

    inst_id = f"inst_{real_pid}"
    # Effective labels: declared launch params (roles) override static profile metadata,
    # so the dashboard card always reflects what the instance was actually started with.
    context_size_label = p.get("context_size")
    if param_roles.get("context_size"):
        context_size_label = format_context_size_label(param_roles["context_size"])
    kv_quant_label = p.get("kv_quant")
    effective_kv_label = format_kv_quant_label(param_roles.get("kv_k"), param_roles.get("kv_v"))
    if effective_kv_label:
        kv_quant_label = effective_kv_label

    with state_manager.lock:
        state = state_manager.load_state()
        # State record NEVER saves raw command_line, only redacted
        state.setdefault("instances", {})[inst_id] = {
            "profile": profile_name,
            "name": p.get("name", profile_name),
            "pid": real_pid,
            "create_time": real_create_time,
            "executable": real_exe_path,
            "gpu": target_gpu_key,
            "gpu_name": gpu_info.get("name", target_gpu_key),
            "started_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "process_role": p.get("managed_process", {}).get("process_role") or p.get("managed_process", {}).get("role"),
            "command_line_redacted": redacted_cmdline,
            "launcher_pid": proc.pid if is_wrapper else None,
            "launcher_create_time": launcher_create_time if is_wrapper else None,
            "launcher_executable": launcher_exe if is_wrapper else None,
            "model_id": p.get("model_id"),
            "context_size": context_size_label,
            "kv_quant": kv_quant_label,
            "launch_params": param_effective or None,
            "port": resolve_profile_port(p),
        }
        state_manager.save_state_atomic(state)

    logger.info(f"已显式拉起实例: {inst_id} (PID: {real_pid}) 绑定显卡 {target_gpu_key}")
    return inst_id, real_pid, (param_effective or None)


def _profile_for_script(profile_id: str) -> Dict[str, Any]:
    """Load a profile for script access without accepting client paths."""
    cfg = get_current_config()
    profiles = cfg.get("profiles", {})
    if not isinstance(profiles, dict) or profile_id not in profiles:
        raise HTTPException(status_code=404, detail=safe_error_detail(f"未找到 Profile: {profile_id}"))
    profile = profiles[profile_id]
    if not isinstance(profile, dict):
        raise HTTPException(status_code=400, detail="Profile 配置格式无效")
    return profile


def _script_response(profile_id: str, document: Any) -> ScriptResponse:
    """Convert an internal script document into the path-free API shape."""
    if document is None:
        return ScriptResponse(profile_id=profile_id, content="", editable=False)
    hints: Optional[List[Dict[str, Any]]] = None
    try:
        parsed = parse_script_launch_hints(document.content)
        hints = parsed or None
    except Exception:
        hints = None
    return ScriptResponse(
        profile_id=profile_id,
        filename=document.filename,
        language=document.language,
        content=document.content,
        revision=document.revision,
        editable=document.editable,
        launch_param_hints=hints,
    )


def _raise_script_http_error(error: ScriptError) -> None:
    """Map controlled-script failures to safe HTTP errors."""
    if isinstance(error, ScriptConflictError):
        # The revision is safe to expose and lets clients recover without
        # revealing the server-side filename or absolute path.
        raise HTTPException(
            status_code=409,
            detail={"message": "脚本文件已被外部修改", "current_revision": error.current_revision},
        ) from error
    if isinstance(error, ScriptNotFoundError):
        status_code = 404
    elif isinstance(error, (ScriptReferenceError, ScriptNotRegularFileError)):
        status_code = 400
    elif isinstance(error, (ScriptTooLargeError, ScriptEncodingError)):
        status_code = 422
    elif isinstance(error, ScriptSaveError):
        status_code = 500
    else:
        status_code = 500
    raise HTTPException(status_code=status_code, detail=safe_error_detail(str(error))) from error


# 2b. Controlled script read/write (path comes only from Profile args)
@app.get("/api/profiles/{profile_id}/script", response_model=ScriptResponse)
def get_profile_script(profile_id: str):
    """Read the sole .cmd/.bat referenced by a configured profile."""
    profile = _profile_for_script(profile_id)
    try:
        return _script_response(profile_id, read_script(profile))
    except ScriptError as error:
        _raise_script_http_error(error)


@app.put("/api/profiles/{profile_id}/script", response_model=ScriptSaveResponse)
def put_profile_script(profile_id: str, req: ScriptSaveRequest):
    """Atomically update only the configured profile script."""
    profile = _profile_for_script(profile_id)
    expected_revision = req.get_expected_revision()
    if expected_revision is None:
        raise HTTPException(status_code=422, detail="保存脚本需要 revision")
    try:
        document = save_script(profile, req.content, expected_revision)
        return ScriptSaveResponse(
            profile_id=profile_id,
            filename=document.filename,
            language=document.language,
            content=document.content,
            revision=document.revision,
            editable=document.editable,
        )
    except ScriptError as error:
        _raise_script_http_error(error)


# 2c. Delete profile configuration entry
@app.delete("/api/profiles/{profile_id}", response_model=DeleteProfileResponse)
def delete_profile_endpoint(profile_id: str):
    """Atomically remove a profile entry from runtimes.json if not actively running."""
    cfg = get_current_config()
    profiles = cfg.get("profiles", {})
    if not isinstance(profiles, dict) or profile_id not in profiles:
        raise HTTPException(status_code=404, detail=safe_error_detail(f"未找到 Profile: {profile_id}"))

    # Verify no alive managed instance is currently running this profile
    state = state_manager.load_state()
    for inst_id, inst in state.get("instances", {}).items():
        if inst.get("profile") == profile_id and not is_legacy_wrapper_state(inst):
            identity_status, _ = check_process_identity(inst.get("pid", 0), inst.get("create_time", 0))
            if identity_status in ("match", "error"):
                raise HTTPException(
                    status_code=409,
                    detail=safe_error_detail(
                        f"Profile '{profile_id}' 当前有受管实例正在运行或状态检查异常 (PID: {inst.get('pid')})，请先关闭实例后再删除配置"
                    ),
                )

    try:
        delete_profile_config(CONFIG_FILE, profile_id)
        logger.info(f"已删除 Profile 配置: {profile_id}")
        return DeleteProfileResponse(
            status="success",
            message=f"已成功删除 Profile '{profile_id}' 的配置项",
            profile_id=profile_id,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail=safe_error_detail(f"未找到 Profile: {profile_id}"))
    except Exception as exc:
        logger.error(f"删除 Profile 配置失败: {exc}")
        raise HTTPException(status_code=500, detail=safe_error_detail("删除 Profile 配置失败")) from exc


# 2d. Profile group management (persisted in runtimes.json)
@app.post("/api/groups", response_model=GroupsResponse)
def create_group_endpoint(req: CreateGroupRequest):
    """Create a new profile group in runtimes.json."""
    try:
        groups = create_group_config(CONFIG_FILE, req.name)
        return GroupsResponse(status="success", message=f"已新建分组「{req.name.strip()}」", groups=groups)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=safe_error_detail(str(exc))) from exc
    except Exception as exc:
        logger.error(f"新建分组失败: {exc}")
        raise HTTPException(status_code=500, detail=safe_error_detail("新建分组失败")) from exc


@app.put("/api/groups/order", response_model=GroupsResponse)
def reorder_groups_endpoint(req: ReorderGroupsRequest):
    """Update display order of profile groups in runtimes.json."""
    try:
        groups = reorder_groups_config(CONFIG_FILE, req.groups)
        return GroupsResponse(status="success", message="已更新分组排序", groups=groups)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=safe_error_detail(str(exc))) from exc
    except Exception as exc:
        logger.error(f"更新分组排序失败: {exc}")
        raise HTTPException(status_code=500, detail=safe_error_detail("更新分组排序失败")) from exc


@app.patch("/api/groups/{group_name}", response_model=GroupsResponse)
def rename_group_endpoint(group_name: str, req: RenameGroupRequest):
    """Rename a profile group and migrate assigned profiles."""
    try:
        groups = rename_group_config(CONFIG_FILE, group_name, req.new_name)
        return GroupsResponse(
            status="success",
            message=f"已将分组「{group_name}」重命名为「{req.new_name.strip()}」",
            groups=groups,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=safe_error_detail(str(exc.args[0]))) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=safe_error_detail(str(exc))) from exc
    except Exception as exc:
        logger.error(f"重命名分组失败: {exc}")
        raise HTTPException(status_code=500, detail=safe_error_detail("重命名分组失败")) from exc


@app.delete("/api/groups/{group_name}", response_model=GroupsResponse)
def delete_group_endpoint(group_name: str):
    """Delete a profile group and unassign its profiles (profiles are kept)."""
    try:
        groups, unassigned = delete_group_config(CONFIG_FILE, group_name)
        return GroupsResponse(
            status="success",
            message=f"已删除分组「{group_name}」，{unassigned} 个预设已移至未分组",
            groups=groups,
            unassigned_count=unassigned,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=safe_error_detail(str(exc.args[0]))) from exc
    except Exception as exc:
        logger.error(f"删除分组失败: {exc}")
        raise HTTPException(status_code=500, detail=safe_error_detail("删除分组失败")) from exc


@app.patch("/api/profiles/{profile_id}/group", response_model=AssignProfileGroupResponse)
def assign_profile_group_endpoint(profile_id: str, req: AssignProfileGroupRequest):
    """Manually assign or clear a profile's group in runtimes.json."""
    try:
        category, groups = assign_profile_group_config(CONFIG_FILE, profile_id, req.category)
        msg = f"已将预设归入分组「{category}」" if category else "已将该预设设为未分组"
        return AssignProfileGroupResponse(
            status="success",
            message=msg,
            profile_id=profile_id,
            category=category,
            groups=groups,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=safe_error_detail(str(exc.args[0]))) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=safe_error_detail(str(exc))) from exc
    except Exception as exc:
        logger.error(f"更新预设分组失败: {exc}")
        raise HTTPException(status_code=500, detail=safe_error_detail("更新预设分组失败")) from exc


@app.patch("/api/profiles/{profile_id}/launch-defaults", response_model=SaveProfileLaunchDefaultsResponse)
def save_profile_launch_defaults_endpoint(profile_id: str, req: SaveProfileLaunchDefaultsRequest):
    """Persist updated default GPU and launch_params defaults into runtimes.json for reuse on next launch."""
    try:
        result = save_profile_launch_defaults_config(
            CONFIG_FILE,
            profile_id,
            default_gpu=req.default_gpu,
            params=req.params,
        )
        return SaveProfileLaunchDefaultsResponse(
            status="success",
            message="已保存为默认启动参数",
            profile_id=result["profile_id"],
            default_gpu=result["default_gpu"],
            params_saved=result["params_saved"],
            context_size=result["context_size"],
            kv_quant=result["kv_quant"],
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=safe_error_detail(str(exc.args[0]))) from exc
    except (ValueError, LaunchParamError) as exc:
        raise HTTPException(status_code=400, detail=safe_error_detail(str(exc))) from exc
    except Exception as exc:
        logger.error(f"保存默认启动参数失败: {exc}")
        raise HTTPException(status_code=500, detail=safe_error_detail("保存默认启动参数失败")) from exc


# 3. Explicitly launch an instance (Legacy route)
@app.post("/api/instances/start", response_model=StartResponse)
def start_instance(req: StartRequest):
    inst_id, real_pid, params_applied = _internal_start_profile(
        req.profile,
        req.gpu,
        force_clean_port=req.force_clean_port,
        expected_port_pid=req.expected_port_pid,
        params=req.params,
    )
    return StartResponse(status="success", instance_id=inst_id, pid=real_pid, params_applied=params_applied)


# Core internal stop logic shared by legacy and v1 APIs
def _internal_stop_instance_by_id(instance_id: str) -> StopResponse:
    with state_manager.lock:
        state = state_manager.load_state()
        instances = state.get("instances", {})
        if instance_id not in instances:
            raise HTTPException(status_code=404, detail="未找到该实例记录")

        inst = instances[instance_id]

        # Check if legacy wrapper-only record
        if is_legacy_wrapper_state(inst):
            logger.warning(
                f"拒绝将旧版本包装记录作为真实服务终止: 实例 {instance_id}, PID {inst['pid']} 为 cmd.exe"
            )
            del instances[instance_id]
            state_manager.save_state_atomic(state)
            return StopResponse(
                status="stale_cleaned",
                instance_id=instance_id,
                exited=True,
                message="旧包装记录已清理；未终止未知的后台服务，请重新启动实例以建立真实服务 PID",
            )

        pid = inst["pid"]
        create_time = inst.get("create_time", 0)

        # 1. Check actual target process identity
        identity_status, proc = check_process_identity(pid, create_time)

        if identity_status == "error":
            raise HTTPException(
                status_code=500,
                detail=safe_error_detail(f"无法确认实例 {instance_id} 的进程身份，已保留状态记录"),
            )

        if identity_status == "mismatch":
            logger.warning(
                f"防误杀触发：实例 {instance_id} 的 PID {pid} 已被其他进程复用，仅清理过期状态"
            )
            del instances[instance_id]
            state_manager.save_state_atomic(state)
            return StopResponse(
                status="stale_cleaned",
                instance_id=instance_id,
                exited=True,
                message="检测到 PID 已被其他程序复用，为防误杀已跳过终止操作，并清理了过期记录",
            )

        if identity_status == "not_found":
            l_pid = inst.get("launcher_pid")
            l_ctime = inst.get("launcher_create_time")
            if l_pid and l_ctime:
                l_status, l_proc = check_process_identity(l_pid, l_ctime)
                if l_status == "error":
                    raise HTTPException(status_code=500, detail=safe_error_detail(f"无法确认启动器 PID {l_pid} 身份，状态记录已保留"))
                if l_status == "match":
                    launcher_result = kill_process_tree(l_pid)
                    if launcher_result.returncode != 0:
                        detail = launcher_result.stderr.strip() or launcher_result.stdout.strip() or f"退出码 {launcher_result.returncode}"
                        raise HTTPException(status_code=500, detail=safe_error_detail(f"启动器 PID {l_pid} 终止失败，状态记录已保留: {detail}"))
                    if not wait_process_exit(l_proc, max_attempts=4, interval=0.25):
                        raise HTTPException(status_code=409, detail=safe_error_detail(f"启动器 PID {l_pid} 未确认退出，状态记录已保留"))

            del instances[instance_id]
            state_manager.save_state_atomic(state)
            return StopResponse(
                status="stale_cleaned",
                instance_id=instance_id,
                exited=True,
                message="受管进程已提前退出，已清理过期状态记录",
            )

        # Identity status is "match": targeted process termination of actual target first
        logger.info(f"执行真实服务进程终止: 实例 {instance_id}, PID {pid}")
        res = kill_process_tree(pid)
        if res.returncode != 0:
            detail = res.stderr.strip() or res.stdout.strip() or f"退出码 {res.returncode}"
            logger.error(f"终止实例 {instance_id} 失败: {safe_error_detail(detail)}")
            raise HTTPException(
                status_code=500,
                detail=safe_error_detail(f"实例 {instance_id} 的终止命令失败，状态记录已保留: {detail}"),
            )

        # Give up to 15s for large VRAM/RAM unpinning in Windows kernel
        exited_cleanly = wait_process_exit(proc, max_attempts=30, interval=0.5)

        if not exited_cleanly:
            raise HTTPException(
                status_code=409,
                detail=safe_error_detail(f"实例 {instance_id} 在终止请求后仍未确认退出，状态记录已保留"),
            )

        l_pid = inst.get("launcher_pid")
        l_ctime = inst.get("launcher_create_time")
        if l_pid and l_ctime:
            l_status, l_proc = check_process_identity(l_pid, l_ctime)
            if l_status == "error":
                raise HTTPException(status_code=500, detail=safe_error_detail(f"无法确认启动器 PID {l_pid} 身份，状态记录已保留"))
            if l_status == "match":
                logger.info(f"清理启动器包装进程 PID {l_pid}")
                launcher_result = kill_process_tree(l_pid)
                if launcher_result.returncode != 0:
                    detail = launcher_result.stderr.strip() or launcher_result.stdout.strip() or f"退出码 {launcher_result.returncode}"
                    raise HTTPException(status_code=500, detail=safe_error_detail(f"启动器 PID {l_pid} 终止失败，状态记录已保留: {detail}"))
                if not wait_process_exit(l_proc, max_attempts=12, interval=0.25):
                    raise HTTPException(status_code=409, detail=safe_error_detail(f"启动器 PID {l_pid} 未确认退出，状态记录已保留"))

        del instances[instance_id]
        state_manager.save_state_atomic(state)

    return StopResponse(
        status="success",
        instance_id=instance_id,
        exited=True,
        message=f"实例 {inst.get('name', instance_id)} 已停止并清理状态记录",
    )


# 4. Explicitly stop a managed instance (Legacy route)
@app.post("/api/instances/{instance_id}/stop", response_model=StopResponse)
def stop_instance(instance_id: str):
    return _internal_stop_instance_by_id(instance_id)


# ==========================================
# Stable /api/v1 Routes (Explicit Safe Contract)
# ==========================================

@app.get("/api/v1/profiles", response_model=V1ProfilesResponse)
def v1_list_profiles():
    """List available profiles with safe metadata only, sorted alphabetically."""
    cfg = get_current_config()
    profiles_data: List[V1ProfileSummary] = []
    for profile_id, p in cfg.get("profiles", {}).items():
        kind = infer_runtime_kind(p)
        profiles_data.append(
            V1ProfileSummary(
                profile_id=profile_id,
                name=p.get("name", profile_id),
                runtime_kind=kind,
                default_gpu=p.get("default_gpu"),
            )
        )
    profiles_data.sort(key=lambda item: (str(item.name or item.profile_id).strip().lower(), item.profile_id.lower()))
    return V1ProfilesResponse(profiles=profiles_data)


@app.get("/api/v1/profiles/{profile_id}/status", response_model=V1ProfileStatusResponse)
def v1_get_profile_status(profile_id: str):
    """Get stable, safe status for a specific profile."""
    return get_profile_live_status(profile_id)


@app.post("/api/v1/profiles/{profile_id}/start", response_model=V1ProfileStatusResponse)
def v1_start_profile(profile_id: str, req: Optional[V1StartRequest] = None):
    """Start profile and return safe status."""
    target_gpu = req.gpu if req else None
    force_clean = req.force_clean_port if req else False
    expected_pid = req.expected_port_pid if req else None
    start_params = req.params if req else None
    _internal_start_profile(
        profile_id,
        target_gpu,
        force_clean_port=force_clean,
        expected_port_pid=expected_pid,
        params=start_params,
    )
    return get_profile_live_status(profile_id)


@app.post("/api/v1/profiles/{profile_id}/stop", response_model=V1ProfileStatusResponse)
def v1_stop_profile(profile_id: str):
    """Stop profile and return safe status."""
    cfg = get_current_config()
    if profile_id not in cfg.get("profiles", {}):
        raise HTTPException(status_code=404, detail=safe_error_detail(f"未找到 Profile: {profile_id}"))

    state = state_manager.load_state()
    instances = state.get("instances", {})

    target_inst_id = None
    for k, inst in instances.items():
        if inst.get("profile") == profile_id:
            target_inst_id = k
            break

    if target_inst_id:
        _internal_stop_instance_by_id(target_inst_id)

    return get_profile_live_status(profile_id)


if __name__ == "__main__":
    import uvicorn

    # Default secure binding on 127.0.0.1:8000
    uvicorn.run(app, host="127.0.0.1", port=8000)
