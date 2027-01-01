# coding=utf-8
"""
集合看板业务逻辑

只读读取 config + SQLite，为前端提供集合快照与内容浏览数据。
"""

from __future__ import annotations

import os
import re
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import yaml

from trendradar import __version__
from trendradar.core.frequency import load_frequency_words, matches_word_groups, _word_matches
from trendradar.core.scheduler import Scheduler
from trendradar.report.helpers import calculate_rank_trend
from trendradar.storage.local import LocalStorageBackend
from trendradar.utils.time import DEFAULT_TIMEZONE, format_date_folder, get_configured_time
from trendradar.web.config_edit import (
    ConfigEditError,
    apply_config_patch,
    is_edit_enabled,
    list_editable_files,
    read_config_file,
    save_config_file as persist_config_file,
)


def _project_root() -> Path:
    env = os.environ.get("TRENDRADAR_ROOT", "").strip()
    if env:
        return Path(env).resolve()
    # trendradar/web/service.py → 仓库根目录
    return Path(__file__).resolve().parent.parent.parent


def _mask_secret(value: str) -> bool:
    """是否已配置（有非空值），不返回明文。"""
    return bool(value and str(value).strip())


class BoardService:
    """集合看板数据服务"""

    def __init__(self, project_root: Optional[Path] = None):
        self.root = Path(project_root) if project_root else _project_root()
        self.config_dir = self.root / "config"
        self.config_path = Path(
            os.environ.get("CONFIG_PATH", str(self.config_dir / "config.yaml"))
        )
        if not self.config_path.is_absolute():
            self.config_path = (self.root / self.config_path).resolve()
        self._raw_mtime: float = 0.0
        self._raw: Dict[str, Any] = {}
        # ThreadingHTTPServer 下 sqlite3 连接不能跨线程复用
        self._storage_lock = threading.RLock()

    def _new_storage(self) -> LocalStorageBackend:
        return LocalStorageBackend(
            data_dir=str(self._data_dir()),
            enable_txt=False,
            enable_html=False,
            timezone=self._timezone(),
        )

    @contextmanager
    def _storage_session(self):
        """线程安全的短生命周期存储会话（每次新建连接，用完关闭）。"""
        with self._storage_lock:
            storage = self._new_storage()
            try:
                yield storage
            finally:
                try:
                    storage.cleanup()
                except Exception:
                    pass

    def _get_storage(self) -> LocalStorageBackend:
        """仅应在 _storage_session / 持锁场景内使用。"""
        return self._new_storage()

    def _today(self) -> str:
        return format_date_folder(None, self._timezone())

    # ------------------------------------------------------------------
    # 配置加载
    # ------------------------------------------------------------------

    def _load_raw(self, force: bool = False) -> Dict[str, Any]:
        if not self.config_path.exists():
            raise FileNotFoundError(f"配置文件不存在: {self.config_path}")
        mtime = self.config_path.stat().st_mtime
        if not force and self._raw and mtime == self._raw_mtime:
            return self._raw
        with open(self.config_path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        self._raw = data
        self._raw_mtime = mtime
        return data

    def _timezone(self) -> str:
        raw = self._load_raw()
        return (
            os.environ.get("TIMEZONE", "").strip()
            or raw.get("app", {}).get("timezone")
            or DEFAULT_TIMEZONE
        )

    def _data_dir(self) -> Path:
        raw = self._load_raw()
        storage = raw.get("storage", {})
        local = storage.get("local", {})
        rel = local.get("data_dir", "output")
        path = Path(rel)
        if not path.is_absolute():
            path = self.root / path
        return path

    def _channel_status(self, raw: Dict[str, Any]) -> List[Dict[str, Any]]:
        """通知渠道配置状态（脱敏）。优先环境变量，其次 yaml。"""
        channels_cfg = raw.get("notification", {}).get("channels", {}) or {}

        def env_or(key: str, *yaml_keys: str) -> str:
            v = os.environ.get(key, "").strip()
            if v:
                return v
            node = channels_cfg
            for k in yaml_keys:
                if not isinstance(node, dict):
                    return ""
                node = node.get(k, "")
            return str(node or "").strip()

        checks = [
            ("feishu", "飞书", [_mask_secret(env_or("FEISHU_WEBHOOK_URL", "feishu", "webhook_url"))]),
            ("dingtalk", "钉钉", [_mask_secret(env_or("DINGTALK_WEBHOOK_URL", "dingtalk", "webhook_url"))]),
            ("wework", "企业微信", [_mask_secret(env_or("WEWORK_WEBHOOK_URL", "wework", "webhook_url"))]),
            (
                "telegram",
                "Telegram",
                [
                    _mask_secret(env_or("TELEGRAM_BOT_TOKEN", "telegram", "bot_token")),
                    _mask_secret(env_or("TELEGRAM_CHAT_ID", "telegram", "chat_id")),
                ],
            ),
            (
                "email",
                "邮件",
                [
                    _mask_secret(env_or("EMAIL_FROM", "email", "from")),
                    _mask_secret(env_or("EMAIL_PASSWORD", "email", "password")),
                    _mask_secret(env_or("EMAIL_TO", "email", "to")),
                ],
            ),
            (
                "ntfy",
                "ntfy",
                [
                    _mask_secret(env_or("NTFY_TOPIC", "ntfy", "topic")),
                ],
            ),
            ("bark", "Bark", [_mask_secret(env_or("BARK_URL", "bark", "url"))]),
            ("slack", "Slack", [_mask_secret(env_or("SLACK_WEBHOOK_URL", "slack", "webhook_url"))]),
            (
                "generic_webhook",
                "通用 Webhook",
                [_mask_secret(env_or("GENERIC_WEBHOOK_URL", "generic_webhook", "webhook_url"))],
            ),
        ]
        result = []
        for cid, name, flags in checks:
            result.append(
                {
                    "id": cid,
                    "name": name,
                    "configured": all(flags) if flags else False,
                }
            )
        return result

    def _keyword_groups_summary(self) -> Dict[str, Any]:
        words_path = self.config_dir / "frequency_words.txt"
        try:
            groups, filters, global_filters = load_frequency_words(str(words_path))
        except FileNotFoundError:
            return {"total_groups": 0, "groups": [], "global_filters": 0}

        summary = []
        for g in groups:
            summary.append(
                {
                    "key": g.get("group_key", ""),
                    "display_name": g.get("display_name") or g.get("group_key", ""),
                    "normal": [
                        w.get("display_name") or w.get("word", "")
                        for w in g.get("normal", [])
                    ],
                    "required": [
                        w.get("display_name") or w.get("word", "")
                        for w in g.get("required", [])
                    ],
                    "max_count": g.get("max_count"),
                }
            )
        return {
            "total_groups": len(summary),
            "groups": summary,
            "global_filters": len(global_filters),
            "group_filters": len(filters),
        }

    def _ai_interests_preview(self, raw: Dict[str, Any]) -> Dict[str, Any]:
        ai_filter = raw.get("ai_filter", {}) or {}
        interests_file = ai_filter.get("interests_file") or "ai_interests.txt"
        path = self.config_dir / interests_file
        if not path.exists():
            custom = self.config_dir / "custom" / "ai" / interests_file
            path = custom if custom.exists() else path
        text = ""
        if path.exists():
            text = path.read_text(encoding="utf-8").strip()
        lines = [ln for ln in text.splitlines() if ln.strip() and not ln.strip().startswith("#")]
        return {
            "file": interests_file,
            "exists": path.exists(),
            "line_count": len(lines),
            "preview": "\n".join(lines[:8]),
        }

    def _timeline_meta(self, raw: Dict[str, Any]) -> Dict[str, Any]:
        schedule = raw.get("schedule", {}) or {}
        enabled = schedule.get("enabled", False)
        if os.environ.get("SCHEDULE_ENABLED", "").strip().lower() in ("true", "1"):
            enabled = True
        elif os.environ.get("SCHEDULE_ENABLED", "").strip().lower() in ("false", "0"):
            enabled = False
        preset = os.environ.get("SCHEDULE_PRESET", "").strip() or schedule.get(
            "preset", "always_on"
        )

        timeline_path = self.config_dir / "timeline.yaml"
        timeline_data: Dict[str, Any] = {}
        if timeline_path.exists():
            with open(timeline_path, "r", encoding="utf-8") as f:
                timeline_data = yaml.safe_load(f) or {}

        preset_info = {}
        presets = timeline_data.get("presets", {}) or {}
        if preset in presets:
            p = presets[preset]
            preset_info = {
                "name": p.get("name", preset),
                "description": p.get("description", ""),
            }
        elif preset == "custom":
            custom = timeline_data.get("custom", {}) or {}
            preset_info = {
                "name": custom.get("name", "自定义"),
                "description": custom.get("description", ""),
            }

        return {
            "enabled": bool(enabled),
            "preset": preset,
            "preset_info": preset_info,
            "_timeline_data": timeline_data,
            "_schedule": {"enabled": bool(enabled), "preset": preset},
        }

    # ------------------------------------------------------------------
    # 对外 API
    # ------------------------------------------------------------------

    def health(self) -> Dict[str, Any]:
        data_dir = self._data_dir()
        news_dir = data_dir / "news"
        db_ok = news_dir.exists()
        dates = self.list_dates()
        return {
            "ok": True,
            "version": __version__,
            "timezone": self._timezone(),
            "project_root": str(self.root),
            "config_path": str(self.config_path),
            "data_dir": str(data_dir),
            "db_readable": db_ok,
            "available_dates": len(dates),
            "today": self._today(),
            "config_edit_enabled": is_edit_enabled(),
        }

    def get_config_view(self) -> Dict[str, Any]:
        raw = self._load_raw(force=True)
        platforms_cfg = raw.get("platforms", {}) or {}
        sources = platforms_cfg.get("sources", []) or []
        from trendradar.core.loader import _load_rss_config

        rss_loaded = _load_rss_config(
            raw, config_dir=str(self.config_dir), quiet=True
        )
        feeds = rss_loaded.get("FEEDS", []) or []
        report = raw.get("report", {}) or {}
        display = raw.get("display", {}) or {}
        regions = display.get("regions", {}) or {}
        standalone = display.get("standalone", {}) or {}
        filt = raw.get("filter", {}) or {}
        ai_filter = raw.get("ai_filter", {}) or {}
        storage = raw.get("storage", {}) or {}
        timeline = self._timeline_meta(raw)

        return {
            "app": {
                "timezone": self._timezone(),
                "show_version_update": raw.get("app", {}).get("show_version_update", True),
                "version": __version__,
            },
            "sources": {
                "platforms_enabled": platforms_cfg.get("enabled", True),
                "platforms": [
                    {
                        "id": p.get("id", ""),
                        "name": p.get("name", p.get("id", "")),
                        "enabled": p.get("enabled", True),
                        "expected_domain": p.get("expected_domain", ""),
                    }
                    for p in sources
                ],
                "rss_enabled": rss_loaded.get("ENABLED", True),
                "rss_freshness": {
                    "enabled": rss_loaded.get("FRESHNESS_FILTER", {}).get("ENABLED", True),
                    "max_age_days": rss_loaded.get("FRESHNESS_FILTER", {}).get("MAX_AGE_DAYS", 3),
                },
                "rss_opml_files": rss_loaded.get("OPML_FILES", []),
                "rss_feeds": [
                    {
                        "id": f.get("id", ""),
                        "name": f.get("name", f.get("id", "")),
                        "url": f.get("url", ""),
                        "enabled": f.get("enabled", True),
                        "max_age_days": f.get("max_age_days"),
                        "source_opml": f.get("source_opml", ""),
                    }
                    for f in feeds
                ],
            },
            "filter": {
                "method": filt.get("method", "keyword"),
                "priority_sort_enabled": filt.get("priority_sort_enabled", True),
                "keywords": self._keyword_groups_summary(),
                "ai": {
                    "min_score": ai_filter.get("min_score", 0.7),
                    "batch_size": ai_filter.get("batch_size", 200),
                    "interests": self._ai_interests_preview(raw),
                },
            },
            "report": {
                "mode": report.get("mode", "current"),
                "display_mode": report.get("display_mode", "keyword"),
                "rank_threshold": report.get("rank_threshold", 5),
                "sort_by_position_first": report.get("sort_by_position_first", False),
                "max_news_per_keyword": report.get("max_news_per_keyword", 0),
            },
            "display": {
                "region_order": display.get("region_order", []),
                "regions": {
                    "hotlist": regions.get("hotlist", True),
                    "new_items": regions.get("new_items", False),
                    "rss": regions.get("rss", True),
                    "standalone": regions.get("standalone", False),
                    "ai_analysis": regions.get("ai_analysis", True),
                },
                "standalone": {
                    "platforms": standalone.get("platforms", []),
                    "rss_feeds": standalone.get("rss_feeds", []),
                    "max_items": standalone.get("max_items", 20),
                },
            },
            "schedule": {
                "enabled": timeline["enabled"],
                "preset": timeline["preset"],
                "preset_info": timeline["preset_info"],
            },
            "notification": {
                "enabled": raw.get("notification", {}).get("enabled", True),
                "channels": self._channel_status(raw),
            },
            "storage": {
                "backend": storage.get("backend", "auto"),
                "formats": storage.get("formats", {}),
                "data_dir": str(self._data_dir()),
                "retention_days": storage.get("local", {}).get("retention_days", 0),
            },
            "edit": {
                "enabled": is_edit_enabled(),
                "files": list_editable_files(self.root),
            },
        }

    def get_collection(self) -> Dict[str, Any]:
        cfg = self.get_config_view()
        runtime = self.get_runtime()
        schedule_today = self.get_schedule_today()

        platforms = cfg["sources"]["platforms"]
        feeds = cfg["sources"]["rss_feeds"]
        p_on = sum(1 for p in platforms if p.get("enabled", True))
        f_on = sum(1 for f in feeds if f.get("enabled", True))
        method = cfg["filter"]["method"]
        channels_on = sum(1 for c in cfg["notification"]["channels"] if c["configured"])

        summary = (
            f"热榜 {p_on} 开 / RSS {f_on} 开 · 筛选 {method} · "
            f"报告 {cfg['report']['mode']} · "
            f"调度 {cfg['schedule']['preset'] if cfg['schedule']['enabled'] else '关闭'} · "
            f"通知渠道 {channels_on}"
        )

        preview = self._content_preview(cfg)

        return {
            "summary": summary,
            "config": cfg,
            "runtime": runtime,
            "schedule_today": schedule_today,
            "preview": preview,
        }

    def _content_preview(self, cfg: Dict[str, Any]) -> Dict[str, Any]:
        dates = self.list_dates()
        today = self._today()
        date = today if today in dates else (dates[0] if dates else today)
        try:
            hotlist = self.get_content(
                date=date,
                region="hotlist",
                group_by=cfg["report"].get("display_mode", "keyword"),
                limit=5,
            )
            rss = self.get_content(date=date, region="rss", group_by="platform", limit=5)
            return {
                "date": date,
                "hotlist_groups": (hotlist.get("groups") or [])[:3],
                "hotlist_total": hotlist.get("pagination", {}).get("total", 0),
                "rss_total": rss.get("pagination", {}).get("total", 0),
                "new_count": hotlist.get("meta", {}).get("new_count", 0),
            }
        except Exception as e:
            return {
                "date": date,
                "error": str(e),
                "hotlist_groups": [],
                "hotlist_total": 0,
                "rss_total": 0,
                "new_count": 0,
            }

    def list_dates(self) -> List[str]:
        data_dir = self._data_dir()
        dates: Set[str] = set()
        for kind in ("news", "rss"):
            d = data_dir / kind
            if not d.exists():
                continue
            for f in d.glob("*.db"):
                m = re.match(r"^(\d{4}-\d{2}-\d{2})\.db$", f.name)
                if m:
                    dates.add(m.group(1))
        return sorted(dates, reverse=True)

    def get_runtime(self, date: Optional[str] = None) -> Dict[str, Any]:
        date = date or self._today()
        with self._storage_session() as storage:
            crawl_times = storage.get_crawl_times(date) or []
            news = storage.get_latest_crawl_data(date)
            platform_count = len(news.items) if news and news.items else 0
            total_items = news.get_total_count() if news else 0

        html_index = self._data_dir() / "index.html"
        html_dated = self._data_dir() / "html" / date
        html_available = html_index.exists() or html_dated.exists()

        return {
            "date": date,
            "last_crawl_time": crawl_times[-1] if crawl_times else None,
            "crawl_times": crawl_times,
            "crawl_count": len(crawl_times),
            "platforms_in_latest": platform_count,
            "items_in_latest": total_items,
            "storage_backend": "local",
            "html_report_available": html_available,
            "html_paths": {
                "latest": "/index.html" if html_index.exists() else None,
                "dated": f"/html/{date}/" if html_dated.exists() else None,
            },
        }

    def get_schedule_today(self) -> Dict[str, Any]:
        raw = self._load_raw()
        timeline_meta = self._timeline_meta(raw)
        tz = self._timezone()
        now = get_configured_time(tz)
        report_mode = raw.get("report", {}).get("mode", "current")

        bands: List[Dict[str, Any]] = []
        current: Dict[str, Any] = {
            "period_key": None,
            "period_name": None,
            "collect": True,
            "analyze": True,
            "push": True,
            "is_silent": False,
        }

        if not timeline_meta["enabled"]:
            return {
                "enabled": False,
                "preset": timeline_meta["preset"],
                "now": now.strftime("%H:%M"),
                "weekday": now.isoweekday(),
                "bands": [],
                "current": current,
                "message": "调度未启用，全天按默认采集/分析/推送",
            }

        try:
            with self._storage_session() as storage:
                scheduler = Scheduler(
                    schedule_config=timeline_meta["_schedule"],
                    timeline_data=timeline_meta["_timeline_data"],
                    storage_backend=storage,
                    get_time_func=lambda: get_configured_time(tz),
                    fallback_report_mode=report_mode,
                )
                resolved = scheduler.resolve()
                current = {
                    "period_key": resolved.period_key,
                    "period_name": resolved.period_name or "静默期 / 默认",
                    "collect": resolved.collect,
                    "analyze": resolved.analyze,
                    "push": resolved.push,
                    "report_mode": resolved.report_mode,
                    "is_silent": resolved.period_key is None,
                    "day_plan": resolved.day_plan,
                }

                periods = scheduler.timeline.get("periods", {}) or {}
                for key, p in periods.items():
                    bands.append(
                        {
                            "key": key,
                            "name": p.get("name", key),
                            "start": p.get("start", ""),
                            "end": p.get("end", ""),
                            "collect": p.get("collect", True),
                            "analyze": p.get("analyze", False),
                            "push": p.get("push", False),
                            "active": key == resolved.period_key,
                        }
                    )
        except Exception as e:
            return {
                "enabled": True,
                "preset": timeline_meta["preset"],
                "now": now.strftime("%H:%M"),
                "weekday": now.isoweekday(),
                "bands": [],
                "current": current,
                "error": str(e),
            }

        return {
            "enabled": True,
            "preset": timeline_meta["preset"],
            "preset_info": timeline_meta["preset_info"],
            "now": now.strftime("%H:%M"),
            "weekday": now.isoweekday(),
            "bands": bands,
            "current": current,
        }

    # ------------------------------------------------------------------
    # 内容浏览
    # ------------------------------------------------------------------

    def get_content(
        self,
        date: Optional[str] = None,
        region: str = "hotlist",
        group_by: str = "keyword",
        q: str = "",
        platforms: Optional[List[str]] = None,
        new_only: bool = False,
        limit: int = 100,
        offset: int = 0,
    ) -> Dict[str, Any]:
        raw = self._load_raw()
        cfg_view = self.get_config_view()
        date = date or self._today()
        region = (region or "hotlist").strip().lower()
        group_by = group_by if group_by in ("keyword", "platform") else "keyword"
        q = (q or "").strip().lower()
        platform_filter: Optional[Set[str]] = set(platforms) if platforms else None
        limit = max(1, min(int(limit or 100), 500))
        offset = max(0, int(offset or 0))

        regions_cfg = cfg_view["display"]["regions"]

        meta = {
            "date": date,
            "timezone": self._timezone(),
            "filter_method": cfg_view["filter"]["method"],
            "report_mode": cfg_view["report"]["mode"],
            "display_mode": group_by,
            "region": region,
            "crawl_times": [],
            "new_count": 0,
            "generated_at": get_configured_time(self._timezone()).isoformat(),
        }

        if region == "ai_analysis":
            html_info = self.get_runtime(date).get("html_paths", {})
            return {
                "meta": meta,
                "context": {
                    "regions_enabled": [k for k, v in regions_cfg.items() if v],
                    "regions_previewed": ["ai_analysis"],
                    "note": "AI 分析结果嵌入 HTML 报告，看板提供入口跳转",
                },
                "groups": [],
                "ai_analysis": {
                    "embedded_in_html": True,
                    "html_paths": html_info,
                },
                "pagination": {"total": 0, "limit": limit, "offset": offset},
            }

        with self._storage_session() as storage:
            meta["crawl_times"] = storage.get_crawl_times(date) or []
            if region == "rss":
                groups, total, new_count = self._build_rss_groups(
                    storage, date, group_by, q, platform_filter, new_only, raw
                )
            elif region == "standalone":
                groups, total, new_count = self._build_standalone_groups(
                    storage, date, q, platform_filter, cfg_view
                )
            elif region == "new_items":
                groups, total, new_count = self._build_new_items_groups(
                    storage, date, q, platform_filter, raw
                )
            else:
                # hotlist / all → 热榜筛选结果
                groups, total, new_count = self._build_hotlist_groups(
                    storage, date, group_by, q, platform_filter, new_only, raw, cfg_view
                )

        meta["new_count"] = new_count

        # 分页：按组展平后切，再重组会丢结构；这里对每个组内 items 做全局扁平分页更简单
        flat: List[Tuple[str, str, Dict]] = []
        for g in groups:
            for item in g.get("items", []):
                flat.append((g["key"], g["label"], item))
        page_flat = flat[offset : offset + limit]
        regroup: Dict[str, Dict[str, Any]] = {}
        for key, label, item in page_flat:
            if key not in regroup:
                regroup[key] = {"key": key, "label": label, "count": 0, "items": []}
            regroup[key]["items"].append(item)
        # 保留原组顺序与完整 count
        count_map = {g["key"]: g["count"] for g in groups}
        label_map = {g["key"]: g["label"] for g in groups}
        ordered_keys = [g["key"] for g in groups if g["key"] in regroup]
        paged_groups = []
        for key in ordered_keys:
            paged_groups.append(
                {
                    "key": key,
                    "label": label_map.get(key, key),
                    "count": count_map.get(key, len(regroup[key]["items"])),
                    "items": regroup[key]["items"],
                }
            )

        enabled = [k for k, v in regions_cfg.items() if v]
        return {
            "meta": meta,
            "context": {
                "regions_enabled": enabled,
                "regions_previewed": [region],
                "region_enabled_in_config": regions_cfg.get(
                    region if region != "all" else "hotlist", True
                ),
            },
            "groups": paged_groups,
            "pagination": {"total": total, "limit": limit, "offset": offset},
        }

    def _news_to_maps(self, news) -> Tuple[Dict, Dict, Dict]:
        if not news or not news.items:
            return {}, {}, {}
        all_results = {}
        id_to_name = dict(news.id_to_name or {})
        title_info = {}
        for source_id, items in news.items.items():
            all_results[source_id] = {}
            title_info[source_id] = {}
            for item in items:
                all_results[source_id][item.title] = {
                    "ranks": item.ranks or [item.rank],
                    "url": item.url or "",
                    "mobileUrl": item.mobile_url or "",
                }
                title_info[source_id][item.title] = {
                    "first_time": item.first_time or item.crawl_time,
                    "last_time": item.last_time or item.crawl_time,
                    "count": item.count,
                    "ranks": item.ranks or [item.rank],
                    "url": item.url or "",
                    "mobileUrl": item.mobile_url or "",
                    "rank_timeline": item.rank_timeline or [],
                }
                if source_id not in id_to_name:
                    id_to_name[source_id] = item.source_name or source_id
        return all_results, id_to_name, title_info

    def _detect_new_title_set(self, storage, date: str) -> Dict[str, Set[str]]:
        """尽可能检测新增标题：用最新批次 vs 全日数据差集近似。"""
        latest = storage.get_latest_crawl_data(date)
        all_data = storage.get_today_all_data(date)
        if not latest or not latest.items:
            return {}
        if not all_data or storage.is_first_crawl_today(date):
            return {
                sid: {it.title for it in items}
                for sid, items in latest.items.items()
            }
        # 出现次数为 1 且 last_time 等于最新 crawl 的视为新增
        crawl_times = storage.get_crawl_times(date) or []
        latest_time = crawl_times[-1] if crawl_times else ""
        result: Dict[str, Set[str]] = {}
        for sid, items in all_data.items.items():
            for it in items:
                if it.count == 1 and (
                    not latest_time
                    or (it.first_time or "") == latest_time
                    or (it.last_time or "") == latest_time
                ):
                    result.setdefault(sid, set()).add(it.title)
        return result

    def _match_groups_for_title(
        self, title: str, word_groups, filter_words, global_filters
    ) -> List[str]:
        if not matches_word_groups(title, word_groups, filter_words, global_filters):
            return []
        if len(word_groups) == 1 and word_groups[0].get("group_key") == "全部新闻":
            return [word_groups[0]["group_key"]]

        title_lower = title.lower()
        matched = []
        for group in word_groups:
            required = group.get("required") or []
            normal = group.get("normal") or []
            if required and not all(_word_matches(r, title_lower) for r in required):
                continue
            if normal and not any(_word_matches(n, title_lower) for n in normal):
                continue
            if not required and not normal:
                continue
            matched.append(group["group_key"])
        return matched

    def _item_dict(
        self,
        title: str,
        source_id: str,
        id_to_name: Dict,
        info: Dict,
        is_new: bool,
        cross_platforms: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        ranks = info.get("ranks") or []
        timeline = info.get("rank_timeline") or []
        trend = calculate_rank_trend(rank_timeline=timeline, ranks=ranks)
        rank = ranks[0] if ranks else 0
        return {
            "title": title,
            "url": info.get("url", ""),
            "mobile_url": info.get("mobileUrl", ""),
            "platform_id": source_id,
            "platform_name": id_to_name.get(source_id, source_id),
            "rank": rank,
            "ranks": ranks,
            "trend": trend,
            "count": info.get("count", 1),
            "first_time": info.get("first_time", ""),
            "last_time": info.get("last_time", ""),
            "is_new": is_new,
            "platforms": cross_platforms or [source_id],
        }

    def _build_hotlist_groups(
        self, storage, date, group_by, q, platform_filter, new_only, raw, cfg_view
    ):
        news = storage.get_today_all_data(date)
        all_results, id_to_name, title_info = self._news_to_maps(news)
        new_map = self._detect_new_title_set(storage, date)

        words_path = self.config_dir / "frequency_words.txt"
        try:
            word_groups, filter_words, global_filters = load_frequency_words(str(words_path))
        except FileNotFoundError:
            word_groups, filter_words, global_filters = (
                [{"group_key": "全部新闻", "normal": [], "required": [], "display_name": "全部新闻"}],
                [],
                [],
            )

        # 标题 → 出现平台（跨平台）
        title_platforms: Dict[str, List[str]] = {}
        for sid, titles in all_results.items():
            for t in titles:
                title_platforms.setdefault(t, []).append(sid)

        bucket: Dict[str, Dict[str, Any]] = {}
        seen_keys: Set[str] = set()  # 去重：同一标题在同一分组只留一次（跨平台合并）
        new_count = 0

        for source_id, titles in all_results.items():
            if platform_filter and source_id not in platform_filter:
                continue
            for title, _data in titles.items():
                info = title_info.get(source_id, {}).get(title, _data)
                is_new = title in new_map.get(source_id, set())
                if is_new:
                    new_count += 1
                if new_only and not is_new:
                    continue
                if q and q not in title.lower():
                    continue

                matched = self._match_groups_for_title(
                    title, word_groups, filter_words, global_filters
                )
                if not matched:
                    continue

                if group_by == "platform":
                    keys = [source_id]
                    labels = {source_id: id_to_name.get(source_id, source_id)}
                else:
                    keys = matched
                    labels = {
                        g["group_key"]: (g.get("display_name") or g["group_key"])
                        for g in word_groups
                    }

                for key in keys:
                    dedupe = f"{key}::{title}"
                    if dedupe in seen_keys:
                        continue
                    seen_keys.add(dedupe)
                    if key not in bucket:
                        bucket[key] = {
                            "key": key,
                            "label": labels.get(key, key),
                            "count": 0,
                            "items": [],
                        }
                    bucket[key]["items"].append(
                        self._item_dict(
                            title,
                            source_id,
                            id_to_name,
                            info,
                            is_new,
                            title_platforms.get(title, [source_id]),
                        )
                    )
                    bucket[key]["count"] += 1

        groups = sorted(bucket.values(), key=lambda g: g["count"], reverse=True)
        for g in groups:
            g["items"].sort(key=lambda x: (x.get("rank") or 999, x["title"]))
        total = sum(g["count"] for g in groups)
        return groups, total, new_count

    def _build_rss_groups(self, storage, date, group_by, q, platform_filter, new_only, raw):
        rss = storage.get_rss_data(date)
        if not rss or not rss.items:
            return [], 0, 0

        new_map = storage.detect_new_rss_items(rss) if hasattr(storage, "detect_new_rss_items") else {}
        # detect returns feed_id -> list of RSSItem
        new_titles: Dict[str, Set[str]] = {}
        if isinstance(new_map, dict):
            for fid, items in new_map.items():
                new_titles[fid] = {getattr(it, "title", it) if not isinstance(it, str) else it for it in items}

        words_path = self.config_dir / "frequency_words.txt"
        try:
            word_groups, filter_words, global_filters = load_frequency_words(str(words_path))
        except FileNotFoundError:
            word_groups, filter_words, global_filters = (
                [{"group_key": "全部新闻", "normal": [], "required": [], "display_name": "全部"}],
                [],
                [],
            )

        id_to_name = dict(rss.id_to_name or {})
        bucket: Dict[str, Dict[str, Any]] = {}
        new_count = 0

        for feed_id, items in rss.items.items():
            if platform_filter and feed_id not in platform_filter:
                continue
            feed_name = id_to_name.get(feed_id, feed_id)
            for it in items:
                title = it.title
                is_new = title in new_titles.get(feed_id, set())
                if is_new:
                    new_count += 1
                if new_only and not is_new:
                    continue
                if q and q not in title.lower():
                    continue

                # RSS 也走关键词筛选（与推送一致）；无词组则全部显示
                matched = self._match_groups_for_title(
                    title, word_groups, filter_words, global_filters
                )
                if word_groups and word_groups[0].get("group_key") != "全部新闻" and not matched:
                    # 若配置了词组但未匹配，仍可在看板选择显示——保持与推送一致：跳过
                    continue
                if not matched:
                    matched = [feed_id if group_by == "platform" else "RSS"]

                if group_by == "platform":
                    keys = [feed_id]
                    label_map = {feed_id: feed_name}
                else:
                    keys = matched
                    label_map = {
                        g["group_key"]: (g.get("display_name") or g["group_key"])
                        for g in word_groups
                    }
                    label_map.setdefault("RSS", "RSS")

                for key in keys:
                    if key not in bucket:
                        bucket[key] = {
                            "key": key,
                            "label": label_map.get(key, key),
                            "count": 0,
                            "items": [],
                        }
                    bucket[key]["items"].append(
                        {
                            "title": title,
                            "url": it.url or "",
                            "mobile_url": "",
                            "platform_id": feed_id,
                            "platform_name": feed_name,
                            "rank": 0,
                            "ranks": [],
                            "trend": None,
                            "count": 1,
                            "first_time": it.published_at or "",
                            "last_time": it.published_at or "",
                            "is_new": is_new,
                            "platforms": [feed_id],
                            "summary": (it.summary or "")[:200],
                        }
                    )
                    bucket[key]["count"] += 1

        groups = sorted(bucket.values(), key=lambda g: g["count"], reverse=True)
        total = sum(g["count"] for g in groups)
        return groups, total, new_count

    def _build_standalone_groups(self, storage, date, q, platform_filter, cfg_view):
        standalone = cfg_view["display"]["standalone"]
        max_items = standalone.get("max_items") or 0
        want_platforms = set(standalone.get("platforms") or [])
        want_rss = set(standalone.get("rss_feeds") or [])
        if platform_filter:
            want_platforms &= platform_filter
            want_rss &= platform_filter

        groups = []
        total = 0

        news = storage.get_today_all_data(date)
        all_results, id_to_name, title_info = self._news_to_maps(news)
        for sid in want_platforms:
            titles = all_results.get(sid, {})
            items = []
            for title, _data in titles.items():
                if q and q not in title.lower():
                    continue
                info = title_info.get(sid, {}).get(title, _data)
                items.append(self._item_dict(title, sid, id_to_name, info, False))
            items.sort(key=lambda x: x.get("rank") or 999)
            if max_items > 0:
                items = items[:max_items]
            if items:
                groups.append(
                    {
                        "key": sid,
                        "label": id_to_name.get(sid, sid),
                        "count": len(items),
                        "items": items,
                    }
                )
                total += len(items)

        rss = storage.get_rss_data(date)
        if rss and rss.items:
            id_to_name_r = dict(rss.id_to_name or {})
            for fid in want_rss:
                feed_items = rss.items.get(fid, [])
                items = []
                for it in feed_items:
                    if q and q not in it.title.lower():
                        continue
                    items.append(
                        {
                            "title": it.title,
                            "url": it.url or "",
                            "mobile_url": "",
                            "platform_id": fid,
                            "platform_name": id_to_name_r.get(fid, fid),
                            "rank": 0,
                            "ranks": [],
                            "trend": None,
                            "count": 1,
                            "first_time": it.published_at or "",
                            "last_time": it.published_at or "",
                            "is_new": False,
                            "platforms": [fid],
                            "summary": (it.summary or "")[:200],
                        }
                    )
                if max_items > 0:
                    items = items[:max_items]
                if items:
                    groups.append(
                        {
                            "key": fid,
                            "label": id_to_name_r.get(fid, fid),
                            "count": len(items),
                            "items": items,
                        }
                    )
                    total += len(items)

        return groups, total, 0

    def _build_new_items_groups(self, storage, date, q, platform_filter, raw):
        news = storage.get_today_all_data(date)
        all_results, id_to_name, title_info = self._news_to_maps(news)
        new_map = self._detect_new_title_set(storage, date)
        bucket: Dict[str, Dict[str, Any]] = {}
        new_count = 0
        for sid, titles in new_map.items():
            if platform_filter and sid not in platform_filter:
                continue
            for title in titles:
                if q and q not in title.lower():
                    continue
                info = title_info.get(sid, {}).get(title) or all_results.get(sid, {}).get(title) or {}
                new_count += 1
                if sid not in bucket:
                    bucket[sid] = {
                        "key": sid,
                        "label": id_to_name.get(sid, sid),
                        "count": 0,
                        "items": [],
                    }
                bucket[sid]["items"].append(
                    self._item_dict(title, sid, id_to_name, info, True)
                )
                bucket[sid]["count"] += 1
        groups = sorted(bucket.values(), key=lambda g: g["count"], reverse=True)
        return groups, new_count, new_count

    # ------------------------------------------------------------------
    # 配置编辑
    # ------------------------------------------------------------------

    def config_edit_enabled(self) -> bool:
        return is_edit_enabled()

    def list_config_files(self) -> List[Dict[str, Any]]:
        return list_editable_files(self.root)

    def get_config_file(self, file_id: str) -> Dict[str, Any]:
        return read_config_file(self.root, file_id)

    def save_config_file(self, file_id: str, content: str) -> Dict[str, Any]:
        result = persist_config_file(self.root, file_id, content)
        self._raw_mtime = 0.0
        self._raw = {}
        return result

    def patch_config(self, patch: Dict[str, Any]) -> Dict[str, Any]:
        result = apply_config_patch(self.root, patch)
        self._raw_mtime = 0.0
        self._raw = {}
        return result
