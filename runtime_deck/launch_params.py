"""Declarative launch-parameter support for RuntimeDeck profiles.

A profile may declare ``launch_params``: a whitelist of form fields that the
dashboard renders below the profile selector before starting an instance.
Each declared field maps to exactly one environment variable passed to the
launcher process; the launcher script reads these variables and overrides its
built-in defaults (context size, KV cache quantization, ...).

Security posture: client-supplied values are validated strictly against the
declared schema.  Unknown keys, out-of-list options and malformed schema
entries are rejected, so a caller can never inject arbitrary environment
content through this path.
"""

from __future__ import annotations

import re
from typing import Any, Dict, Mapping, Optional, Tuple

_ENV_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
_KEY_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")

_ALLOWED_TYPES = frozenset({"select", "bool", "int"})
_ALLOWED_ROLES = frozenset({"context_size", "kv_k", "kv_v"})

_TRUE_TOKENS = frozenset({"1", "true", "yes", "on"})
_FALSE_TOKENS = frozenset({"0", "false", "no", "off"})


class LaunchParamError(ValueError):
    """Raised when the schema or the client payload fails validation."""


def _coerce_bool(key: str, raw: Any) -> bool:
    if isinstance(raw, bool):
        return raw
    token = str(raw).strip().lower()
    if token in _TRUE_TOKENS:
        return True
    if token in _FALSE_TOKENS:
        return False
    raise LaunchParamError(f"启动参数 {key} 需要布尔值 (1/0/true/false)，收到: {raw!r}")


def _validate_schema(profile_name: str, schema: Any, allow_flag: bool = False) -> None:
    if not isinstance(schema, list):
        raise LaunchParamError(f"Profile {profile_name} 的 launch_params 必须是数组")
    seen_keys = set()
    seen_envs = set()
    for item in schema:
        if not isinstance(item, dict):
            raise LaunchParamError(f"Profile {profile_name} 的 launch_params 项必须是对象")
        key = item.get("key")
        env = item.get("env")
        flag = item.get("flag")
        ptype = item.get("type", "select")
        if not isinstance(key, str) or not _KEY_NAME_RE.match(key):
            raise LaunchParamError(f"Profile {profile_name} 的参数 key 非法: {key!r} (需小写字母开头的 [a-z0-9_])")
        if flag:
            if not allow_flag:
                raise LaunchParamError(f"Profile {profile_name} 参数 {key} 不允许携带 flag（仅解析式 schema 支持）")
            if not flag.startswith("--"):
                raise LaunchParamError(f"Profile {profile_name} 参数 {key} 的 flag 非法: {flag!r}")
        elif not isinstance(env, str) or not _ENV_NAME_RE.match(env):
            raise LaunchParamError(f"Profile {profile_name} 参数 {key} 的 env 名非法: {env!r} (需大写字母开头的 [A-Z0-9_])")
        if ptype not in _ALLOWED_TYPES:
            raise LaunchParamError(f"Profile {profile_name} 参数 {key} 的 type 非法: {ptype!r} (可选 {sorted(_ALLOWED_TYPES)})")
        role = item.get("role")
        if role is not None and role not in _ALLOWED_ROLES:
            raise LaunchParamError(f"Profile {profile_name} 参数 {key} 的 role 非法: {role!r} (可选 {sorted(_ALLOWED_ROLES)})")
        if key in seen_keys:
            raise LaunchParamError(f"Profile {profile_name} 的 launch_params 存在重复的 key: {key}")
        if env:
            if env in seen_envs:
                raise LaunchParamError(f"Profile {profile_name} 的 launch_params 存在重复的 env: {env}")
            seen_envs.add(env)
        seen_keys.add(key)
        if ptype == "select":
            options = item.get("options")
            if not isinstance(options, list) or not options:
                raise LaunchParamError(f"Profile {profile_name} 参数 {key} (select) 必须提供非空 options 数组")
            default = item.get("default")
            if default is not None and default not in options:
                raise LaunchParamError(f"Profile {profile_name} 参数 {key} 的默认值 {default!r} 不在 options 中")
        elif ptype == "int":
            for bound in ("min", "max"):
                bv = item.get(bound)
                if bv is not None:
                    try:
                        int(bv)
                    except (TypeError, ValueError):
                        raise LaunchParamError(f"Profile {profile_name} 参数 {key} 的 {bound} 不是整数: {bv!r}")
            mn, mx = item.get("min"), item.get("max")
            if mn is not None and mx is not None and int(mn) > int(mx):
                raise LaunchParamError(f"Profile {profile_name} 参数 {key} 的 min 大于 max")


def resolve_launch_params(
    profile: Mapping[str, Any],
    params: Optional[Mapping[str, Any]],
    profile_name: str = "",
    schema_override: Optional[list] = None,
) -> Tuple[Dict[str, str], list, Dict[str, str], Dict[str, str]]:
    """Validate client params against a launch-param schema.

    The schema comes from ``schema_override`` if given, else the profile's
    declared ``launch_params``.  Each schema entry carries either ``env``
    (value injected as an environment variable) or ``flag`` (value appended
    to the launcher command line as ``<flag> <value>``; llama.cpp resolves
    repeated flags last-wins).

    Returns a tuple of:
      - ``env_overrides``: ``{env_name: value}`` to merge into the launcher env
      - ``extra_args``:    list of CLI tokens to append to the launcher command
      - ``effective``:     ``{key: value}`` of every resolved parameter
      - ``roles``:         ``{role: value}`` for schema entries declaring a role
    """
    schema = schema_override if schema_override is not None else profile.get("launch_params")
    if not schema:
        if params:
            raise LaunchParamError(f"Profile {profile_name or profile.get('name', '?')} 未声明 launch_params，不接受启动参数")
        return {}, [], {}, {}

    _validate_schema(profile_name or str(profile.get("name") or ""), schema, allow_flag=schema_override is not None)

    client_params: Mapping[str, Any] = params or {}
    unknown = sorted(str(k) for k in client_params.keys() - {item.get("key") for item in schema})
    if unknown:
        raise LaunchParamError(f"未声明的启动参数: {', '.join(unknown)}")

    env_overrides: Dict[str, str] = {}
    extra_args: list = []
    effective: Dict[str, str] = {}
    roles: Dict[str, str] = {}

    for item in schema:
        key = item["key"]
        ptype = item.get("type", "select")
        if ptype == "bool":
            raw = client_params.get(key)
            if raw is None:
                default_raw = item.get("default")
                value = _coerce_bool(key, default_raw if default_raw is not None else "0")
            else:
                value = _coerce_bool(key, raw)
            rendered = "1" if value else "0"
            effective[key] = rendered
            if item.get("flag"):
                extra_args.extend([item["flag"], rendered])
            elif item.get("env"):
                env_overrides[item["env"]] = rendered
        elif ptype == "int":
            raw = client_params.get(key)
            if raw is None:
                raw = item.get("default")
            if raw is None:
                continue
            try:
                n = int(str(raw).strip())
            except (TypeError, ValueError):
                raise LaunchParamError(f"启动参数 {key} 需要整数，收到: {raw!r}")
            mn, mx = item.get("min"), item.get("max")
            if mn is not None and n < int(mn):
                raise LaunchParamError(f"启动参数 {key} 不能小于 {mn}")
            if mx is not None and n > int(mx):
                raise LaunchParamError(f"启动参数 {key} 不能大于 {mx}")
            raw = str(n)
            effective[key] = raw
            if item.get("flag"):
                extra_args.extend([item["flag"], raw])
            elif item.get("env"):
                env_overrides[item["env"]] = raw
            if item.get("role"):
                roles[item["role"]] = raw
        else:  # select
            raw = client_params.get(key)
            if raw is None:
                raw = item.get("default")
            if raw is None:
                continue
            raw = str(raw)
            if raw not in item.get("options", []):
                raise LaunchParamError(
                    f"启动参数 {key} 的值 {raw!r} 不在允许列表 {item.get('options', [])} 中"
                )
            effective[key] = raw
            if item.get("flag"):
                extra_args.extend([item["flag"], raw])
            elif item.get("env"):
                env_overrides[item["env"]] = raw
            if item.get("role"):
                roles[item["role"]] = raw

    return env_overrides, extra_args, effective, roles


def format_context_size_label(raw: str) -> str:
    """Format a token count as the conventional ``64K``-style label."""
    try:
        n = int(str(raw).strip())
    except ValueError:
        return str(raw)
    if n > 0 and n % 1024 == 0:
        return f"{n // 1024}K"
    return str(n)


def format_kv_quant_label(kv_k: Optional[str], kv_v: Optional[str]) -> Optional[str]:
    """Compose the ``K Q8_0 / V Q4_0``-style label from resolved K/V parts."""
    parts = []
    if kv_k:
        parts.append(f"K {kv_k.upper()}")
    if kv_v:
        parts.append(f"V {kv_v.upper()}")
    return " / ".join(parts) if parts else None


# ---- Generic script parsing: auto-derive form hints from a launcher script ----

_KV_TYPES = ["f16", "bf16", "q8_0", "q5_1", "q5_0", "q4_1", "q4_0", "iq4_nl"]

# (flag, key, role, label) — flags offered as overridable launch params.
# --port is deliberately excluded: it participates in instance identity markers.
_KNOWN_FLAGS = [
    ("--ctx-size", "ctx_size", "context_size", "上下文 (tokens)"),
    ("--cache-type-k", "cache_type_k", "kv_k", "K 缓存量化"),
    ("--cache-type-v", "cache_type_v", "kv_v", "V 缓存量化"),
]

_LAUNCH_LINE_RE = re.compile(r"llama-server(\.exe)?", re.IGNORECASE)


def _resolve_batch_var(value: str, script_text: str) -> Optional[str]:
    """Resolve ``%VAR%`` to the default assigned by a ``set "VAR=..."`` line."""
    raw = value.strip()
    m = re.fullmatch(r"%([A-Za-z_][A-Za-z0-9_]*)%", raw)
    if not m:
        return raw
    var = m.group(1)
    sm = re.search(r'set "%s=([^"]*)"' % re.escape(var), script_text, re.IGNORECASE)
    if not sm:
        return None
    resolved = sm.group(1).strip()
    return resolved or None


def parse_script_launch_hints(script_text: str) -> list:
    """Derive launch-param form hints from a launcher Batch script.

    Returns schema entries (same shape as a profile's declared
    ``launch_params``, plus a ``flag`` field) for known llama.cpp flags found
    on the llama-server invocation line.  Returns an empty list when the
    script does not forward ``%*`` to the server (overrides would silently
    not apply) or when no known flag is present.
    """
    if not script_text or "%*" not in script_text:
        return []

    lines = script_text.splitlines()
    block: Optional[str] = None
    for i, line in enumerate(lines):
        # Candidate launcher lines: a literal llama-server reference or a %LLAMA%-style
        # executable variable (single-line invocation style).
        if "%LLAMA%" not in line and not _LAUNCH_LINE_RE.search(line):
            continue
        collected = [line]
        j = i
        while lines[j].rstrip().endswith("^") and j + 1 < len(lines):
            j += 1
            collected.append(lines[j])
        joined = " ".join(l.strip().rstrip("^").strip() for l in collected)
        # The invocation line carries model args; skip exe-assignment lines.
        if not re.search(r'(--model\s|"--model"|-m\s+"|"-m"|-m\s|%MODEL%|--models-preset)', joined):
            continue
        block = joined
        break
    if not block:
        return []

    entries = []
    for flag, key, role, label in _KNOWN_FLAGS:
        m = re.search(re.escape(flag) + r"\s+(\S+)", block)
        if not m:
            continue
        raw = _resolve_batch_var(m.group(1), script_text)
        if not raw:
            continue
        if key == "ctx_size":
            try:
                current = int(raw)
            except ValueError:
                continue
            entries.append({
                "key": key, "label": label, "flag": flag, "type": "int",
                "role": role, "min": 1024, "max": 262144, "default": str(current),
            })
        else:
            t = raw.lower()
            if t not in _KV_TYPES:
                continue
            entries.append({
                "key": key, "label": label, "flag": flag, "type": "select",
                "role": role, "options": list(_KV_TYPES), "default": t,
            })
    return entries
