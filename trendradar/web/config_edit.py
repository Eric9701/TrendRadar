# coding=utf-8
"""看板配置文件的读取、校验与保存。"""

from __future__ import annotations

import os
import re
import shutil
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import yaml

from trendradar.core.frequency import load_frequency_words


# 允许通过 API 编辑的文件（相对项目根目录）
EDITABLE_FILES: Dict[str, str] = {
    "config.yaml": "config/config.yaml",
    "frequency_words.txt": "config/frequency_words.txt",
    "timeline.yaml": "config/timeline.yaml",
    "ai_interests.txt": "config/ai_interests.txt",
    "default.opml": "config/rss/default.opml",
}

MAX_FILE_BYTES = 512_000


class ConfigEditError(Exception):
    """配置编辑错误，带 HTTP 状态码。"""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def is_edit_enabled() -> bool:
    return os.environ.get("CONFIG_EDIT_ENABLED", "true").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )


def resolve_config_path(root: Path, file_id: str) -> Path:
    root = root.resolve()
    rel = EDITABLE_FILES.get(file_id)
    # 允许编辑 config/rss/*.opml
    if not rel and (file_id.endswith(".opml") or file_id.startswith("rss/")):
        name = file_id[4:] if file_id.startswith("rss/") else file_id
        if "/" in name or "\\" in name or ".." in name:
            raise ConfigEditError(f"非法 OPML 路径: {file_id}", 400)
        rel = f"config/rss/{name}"
    if not rel:
        raise ConfigEditError(f"不可编辑的文件: {file_id}", 404)
    path = (root / rel).resolve()
    expected_parent = (root / "config").resolve()
    try:
        path.relative_to(expected_parent)
    except ValueError as e:
        raise ConfigEditError("非法路径", 403) from e
    return path


def _path_writable(path: Path) -> bool:
    target = path if path.exists() else path.parent
    return target.exists() and os.access(target, os.W_OK)


def list_editable_files(root: Path) -> List[Dict[str, Any]]:
    root = root.resolve()
    items = []
    seen = set()

    def add_item(file_id: str, rel: str) -> None:
        if file_id in seen:
            return
        seen.add(file_id)
        path = root / rel
        writable = _path_writable(path) and is_edit_enabled()
        stat = path.stat() if path.exists() else None
        items.append(
            {
                "id": file_id,
                "path": rel,
                "exists": path.exists(),
                "writable": writable,
                "size": stat.st_size if stat else 0,
                "modified_at": datetime.fromtimestamp(stat.st_mtime).isoformat()
                if stat
                else None,
            }
        )

    for file_id, rel in EDITABLE_FILES.items():
        add_item(file_id, rel)

    rss_dir = root / "config" / "rss"
    if rss_dir.exists():
        for opml in sorted(rss_dir.glob("*.opml")):
            add_item(opml.name, f"config/rss/{opml.name}")

    return items


def read_config_file(root: Path, file_id: str) -> Dict[str, Any]:
    root = root.resolve()
    path = resolve_config_path(root, file_id)
    content = path.read_text(encoding="utf-8") if path.exists() else ""
    return {
        "id": file_id,
        "path": str(path.relative_to(root)),
        "content": content,
        "writable": _path_writable(path) and is_edit_enabled(),
        "size": len(content.encode("utf-8")),
        "exists": path.exists(),
    }


def validate_config_content(file_id: str, content: str) -> None:
    if len(content.encode("utf-8")) > MAX_FILE_BYTES:
        raise ConfigEditError(f"文件过大（上限 {MAX_FILE_BYTES // 1024}KB）")

    if file_id in ("config.yaml", "timeline.yaml"):
        try:
            yaml.safe_load(content)
        except yaml.YAMLError as e:
            raise ConfigEditError(f"YAML 语法错误: {e}") from e
        if file_id == "timeline.yaml":
            data = yaml.safe_load(content) or {}
            if not isinstance(data, dict):
                raise ConfigEditError("timeline.yaml 根节点必须是对象")

    elif file_id.endswith(".opml"):
        import xml.etree.ElementTree as ET

        try:
            ET.fromstring(content.encode("utf-8") if isinstance(content, str) else content)
        except ET.ParseError as e:
            raise ConfigEditError(f"OPML/XML 语法错误: {e}") from e

    elif file_id == "frequency_words.txt":
        tmp_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", suffix=".txt", delete=False, encoding="utf-8"
            ) as f:
                f.write(content)
                tmp_path = f.name
            load_frequency_words(tmp_path)
        except Exception as e:
            raise ConfigEditError(f"关键词配置错误: {e}") from e
        finally:
            if tmp_path and os.path.exists(tmp_path):
                os.unlink(tmp_path)


def save_config_file(
    root: Path, file_id: str, content: str, *, create_backup: bool = True
) -> Dict[str, Any]:
    root = root.resolve()
    if not is_edit_enabled():
        raise ConfigEditError("配置编辑已禁用（CONFIG_EDIT_ENABLED=false）", 403)

    validate_config_content(file_id, content)
    path = resolve_config_path(root, file_id)
    path.parent.mkdir(parents=True, exist_ok=True)

    backup_path: Optional[Path] = None
    if path.exists() and create_backup:
        ts = datetime.now().strftime("%Y%m%d-%H%M%S")
        backup_path = path.with_suffix(path.suffix + f".bak.{ts}")
        try:
            shutil.copy2(path, backup_path)
        except OSError as e:
            raise ConfigEditError(f"无法创建备份: {e}", 500) from e

    try:
        path.write_text(content, encoding="utf-8", newline="\n")
    except PermissionError as e:
        raise ConfigEditError(
            "无写入权限。Docker 用户请将 config 卷改为可写（去掉 :ro）",
            403,
        ) from e
    except OSError as e:
        raise ConfigEditError(f"保存失败: {e}", 500) from e

    stat = path.stat()
    return {
        "id": file_id,
        "path": str(path.relative_to(root)),
        "backup": str(backup_path.relative_to(root)) if backup_path else None,
        "size": stat.st_size,
        "modified_at": datetime.fromtimestamp(stat.st_mtime).isoformat(),
    }


def _dump_yaml(data: Dict[str, Any]) -> str:
    return yaml.dump(
        data,
        allow_unicode=True,
        default_flow_style=False,
        sort_keys=False,
        width=1000,
    )


def apply_config_patch(root: Path, patch: Dict[str, Any]) -> Dict[str, Any]:
    """结构化快捷修改（会重写 config.yaml，可能丢失注释与格式）。"""
    root = root.resolve()
    if not is_edit_enabled():
        raise ConfigEditError("配置编辑已禁用", 403)

    path = resolve_config_path(root, "config.yaml")
    if not path.exists():
        raise ConfigEditError("config.yaml 不存在", 404)

    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise ConfigEditError("config.yaml 格式异常")

    changed: List[str] = []

    if "platforms_enabled" in patch:
        raw.setdefault("platforms", {})["enabled"] = bool(patch["platforms_enabled"])
        changed.append("platforms.enabled")

    if "rss_enabled" in patch:
        raw.setdefault("rss", {})["enabled"] = bool(patch["rss_enabled"])
        changed.append("rss.enabled")

    for item in patch.get("platforms") or []:
        pid = item.get("id")
        if not pid:
            continue
        for p in raw.get("platforms", {}).get("sources") or []:
            if p.get("id") == pid and "enabled" in item:
                p["enabled"] = bool(item["enabled"])
                changed.append(f"platforms.sources.{pid}.enabled")

    for item in patch.get("rss_feeds") or []:
        fid = item.get("id")
        if not fid:
            continue
        for f in raw.get("rss", {}).get("feeds") or []:
            if f.get("id") == fid and "enabled" in item:
                f["enabled"] = bool(item["enabled"])
                changed.append(f"rss.feeds.{fid}.enabled")

    if "regions" in patch and isinstance(patch["regions"], dict):
        raw.setdefault("display", {}).setdefault("regions", {}).update(
            {k: bool(v) for k, v in patch["regions"].items()}
        )
        changed.append("display.regions")

    if "report_mode" in patch:
        raw.setdefault("report", {})["mode"] = str(patch["report_mode"])
        changed.append("report.mode")

    if "filter_method" in patch:
        raw.setdefault("filter", {})["method"] = str(patch["filter_method"])
        changed.append("filter.method")

    if "schedule_enabled" in patch:
        raw.setdefault("schedule", {})["enabled"] = bool(patch["schedule_enabled"])
        changed.append("schedule.enabled")

    if "schedule_preset" in patch:
        raw.setdefault("schedule", {})["preset"] = str(patch["schedule_preset"])
        changed.append("schedule.preset")

    if not changed:
        raise ConfigEditError("未包含可应用的修改项")

    content = _dump_yaml(raw)
    result = save_config_file(root, "config.yaml", content)
    result["changed"] = changed
    return result
