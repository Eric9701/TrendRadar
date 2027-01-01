# coding=utf-8
"""
OPML 订阅源解析

从 OPML 2.0 / 1.0 文件提取 RSS/Atom 源，供配置加载器合并到 rss.FEEDS。
"""

from __future__ import annotations

import hashlib
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple, Union
from urllib.parse import urlparse


def _local_tag(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[-1]
    return tag


def _attr(elem: ET.Element, *names: str) -> str:
    for name in names:
        val = elem.attrib.get(name)
        if val:
            return val.strip()
        # 兼容带命名空间的属性
        for key, value in elem.attrib.items():
            if _local_tag(key).lower() == name.lower() and value:
                return value.strip()
    return ""


def _slug_host(url: str) -> str:
    host = urlparse(url).netloc.lower()
    host = host[4:] if host.startswith("www.") else host
    host = re.sub(r"[^a-z0-9.-]+", "-", host).strip("-.")
    return host or "feed"


def make_feed_id(name: str, url: str, used: Set[str]) -> str:
    """生成稳定唯一的 feed id（基于 URL）。"""
    digest = hashlib.md5(url.encode("utf-8")).hexdigest()[:8]
    base = f"{_slug_host(url)}-{digest}"
    feed_id = base
    n = 2
    while feed_id in used:
        feed_id = f"{base}-{n}"
        n += 1
    used.add(feed_id)
    return feed_id


def _iter_rss_outlines(root: ET.Element) -> Iterable[ET.Element]:
    """递归遍历 outline，产出带 xmlUrl 的 RSS 节点。"""
    for elem in root.iter():
        if _local_tag(elem.tag).lower() != "outline":
            continue
        xml_url = _attr(elem, "xmlUrl", "xmlurl", "XMLURL")
        outline_type = _attr(elem, "type", "TYPE").lower()
        if not xml_url:
            continue
        # 有 xmlUrl 即视为订阅源；type 缺失时也接受
        if outline_type and outline_type not in ("rss", "atom", "feed"):
            # 少数 OPML 用 link 等类型但仍给 xmlUrl
            if not xml_url:
                continue
        yield elem


def parse_opml_file(path: Union[str, Path]) -> List[Dict[str, Any]]:
    """
    解析单个 OPML 文件为 feed 字典列表。

    返回字段：id, name, url, enabled, source_opml
    """
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(f"OPML 文件不存在: {path}")

    tree = ET.parse(path)
    root = tree.getroot()
    feeds: List[Dict[str, Any]] = []
    used_ids: Set[str] = set()
    seen_urls: Set[str] = set()

    for outline in _iter_rss_outlines(root):
        url = _attr(outline, "xmlUrl", "xmlurl", "XMLURL")
        if not url or url in seen_urls:
            continue
        seen_urls.add(url)

        name = (
            _attr(outline, "title", "text", "TEXT")
            or _attr(outline, "htmlUrl", "htmlurl")
            or url
        )
        # 可选自定义 id（非标准扩展）
        custom_id = _attr(outline, "id", "feedId", "feed_id")
        feed_id = custom_id if custom_id and custom_id not in used_ids else None
        if feed_id:
            used_ids.add(feed_id)
        else:
            feed_id = make_feed_id(name, url, used_ids)

        enabled_raw = _attr(outline, "enabled", "isEnabled").lower()
        enabled = enabled_raw not in ("false", "0", "no", "off") if enabled_raw else True

        max_age_raw = _attr(outline, "maxAgeDays", "max_age_days")
        max_age_days: Optional[int] = None
        if max_age_raw:
            try:
                max_age_days = int(max_age_raw)
            except ValueError:
                max_age_days = None

        feed: Dict[str, Any] = {
            "id": feed_id,
            "name": name,
            "url": url,
            "enabled": enabled,
            "source_opml": path.name,
        }
        if max_age_days is not None:
            feed["max_age_days"] = max_age_days
        html_url = _attr(outline, "htmlUrl", "htmlurl")
        if html_url:
            feed["html_url"] = html_url
        feeds.append(feed)

    return feeds


def _normalize_opml_entry(entry: Union[str, Dict[str, Any]]) -> Tuple[str, bool]:
    """将配置项规范为 (相对路径, 是否启用)。"""
    if isinstance(entry, str):
        return entry.strip(), True
    if not isinstance(entry, dict):
        raise TypeError(f"无效的 opml 配置项: {entry!r}")
    path = (entry.get("file") or entry.get("path") or "").strip()
    if not path:
        raise ValueError(f"opml 配置缺少 file/path: {entry}")
    enabled = entry.get("enabled", True)
    return path, bool(enabled)


def load_feeds_from_opml_files(
    opml_files: Optional[List[Union[str, Dict[str, Any]]]],
    config_dir: Union[str, Path] = "config",
    *,
    quiet: bool = False,
) -> List[Dict[str, Any]]:
    """
    按顺序加载多个 OPML，合并为 feed 列表（URL 去重，先出现者优先）。
    """
    if not opml_files:
        return []

    config_dir = Path(config_dir)
    merged: List[Dict[str, Any]] = []
    seen_urls: Set[str] = set()
    used_ids: Set[str] = set()

    for entry in opml_files:
        rel, enabled = _normalize_opml_entry(entry)
        if not enabled:
            if not quiet:
                print(f"[RSS] 跳过已禁用的 OPML: {rel}")
            continue

        path = Path(rel)
        if not path.is_absolute():
            path = config_dir / path
        path = path.resolve()

        try:
            feeds = parse_opml_file(path)
        except FileNotFoundError:
            if not quiet:
                print(f"[警告] OPML 文件不存在，已跳过: {path}")
            continue
        except ET.ParseError as e:
            if not quiet:
                print(f"[警告] OPML 解析失败，已跳过 {path}: {e}")
            continue

        added = 0
        for feed in feeds:
            url = feed["url"]
            if url in seen_urls:
                continue
            # 跨文件保证 id 唯一
            if feed["id"] in used_ids:
                feed["id"] = make_feed_id(feed["name"], url, used_ids)
            else:
                used_ids.add(feed["id"])
            seen_urls.add(url)
            merged.append(feed)
            added += 1

        if not quiet:
            print(f"[RSS] 已加载 OPML {path.name}: {added} 个源（文件共 {len(feeds)} 个）")

    return merged


def merge_feed_lists(
    *feed_lists: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """合并多组 feeds，按 URL 去重（前者优先）。"""
    merged: List[Dict[str, Any]] = []
    seen_urls: Set[str] = set()
    used_ids: Set[str] = set()
    for feeds in feed_lists:
        for feed in feeds or []:
            url = (feed.get("url") or "").strip()
            if not url or url in seen_urls:
                continue
            feed_id = (feed.get("id") or "").strip()
            if not feed_id or feed_id in used_ids:
                feed = dict(feed)
                feed["id"] = make_feed_id(feed.get("name") or "", url, used_ids)
            else:
                used_ids.add(feed_id)
            seen_urls.add(url)
            merged.append(feed)
    return merged
