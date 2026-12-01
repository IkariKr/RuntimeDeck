"""Configuration loader for RuntimeDeck."""

import json
import logging
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from runtime_deck.launch_params import (
    format_context_size_label,
    format_kv_quant_label,
    resolve_launch_params,
)
from runtime_deck.models import AppConfig

logger = logging.getLogger("ai_dashboard")

_CONFIG_LOCK = threading.RLock()
_MAX_GROUP_NAME_LEN = 40
_RESERVED_GROUP_NAMES = frozenset({"未分组"})


def sort_profiles(profiles: Dict[str, Any]) -> Dict[str, Any]:
    """Sort profiles dictionary by profile display name (case-insensitive), then key."""
    if not isinstance(profiles, dict):
        return profiles

    def _sort_key(item: tuple[str, Any]) -> tuple[str, str]:
        key, val = item
        name = ""
        if isinstance(val, dict):
            name = str(val.get("name") or key).strip()
        else:
            name = str(key).strip()
        return (name.lower(), str(key).lower())

    return dict(sorted(profiles.items(), key=_sort_key))


def load_raw_config(config_path: Path) -> Dict[str, Any]:
    """Load raw dict from runtimes.json, returning empty structure on failure."""
    with _CONFIG_LOCK:
        if not config_path.exists():
            return {"gpus": {}, "profiles": {}}
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict) and "profiles" in data and isinstance(data["profiles"], dict):
                    data["profiles"] = sort_profiles(data["profiles"])
                return data
        except Exception as e:
            logger.error(f"Failed to read config file {config_path}: {e}")
            return {"gpus": {}, "profiles": {}}


def load_app_config(config_path: Path) -> AppConfig:
    """Load typed AppConfig from runtimes.json."""
    raw = load_raw_config(config_path)
    try:
        return AppConfig.model_validate(raw)
    except Exception as e:
        logger.error(f"Config validation error for {config_path}: {e}")
        return AppConfig()


def save_raw_config(config_path: Path, config: Dict[str, Any]) -> None:
    """Atomically save raw config dict to runtimes.json with retry on Windows file lock conflicts."""
    with _CONFIG_LOCK:
        dir_path = config_path.parent
        dir_path.mkdir(parents=True, exist_ok=True)
        temp_name = None
        try:
            to_save = dict(config)
            if "profiles" in to_save and isinstance(to_save["profiles"], dict):
                to_save["profiles"] = sort_profiles(to_save["profiles"])

            with tempfile.NamedTemporaryFile("w", dir=dir_path, delete=False, encoding="utf-8") as tf:
                temp_name = tf.name
                json.dump(to_save, tf, ensure_ascii=False, indent=2)

            # On Windows, antivirus or parallel readers may briefly hold read handles.
            # Retry replacement with brief backoff.
            max_attempts = 10
            for attempt in range(max_attempts):
                try:
                    os.replace(temp_name, config_path)
                    temp_name = None
                    break
                except OSError as exc:
                    if attempt == max_attempts - 1:
                        raise exc
                    time.sleep(0.01 * (attempt + 1))
        except Exception as e:
            logger.error(f"Failed to save config file {config_path}: {e}")
            raise e
        finally:
            if temp_name:
                for _ in range(5):
                    try:
                        if os.path.exists(temp_name):
                            os.remove(temp_name)
                        break
                    except OSError:
                        time.sleep(0.02)


def delete_profile_config(config_path: Path, profile_id: str) -> Dict[str, Any]:
    """Atomically delete a profile entry from runtimes.json, returning updated config."""
    with _CONFIG_LOCK:
        config = load_raw_config(config_path)
        profiles = config.get("profiles", {})
        if not isinstance(profiles, dict) or profile_id not in profiles:
            raise KeyError(f"未找到 Profile: {profile_id}")
        del profiles[profile_id]
        config["profiles"] = profiles
        save_raw_config(config_path, config)
        return config


def normalize_group_name(raw: Any) -> str:
    """Validate and normalize a user-supplied group name."""
    if not isinstance(raw, str):
        raise ValueError("分组名称必须是字符串")
    cleaned = " ".join(raw.strip().split())
    if not cleaned:
        raise ValueError("分组名称不能为空")
    if len(cleaned) > _MAX_GROUP_NAME_LEN:
        raise ValueError(f"分组名称长度不能超过 {_MAX_GROUP_NAME_LEN} 个字符")
    if any(ord(ch) < 32 for ch in cleaned):
        raise ValueError("分组名称不能包含控制字符")
    if cleaned in _RESERVED_GROUP_NAMES:
        raise ValueError(f"分组名称 '{cleaned}' 为系统保留名称")
    return cleaned


def collect_config_groups(config: Dict[str, Any]) -> List[str]:
    """Return ordered, deduplicated group names combining explicit groups and profile categories."""
    groups: List[str] = []
    seen = set()
    raw_groups = config.get("groups")
    if isinstance(raw_groups, list):
        for item in raw_groups:
            if isinstance(item, str):
                name = item.strip()
                if name and name not in _RESERVED_GROUP_NAMES and name not in seen:
                    seen.add(name)
                    groups.append(name)

    profiles = config.get("profiles")
    if isinstance(profiles, dict):
        for prof in profiles.values():
            if not isinstance(prof, dict):
                continue
            cat = prof.get("category")
            if isinstance(cat, str):
                name = cat.strip()
                if name and name not in _RESERVED_GROUP_NAMES and name not in seen:
                    seen.add(name)
                    groups.append(name)
    return groups


def create_group_config(config_path: Path, name: str) -> List[str]:
    """Atomically append a new group to runtimes.json."""
    cleaned = normalize_group_name(name)
    with _CONFIG_LOCK:
        config = load_raw_config(config_path)
        groups = collect_config_groups(config)
        if cleaned in groups:
            raise ValueError(f"分组 '{cleaned}' 已存在")
        groups.append(cleaned)
        config["groups"] = groups
        save_raw_config(config_path, config)
        return groups


def rename_group_config(config_path: Path, old_name: str, new_name: str) -> List[str]:
    """Atomically rename an existing group and update all profiles assigned to it."""
    old_cleaned = old_name.strip() if isinstance(old_name, str) else ""
    new_cleaned = normalize_group_name(new_name)
    with _CONFIG_LOCK:
        config = load_raw_config(config_path)
        groups = collect_config_groups(config)
        if old_cleaned not in groups:
            raise KeyError(f"未找到分组: {old_cleaned}")
        if new_cleaned != old_cleaned and new_cleaned in groups:
            raise ValueError(f"分组 '{new_cleaned}' 已存在")

        updated_groups = [new_cleaned if g == old_cleaned else g for g in groups]
        profiles = config.get("profiles", {})
        if isinstance(profiles, dict):
            for prof in profiles.values():
                if isinstance(prof, dict) and str(prof.get("category") or "").strip() == old_cleaned:
                    prof["category"] = new_cleaned

        config["groups"] = updated_groups
        config["profiles"] = profiles
        save_raw_config(config_path, config)
        return updated_groups


def reorder_groups_config(config_path: Path, ordered_groups: List[str]) -> List[str]:
    """Atomically update the display order of groups in runtimes.json."""
    if not isinstance(ordered_groups, list):
        raise ValueError("groups 必须是数组")
    with _CONFIG_LOCK:
        config = load_raw_config(config_path)
        existing = collect_config_groups(config)
        existing_set = set(existing)
        next_order: List[str] = []
        seen = set()
        for item in ordered_groups:
            if not isinstance(item, str):
                continue
            name = item.strip()
            if name in existing_set and name not in seen:
                seen.add(name)
                next_order.append(name)
        for name in existing:
            if name not in seen:
                seen.add(name)
                next_order.append(name)
        config["groups"] = next_order
        save_raw_config(config_path, config)
        return next_order


def delete_group_config(config_path: Path, group_name: str) -> Tuple[List[str], int]:
    """Atomically delete a group and unassign any profiles belonging to it (profiles are preserved)."""
    target = group_name.strip() if isinstance(group_name, str) else ""
    with _CONFIG_LOCK:
        config = load_raw_config(config_path)
        groups = collect_config_groups(config)
        if target not in groups:
            raise KeyError(f"未找到分组: {target}")

        updated_groups = [g for g in groups if g != target]
        unassigned = 0
        profiles = config.get("profiles", {})
        if isinstance(profiles, dict):
            for prof in profiles.values():
                if isinstance(prof, dict) and str(prof.get("category") or "").strip() == target:
                    prof.pop("category", None)
                    unassigned += 1

        config["groups"] = updated_groups
        config["profiles"] = profiles
        save_raw_config(config_path, config)
        return updated_groups, unassigned


def assign_profile_group_config(
    config_path: Path,
    profile_id: str,
    category: Optional[str],
) -> Tuple[Optional[str], List[str]]:
    """Atomically assign or clear a profile's group category in runtimes.json."""
    cleaned: Optional[str] = None
    if category is not None and str(category).strip() != "":
        cleaned = normalize_group_name(str(category))

    with _CONFIG_LOCK:
        config = load_raw_config(config_path)
        profiles = config.get("profiles", {})
        if not isinstance(profiles, dict) or profile_id not in profiles:
            raise KeyError(f"未找到 Profile: {profile_id}")

        prof = profiles[profile_id]
        if not isinstance(prof, dict):
            raise ValueError(f"Profile '{profile_id}' 配置格式无效")

        groups = collect_config_groups(config)
        if cleaned is None:
            prof.pop("category", None)
        else:
            prof["category"] = cleaned
            if cleaned not in groups:
                groups.append(cleaned)

        config["groups"] = groups
        config["profiles"] = profiles
        save_raw_config(config_path, config)
        return cleaned, groups


def save_profile_launch_defaults_config(
    config_path: Path,
    profile_id: str,
    default_gpu: Optional[str] = None,
    params: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Atomically persist updated default_gpu and declared launch_params defaults to runtimes.json."""
    with _CONFIG_LOCK:
        config = load_raw_config(config_path)
        profiles = config.get("profiles", {})
        if not isinstance(profiles, dict) or profile_id not in profiles:
            raise KeyError(f"未找到 Profile: {profile_id}")

        prof = profiles[profile_id]
        if not isinstance(prof, dict):
            raise ValueError(f"Profile '{profile_id}' 配置格式无效")

        gpus = config.get("gpus", {})
        saved_gpu = prof.get("default_gpu")
        if default_gpu is not None and str(default_gpu).strip() != "":
            gpu_key = str(default_gpu).strip()
            if isinstance(gpus, dict) and gpus and gpu_key not in gpus:
                raise ValueError(f"未找到目标显卡配置: {gpu_key}")
            prof["default_gpu"] = gpu_key
            saved_gpu = gpu_key

        saved_params: Dict[str, str] = {}
        declared_schema = prof.get("launch_params")
        client_params = params or {}

        if isinstance(declared_schema, list) and declared_schema:
            _, _, effective, roles = resolve_launch_params(
                prof, client_params, profile_name=profile_id
            )
            saved_params = effective
            active_mode = effective.get("mode")
            for item in declared_schema:
                key = item.get("key")
                if key in effective:
                    item["default"] = effective[key]
                    if active_mode and isinstance(item.get("default_by_mode"), dict) and key != "mode":
                        item["default_by_mode"][active_mode] = effective[key]
            if roles.get("context_size"):
                prof["context_size"] = format_context_size_label(roles["context_size"])
            kv_label = format_kv_quant_label(roles.get("kv_k"), roles.get("kv_v"))
            if kv_label:
                prof["kv_quant"] = kv_label
        elif client_params:
            raise ValueError(f"Profile '{profile_id}' 未声明可保存的 launch_params")

        config["profiles"] = profiles
        save_raw_config(config_path, config)
        return {
            "profile_id": profile_id,
            "default_gpu": saved_gpu,
            "params_saved": saved_params,
            "context_size": prof.get("context_size"),
            "kv_quant": prof.get("kv_quant"),
        }


