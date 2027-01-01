(() => {
  const app = document.getElementById("app");
  const footerMeta = document.getElementById("footer-meta");
  const btnRefresh = document.getElementById("btn-refresh");

  const state = {
    collection: null,
    config: null,
    dates: [],
    today: "",
    contentQuery: {
      date: "",
      datePinned: false, // 用户手动选日期 / URL 指定后才锁定，否则优先今天
      region: "hotlist",
      group_by: "keyword",
      q: "",
      new_only: false,
      limit: 100,
      offset: 0,
    },
    content: null,
    edit: {
      files: [],
      editEnabled: false,
      currentFile: "config.yaml",
      content: "",
      original: "",
      message: "",
      messageType: "",
    },
  };

  function route() {
    const hash = location.hash.replace(/^#\/?/, "") || "";
    const [page, qs] = hash.split("?");
    const params = new URLSearchParams(qs || "");
    return { page: page || "overview", params };
  }

  function setNav(page) {
    document.querySelectorAll(".nav a").forEach((a) => {
      a.classList.toggle("active", a.dataset.nav === page);
    });
  }

  async function api(path, options = {}) {
    const res = await fetch(`/api/${path}`, {
      cache: "no-store",
      ...options,
      headers: {
        "Content-Type": "application/json",
        ...(options.headers || {}),
      },
    });
    const text = await res.text();
    let data;
    try {
      data = text ? JSON.parse(text) : {};
    } catch {
      throw new Error(text || `HTTP ${res.status}`);
    }
    if (!res.ok) {
      throw new Error(data.error || text || `HTTP ${res.status}`);
    }
    return data;
  }

  async function apiPatch(patch) {
    return api("config/patch", {
      method: "POST",
      body: JSON.stringify({ patch }),
    });
  }

  async function saveConfigFile(fileId, content) {
    return api(`config/files/${encodeURIComponent(fileId)}`, {
      method: "PUT",
      body: JSON.stringify({ content }),
    });
  }

  function esc(s) {
    return String(s ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function trendIcon(t) {
    if (t === "up") return '<span class="trend up" title="上升">▲</span>';
    if (t === "down") return '<span class="trend down" title="下降">▼</span>';
    return '<span class="trend" title="持平">–</span>';
  }

  function tagOn(on) {
    return on
      ? '<span class="tag on">开</span>'
      : '<span class="tag off">关</span>';
  }

  async function loadBase() {
    const [collection, datesRes] = await Promise.all([
      api("collection"),
      api("dates"),
    ]);
    state.collection = collection.data;
    state.config = collection.data.config;
    state.dates = datesRes.dates || [];
    state.today = datesRes.today || "";
    state.contentQuery.date = resolveContentDate();
    const cfg = state.config;
    footerMeta.textContent = `v${cfg.app.version} · ${cfg.app.timezone} · ${state.today}`;
  }

  function resolveContentDate() {
    const dates = state.dates || [];
    const today = state.today || "";
    const preferredToday = dates.includes(today) ? today : dates[0] || today || "";
    const current = state.contentQuery.date;

    // 手动锁定的日期仍有效则保留；否则回落到今天 / 最近有数据日
    if (state.contentQuery.datePinned && current && dates.includes(current)) {
      return current;
    }
    // 未锁定，或锁定日期已不存在 → 优先今天
    state.contentQuery.datePinned = false;
    return preferredToday;
  }

  function renderOverview() {
    const c = state.collection;
    const cfg = c.config;
    const rt = c.runtime || {};
    const sch = c.schedule_today || {};
    const preview = c.preview || {};

    const channelsOn = (cfg.notification.channels || []).filter((x) => x.configured).length;
    const pOn = cfg.sources.platforms.filter((p) => p.enabled !== false).length;
    const fOn = cfg.sources.rss_feeds.filter((f) => f.enabled !== false).length;

    const bands = sch.bands || [];
    let timelineHtml = "";
    if (bands.length) {
      const segments = bands.map((b) => {
        const cls = [
          "band",
          b.push ? "push" : b.analyze ? "analyze" : b.collect ? "collect" : "idle",
          b.active ? "active" : "",
        ].join(" ");
        return `<div class="${cls}" style="flex:1" title="${esc(b.name)} ${esc(b.start)}-${esc(b.end)}">${esc(b.name)}</div>`;
      }).join("");
      const nowPct = (() => {
        const [h, m] = (sch.now || "12:00").split(":").map(Number);
        return ((h * 60 + m) / (24 * 60)) * 100;
      })();
      timelineHtml = `
        <div class="panel" style="margin-bottom:1rem">
          <h2>今日调度</h2>
          <div class="value">${esc(sch.current?.period_name || "—")} · 现在 ${esc(sch.now || "")}</div>
          <div class="hint">
            采集 ${sch.current?.collect ? "✓" : "✗"} ·
            分析 ${sch.current?.analyze ? "✓" : "✗"} ·
            推送 ${sch.current?.push ? "✓" : "✗"}
            ${sch.enabled ? "" : "（调度未启用）"}
          </div>
          <div class="timeline">
            ${segments}
            <div class="now-line" style="left:${nowPct}%"></div>
          </div>
        </div>`;
    } else {
      timelineHtml = `
        <div class="panel" style="margin-bottom:1rem">
          <h2>今日调度</h2>
          <div class="value">${esc(sch.message || "全天默认运行")}</div>
          <div class="hint">预设：${esc(cfg.schedule.preset)} · ${cfg.schedule.enabled ? "已启用" : "未启用"}</div>
        </div>`;
    }

    const previewItems = (preview.hotlist_groups || [])
      .flatMap((g) => (g.items || []).slice(0, 2).map((it) => ({ ...it, group: g.label })))
      .slice(0, 6);

    app.innerHTML = `
      <section class="summary">
        <h1>集合概览</h1>
        <p>${esc(c.summary)}</p>
      </section>

      <div class="grid">
        <div class="panel">
          <h2>采集</h2>
          <div class="value">热榜 ${pOn} · RSS ${fOn}</div>
          <div class="hint">最近：${esc(rt.last_crawl_time || "暂无")} · 今日 ${rt.crawl_count || 0} 次</div>
        </div>
        <div class="panel">
          <h2>筛选</h2>
          <div class="value">${esc(cfg.filter.method)}</div>
          <div class="hint">${
            cfg.filter.method === "ai"
              ? `兴趣 ${cfg.filter.ai.interests.line_count} 行 · min_score ${cfg.filter.ai.min_score}`
              : `词组 ${cfg.filter.keywords.total_groups} 个`
          }</div>
        </div>
        <div class="panel">
          <h2>输出</h2>
          <div class="value">${esc(cfg.report.mode)} · 渠道 ${channelsOn}</div>
          <div class="hint">区域：${Object.entries(cfg.display.regions).filter(([, v]) => v).map(([k]) => k).join(", ") || "无"}</div>
        </div>
      </div>

      ${timelineHtml}

      <div class="panel">
        <h2>今日内容速览</h2>
        <div class="hint" style="margin-bottom:0.6rem">
          热榜匹配 ${preview.hotlist_total || 0} · RSS ${preview.rss_total || 0} · 新增标记 ${preview.new_count || 0}
          · <a href="#/content">查看全部 →</a>
        </div>
        ${
          previewItems.length
            ? previewItems
                .map(
                  (it) => `
            <div class="item" style="grid-template-columns:1fr auto;border:none;padding:0.4rem 0">
              <div class="title">
                <a href="${esc(it.url || "#")}" target="_blank" rel="noopener">${esc(it.title)}</a>
                <div class="meta">${esc(it.group)} · ${esc(it.platform_name)}</div>
              </div>
              <div class="mono muted">#${it.rank || "–"}</div>
            </div>`
                )
                .join("")
            : '<div class="empty">暂无匹配内容（可能尚未采集，或筛选无命中）</div>'
        }
      </div>
    `;
  }

  function renderConfig() {
    const cfg = state.config;
    const canEdit = cfg.edit?.enabled !== false;
    const regionOrder = cfg.display.region_order || [];
    const regions = cfg.display.regions || {};

    const platformRows = cfg.sources.platforms
      .map(
        (p) => `
      <tr>
        <td>${
          canEdit
            ? `<label class="toggle"><input type="checkbox" class="js-platform-toggle" data-id="${esc(p.id)}" ${
                p.enabled !== false ? "checked" : ""
              } /><span class="toggle-ui"></span></label>`
            : tagOn(p.enabled !== false)
        }</td>
        <td class="mono">${esc(p.id)}</td>
        <td>${esc(p.name)}</td>
        <td class="muted">${esc(p.expected_domain || "—")}</td>
      </tr>`
      )
      .join("");

    const opmlFiles = cfg.sources.rss_opml_files || [];
    const opmlHint = opmlFiles.length
      ? `<p class="muted" style="margin-bottom:0.5rem">OPML：${opmlFiles
          .map((f) => {
            if (typeof f === "string") return esc(f);
            return `${esc(f.file || f.path || "")}${f.enabled === false ? "（关）" : ""}`;
          })
          .join(" · ")} · <a href="#/edit?file=default.opml">编辑 OPML</a></p>`
      : '<p class="muted" style="margin-bottom:0.5rem">未配置 opml_files，仅使用内联 feeds（如有）</p>';

    const rssRows = cfg.sources.rss_feeds
      .map(
        (f) => `
      <tr>
        <td>${tagOn(f.enabled !== false)}</td>
        <td class="mono">${esc(f.id)}</td>
        <td>${esc(f.name)}</td>
        <td class="muted">${esc(f.source_opml || "inline")}</td>
        <td class="muted">${f.max_age_days == null ? "默认" : f.max_age_days}</td>
      </tr>`
      )
      .join("");

    const kw = cfg.filter.keywords.groups || [];
    const kwHtml = kw.length
      ? `<ul class="kw-tree">${kw
          .map(
            (g) => `
        <li>
          <strong>${esc(g.display_name || g.key)}</strong>
          <span class="muted"> — ${(g.normal || []).concat(g.required || []).map(esc).join(" / ")}</span>
        </li>`
          )
          .join("")}</ul>`
      : '<p class="muted">无关键词分组（将显示全部）</p>';

    const channels = (cfg.notification.channels || [])
      .map((c) => `<li>${esc(c.name)} ${tagOn(c.configured)}</li>`)
      .join("");

    app.innerHTML = `
      <section class="summary">
        <h1>集合配置</h1>
        <p>${canEdit ? "可快捷开关 · 完整编辑请进入「编辑」页" : "只读模式（CONFIG_EDIT_ENABLED=false 或目录不可写）"}</p>
      </section>

      <div id="config-flash"></div>

      <div class="toolbar" style="margin-bottom:0.85rem">
        ${
          canEdit
            ? `<a class="btn primary" href="#/edit">打开文件编辑</a>
               <label class="toggle inline">热榜总开关
                 <input type="checkbox" id="cfg-platforms-master" ${
                   cfg.sources.platforms_enabled !== false ? "checked" : ""
                 } />
               </label>
               <label class="toggle inline">RSS 总开关
                 <input type="checkbox" id="cfg-rss-master" ${
                   cfg.sources.rss_enabled !== false ? "checked" : ""
                 } />
               </label>`
            : `<a class="btn" href="#/edit">查看配置文件</a>`
        }
      </div>

      <div class="accordion">
        <details open>
          <summary>数据源 ${tagOn(cfg.sources.platforms_enabled)} 热榜 · ${tagOn(cfg.sources.rss_enabled)} RSS</summary>
          <div class="body">
            <h3 style="font-size:0.9rem">热榜平台</h3>
            <table class="data">
              <thead><tr><th>状态</th><th>ID</th><th>名称</th><th>域名校验</th></tr></thead>
              <tbody>${platformRows || '<tr><td colspan="4">无</td></tr>'}</tbody>
            </table>
            <h3 style="font-size:0.9rem;margin-top:1rem">RSS</h3>
            ${opmlHint}
            <table class="data">
              <thead><tr><th>状态</th><th>ID</th><th>名称</th><th>来源 OPML</th><th>新鲜度(天)</th></tr></thead>
              <tbody>${rssRows || '<tr><td colspan="5">无</td></tr>'}</tbody>
            </table>
          </div>
        </details>

        <details open>
          <summary>筛选 · ${esc(cfg.filter.method)}</summary>
          <div class="body">
            ${
              canEdit
                ? `<p>方式：
                   <select id="cfg-filter-method">
                     <option value="keyword" ${cfg.filter.method === "keyword" ? "selected" : ""}>keyword</option>
                     <option value="ai" ${cfg.filter.method === "ai" ? "selected" : ""}>ai</option>
                   </select>
                   <button type="button" class="btn" id="cfg-filter-save">应用</button>
                 </p>`
                : ""
            }
            ${
              cfg.filter.method === "ai"
                ? `<p>min_score = <span class="mono">${esc(cfg.filter.ai.min_score)}</span></p>
                   <pre class="mono edit-preview">${esc(cfg.filter.ai.interests.preview || "（无兴趣描述）")}</pre>
                   ${canEdit ? '<p><a href="#/edit?file=ai_interests.txt">编辑 ai_interests.txt →</a></p>' : ""}`
                : kwHtml +
                  (canEdit ? '<p style="margin-top:0.5rem"><a href="#/edit?file=frequency_words.txt">编辑 frequency_words.txt →</a></p>' : "")
            }
          </div>
        </details>

        <details>
          <summary>报告与展示</summary>
          <div class="body">
            ${
              canEdit
                ? `<p>模式
                   <select id="cfg-report-mode">
                     <option value="daily" ${cfg.report.mode === "daily" ? "selected" : ""}>daily</option>
                     <option value="current" ${cfg.report.mode === "current" ? "selected" : ""}>current</option>
                     <option value="incremental" ${cfg.report.mode === "incremental" ? "selected" : ""}>incremental</option>
                   </select>
                   <button type="button" class="btn" id="cfg-report-save">应用</button>
                 </p>`
                : `<p>模式 <span class="mono">${esc(cfg.report.mode)}</span> ·
               分组 <span class="mono">${esc(cfg.report.display_mode)}</span> ·
               阈值 <span class="mono">${esc(cfg.report.rank_threshold)}</span></p>`
            }
            <ul class="region-order">
              ${regionOrder
                .map(
                  (r) => `
                <li>
                  <span>${esc(r)}</span>
                  ${
                    canEdit
                      ? `<label class="toggle"><input type="checkbox" class="js-region-toggle" data-region="${esc(r)}" ${
                          regions[r] ? "checked" : ""
                        } /><span class="toggle-ui"></span></label>`
                      : tagOn(!!regions[r])
                  }
                </li>`
                )
                .join("")}
            </ul>
            <p class="muted" style="margin-top:0.75rem">
              独立展区：平台 [${esc((cfg.display.standalone.platforms || []).join(", "))}] ·
              RSS [${esc((cfg.display.standalone.rss_feeds || []).join(", "))}] ·
              max ${esc(cfg.display.standalone.max_items)}
            </p>
          </div>
        </details>

        <details>
          <summary>调度 · ${cfg.schedule.enabled ? esc(cfg.schedule.preset) : "关闭"}</summary>
          <div class="body">
            ${
              canEdit
                ? `<label class="toggle inline">启用调度
                     <input type="checkbox" id="cfg-schedule-enabled" ${cfg.schedule.enabled ? "checked" : ""} />
                   </label>
                   <p style="margin-top:0.5rem">预设
                     <select id="cfg-schedule-preset">
                       ${["always_on", "morning_evening", "office_hours", "night_owl", "custom"]
                         .map(
                           (p) =>
                             `<option value="${p}" ${cfg.schedule.preset === p ? "selected" : ""}>${p}</option>`
                         )
                         .join("")}
                     </select>
                     <button type="button" class="btn" id="cfg-schedule-save">应用</button>
                   </p>
                   <p><a href="#/edit?file=timeline.yaml">编辑 timeline.yaml →</a></p>`
                : ""
            }
            <p><strong>${esc(cfg.schedule.preset_info?.name || cfg.schedule.preset)}</strong></p>
            <p class="muted">${esc(cfg.schedule.preset_info?.description || "")}</p>
          </div>
        </details>

        <details>
          <summary>通知 · ${tagOn(cfg.notification.enabled)}（密钥已脱敏）</summary>
          <div class="body"><ul>${channels}</ul><p class="muted">Webhook 等敏感项请在 config.yaml 或 docker/.env 中配置</p></div>
        </details>

        <details>
          <summary>存储</summary>
          <div class="body">
            <p>backend = <span class="mono">${esc(cfg.storage.backend)}</span></p>
            <p class="mono muted">${esc(cfg.storage.data_dir)}</p>
          </div>
        </details>
      </div>
    `;

    if (canEdit) bindConfigEditors();
  }

  function showConfigFlash(msg, type = "ok") {
    const el = document.getElementById("config-flash");
    if (!el) return;
    el.innerHTML = `<div class="flash flash-${type}">${esc(msg)}</div>`;
    setTimeout(() => {
      if (el.firstChild) el.innerHTML = "";
    }, 4000);
  }

  async function applyPatch(patch, okMsg) {
    try {
      const res = await apiPatch(patch);
      showConfigFlash(okMsg || `已更新：${(res.data?.changed || []).join(", ")}`, "ok");
      await loadBase();
      renderConfig();
    } catch (e) {
      showConfigFlash(e.message, "err");
    }
  }

  function bindConfigEditors() {
    const masterP = document.getElementById("cfg-platforms-master");
    if (masterP) {
      masterP.onchange = () =>
        applyPatch({ platforms_enabled: masterP.checked }, "热榜总开关已更新");
    }
    const masterR = document.getElementById("cfg-rss-master");
    if (masterR) {
      masterR.onchange = () => applyPatch({ rss_enabled: masterR.checked }, "RSS 总开关已更新");
    }
    document.querySelectorAll(".js-platform-toggle").forEach((el) => {
      el.onchange = () =>
        applyPatch(
          { platforms: [{ id: el.dataset.id, enabled: el.checked }] },
          `${el.dataset.id} 已${el.checked ? "启用" : "禁用"}`
        );
    });
    document.querySelectorAll(".js-rss-toggle").forEach((el) => {
      el.onchange = () =>
        applyPatch(
          { rss_feeds: [{ id: el.dataset.id, enabled: el.checked }] },
          `${el.dataset.id} 已${el.checked ? "启用" : "禁用"}`
        );
    });
    document.querySelectorAll(".js-region-toggle").forEach((el) => {
      el.onchange = async () => {
        const region = el.dataset.region;
        const regions = { ...state.config.display.regions, [region]: el.checked };
        await applyPatch({ regions }, `区域 ${region} 已${el.checked ? "开启" : "关闭"}`);
      };
    });
    const filterSave = document.getElementById("cfg-filter-save");
    if (filterSave) {
      filterSave.onclick = () => {
        const v = document.getElementById("cfg-filter-method").value;
        applyPatch({ filter_method: v }, "筛选方式已更新");
      };
    }
    const reportSave = document.getElementById("cfg-report-save");
    if (reportSave) {
      reportSave.onclick = () => {
        const v = document.getElementById("cfg-report-mode").value;
        applyPatch({ report_mode: v }, "报告模式已更新");
      };
    }
    const scheduleSave = document.getElementById("cfg-schedule-save");
    if (scheduleSave) {
      scheduleSave.onclick = () => {
        applyPatch(
          {
            schedule_enabled: document.getElementById("cfg-schedule-enabled").checked,
            schedule_preset: document.getElementById("cfg-schedule-preset").value,
          },
          "调度配置已更新"
        );
      };
    }
  }

  async function loadEditFile(fileId) {
    const res = await api(`config/files/${encodeURIComponent(fileId)}`);
    state.edit.currentFile = fileId;
    state.edit.content = res.data.content;
    state.edit.original = res.data.content;
    state.edit.message = "";
  }

  async function renderEdit() {
    const { params } = route();
    const fileParam = params.get("file");
    if (fileParam) state.edit.currentFile = fileParam;

    app.innerHTML = '<div class="loading">加载编辑器…</div>';
    try {
      const listRes = await api("config/files");
      state.edit.files = listRes.files || [];
      state.edit.editEnabled = listRes.edit_enabled !== false;

      if (!state.edit.files.some((f) => f.id === state.edit.currentFile)) {
        state.edit.currentFile = state.edit.files[0]?.id || "config.yaml";
      }
      await loadEditFile(state.edit.currentFile);

      const dirty = state.edit.content !== state.edit.original;
      const tabs = state.edit.files
        .map(
          (f) =>
            `<button type="button" class="file-tab ${f.id === state.edit.currentFile ? "active" : ""}" data-file="${esc(f.id)}" title="${esc(f.path)}">${esc(f.id)}${f.writable ? "" : " 🔒"}</button>`
        )
        .join("");

      app.innerHTML = `
        <section class="summary">
          <h1>配置编辑</h1>
          <p>直接编辑配置文件 · 保存前自动备份 · 快捷开关请用「配置」页</p>
        </section>

        <div class="edit-toolbar">
          <div class="file-tabs">${tabs}</div>
          <div class="edit-actions">
            <span class="edit-status ${dirty ? "dirty" : ""}">${dirty ? "未保存" : "已同步"}</span>
            <button type="button" class="btn" id="edit-reload">重新加载</button>
            <button type="button" class="btn primary" id="edit-save" ${
              state.edit.editEnabled ? "" : "disabled"
            }>保存</button>
          </div>
        </div>

        <div id="edit-message"></div>

        <div class="editor-wrap">
          <textarea id="edit-area" class="editor" spellcheck="false" ${
            state.edit.editEnabled ? "" : "readonly"
          }></textarea>
        </div>

        <p class="muted editor-hint">
          保存时会校验 YAML / 关键词语法。快捷开关会重写 config.yaml 并可能丢失注释；完整保留格式请在此编辑。
          Docker 需 config 卷可写（非 :ro）。
        </p>
      `;

      const area = document.getElementById("edit-area");
      area.value = state.edit.content;
      area.oninput = () => {
        state.edit.content = area.value;
        const st = document.querySelector(".edit-status");
        if (st) {
          const isDirty = state.edit.content !== state.edit.original;
          st.textContent = isDirty ? "未保存" : "已同步";
          st.classList.toggle("dirty", isDirty);
        }
      };

      document.querySelectorAll(".file-tab").forEach((btn) => {
        btn.onclick = async () => {
          if (state.edit.content !== state.edit.original) {
            if (!confirm("当前文件有未保存修改，切换将丢弃更改。继续？")) return;
          }
          state.edit.currentFile = btn.dataset.file;
          location.hash = `#/edit?file=${encodeURIComponent(state.edit.currentFile)}`;
          await renderEdit();
        };
      });

      document.getElementById("edit-reload").onclick = async () => {
        await loadEditFile(state.edit.currentFile);
        await renderEdit();
      };

      document.getElementById("edit-save").onclick = async () => {
        const msg = document.getElementById("edit-message");
        try {
          const res = await saveConfigFile(state.edit.currentFile, area.value);
          state.edit.original = area.value;
          state.edit.content = area.value;
          msg.innerHTML = `<div class="flash flash-ok">已保存${res.data.backup ? ` · 备份 ${esc(res.data.backup)}` : ""}</div>`;
          await loadBase();
        } catch (e) {
          msg.innerHTML = `<div class="flash flash-err">${esc(e.message)}</div>`;
        }
      };
    } catch (e) {
      app.innerHTML = `<div class="error">无法加载编辑器：${esc(e.message)}</div>`;
    }
  }

  async function loadContent() {
    const q = state.contentQuery;
    const params = new URLSearchParams({
      date: q.date || state.today,
      region: q.region,
      group_by: q.group_by,
      q: q.q || "",
      new_only: q.new_only ? "true" : "false",
      limit: String(q.limit),
      offset: String(q.offset),
    });
    const res = await api(`content?${params.toString()}`);
    state.content = res.data;
  }

  function renderContentShell() {
    const cfg = state.config;
    const cq = state.contentQuery;
    const regions = cfg.display.region_order || [
      "hotlist",
      "new_items",
      "rss",
      "standalone",
      "ai_analysis",
    ];
    const regionEnabled = cfg.display.regions || {};
    const dateOptions = (state.dates.length ? state.dates : [state.today])
      .map((d) => `<option value="${esc(d)}" ${d === cq.date ? "selected" : ""}>${esc(d)}</option>`)
      .join("");

    const htmlPath =
      state.collection?.runtime?.html_paths?.dated ||
      state.collection?.runtime?.html_paths?.latest ||
      "/";

    app.innerHTML = `
      <section class="summary">
        <h1>内容浏览</h1>
        <p>实时读取 SQLite · 按配置规则筛选展示</p>
      </section>

      <div class="toolbar" id="content-toolbar">
        <label>日期
          <select id="cq-date">${dateOptions}</select>
        </label>
        <label>分组
          <select id="cq-group">
            <option value="keyword" ${cq.group_by === "keyword" ? "selected" : ""}>按关键词</option>
            <option value="platform" ${cq.group_by === "platform" ? "selected" : ""}>按平台</option>
          </select>
        </label>
        <label>搜索
          <input id="cq-q" type="search" placeholder="标题关键词" value="${esc(cq.q)}" />
        </label>
        <label style="flex-direction:row;align-items:center;gap:0.4rem;margin-top:1rem">
          <input id="cq-new" type="checkbox" ${cq.new_only ? "checked" : ""} />
          仅新增
        </label>
        <button type="button" class="btn primary" id="cq-apply">应用</button>
        <a class="btn ghost" href="${esc(htmlPath)}" target="_blank" rel="noopener">打开 HTML</a>
      </div>

      <div class="tabs" id="region-tabs">
        ${regions
          .map((r) => {
            const on = regionEnabled[r] !== false;
            return `<button type="button" data-region="${esc(r)}" class="${
              cq.region === r ? "active" : ""
            } ${on ? "" : "dim"}" title="${on ? "" : "配置中已关闭，仍可预览"}">${esc(r)}${
              on ? "" : " ·预览"
            }</button>`;
          })
          .join("")}
      </div>

      <div id="content-body"><div class="loading">加载内容…</div></div>
    `;

    document.getElementById("cq-apply").onclick = () => {
      const picked = document.getElementById("cq-date").value;
      state.contentQuery.date = picked;
      // 选了非“今天”则锁定；选回今天则解除锁定，后续刷新继续跟今天
      state.contentQuery.datePinned = !!(picked && picked !== state.today);
      state.contentQuery.group_by = document.getElementById("cq-group").value;
      state.contentQuery.q = document.getElementById("cq-q").value.trim();
      state.contentQuery.new_only = document.getElementById("cq-new").checked;
      state.contentQuery.offset = 0;
      refreshContent();
    };
    document.getElementById("cq-q").addEventListener("keydown", (e) => {
      if (e.key === "Enter") document.getElementById("cq-apply").click();
    });
    document.querySelectorAll("#region-tabs button").forEach((btn) => {
      btn.onclick = () => {
        state.contentQuery.region = btn.dataset.region;
        state.contentQuery.offset = 0;
        refreshContent();
      };
    });
  }

  function renderContentBody() {
    const body = document.getElementById("content-body");
    if (!body) return;
    const data = state.content;
    if (!data) {
      body.innerHTML = '<div class="empty">无数据</div>';
      return;
    }

    const meta = data.meta || {};
    const ctx = data.context || {};
    const pag = data.pagination || {};
    const enabledNote = ctx.region_enabled_in_config === false
      ? " · 该区域在推送配置中已关闭（预览中）"
      : "";

    if (data.ai_analysis) {
      const paths = data.ai_analysis.html_paths || {};
      body.innerHTML = `
        <div class="context-bar">
          ${esc(meta.date)} · AI 分析 · ${esc(meta.filter_method)}${enabledNote}
        </div>
        <div class="panel">
          <p>AI 分析正文嵌入在 HTML 报告中，看板不重复存储。</p>
          <p>
            ${paths.dated ? `<a class="btn primary" href="${esc(paths.dated)}" target="_blank">打开当日报告</a>` : ""}
            ${paths.latest ? `<a class="btn ghost" href="${esc(paths.latest)}" target="_blank">打开最新报告</a>` : ""}
            ${!paths.dated && !paths.latest ? '<span class="muted">暂无 HTML 报告</span>' : ""}
          </p>
        </div>`;
      return;
    }

    const groups = data.groups || [];
    body.innerHTML = `
      <div class="context-bar">
        ${esc(meta.date)} · ${esc(meta.region)} · ${esc(meta.filter_method)} · ${esc(meta.report_mode)}
        · 共 ${pag.total || 0} 条 · 新增标记 ${meta.new_count || 0}${enabledNote}
      </div>
      ${
        groups.length
          ? groups
              .map(
                (g) => `
        <section class="group">
          <div class="group-head">
            <span>${esc(g.label || g.key)}</span>
            <span class="count">${g.count} 条</span>
          </div>
          ${(g.items || [])
            .map(
              (it) => `
            <article class="item">
              <div class="rank">${it.rank ? "#" + it.rank : "–"}</div>
              <div>${trendIcon(it.trend)}</div>
              <div class="title">
                <a href="${esc(it.url || "#")}" target="_blank" rel="noopener">${esc(it.title)}</a>
                ${it.is_new ? '<span class="badge new">NEW</span>' : ""}
                <div class="meta">
                  <span class="badge platform">${esc(it.platform_name)}</span>
                  ${(it.platforms || []).length > 1 ? `跨平台 ×${it.platforms.length} · ` : ""}
                  出现 ${it.count || 1} 次
                  ${it.first_time ? ` · ${esc(it.first_time)}` : ""}
                  ${it.last_time && it.last_time !== it.first_time ? `→ ${esc(it.last_time)}` : ""}
                  ${it.summary ? `<div>${esc(it.summary)}</div>` : ""}
                </div>
              </div>
              <div></div>
            </article>`
            )
            .join("")}
        </section>`
              )
              .join("")
          : '<div class="empty">没有匹配条目。可放宽筛选、换日期，或检查关键词配置。</div>'
      }
      ${
        (pag.total || 0) > (pag.limit || 100)
          ? `<div style="display:flex;gap:0.5rem;justify-content:center;margin:1rem 0">
              <button class="btn" id="page-prev" ${pag.offset <= 0 ? "disabled" : ""}>上一页</button>
              <span class="muted" style="align-self:center">${pag.offset + 1}–${Math.min(
                pag.offset + pag.limit,
                pag.total
              )} / ${pag.total}</span>
              <button class="btn" id="page-next" ${
                pag.offset + pag.limit >= pag.total ? "disabled" : ""
              }>下一页</button>
            </div>`
          : ""
      }
    `;

    const prev = document.getElementById("page-prev");
    const next = document.getElementById("page-next");
    if (prev) {
      prev.onclick = () => {
        state.contentQuery.offset = Math.max(0, pag.offset - pag.limit);
        refreshContent();
      };
    }
    if (next) {
      next.onclick = () => {
        state.contentQuery.offset = pag.offset + pag.limit;
        refreshContent();
      };
    }
  }

  async function refreshContent() {
    renderContentShell();
    try {
      await loadContent();
      renderContentBody();
      // 同步 tabs active
      document.querySelectorAll("#region-tabs button").forEach((btn) => {
        btn.classList.toggle("active", btn.dataset.region === state.contentQuery.region);
      });
    } catch (e) {
      const body = document.getElementById("content-body");
      if (body) body.innerHTML = `<div class="error">加载失败：${esc(e.message)}</div>`;
    }
  }

  async function render() {
    const { page, params } = route();
    setNav(page === "" ? "overview" : page);
    if (params.get("region")) state.contentQuery.region = params.get("region");
    if (params.get("group")) state.contentQuery.q = params.get("group");

    app.innerHTML = '<div class="loading">加载中…</div>';
    try {
      await loadBase();
      // loadBase 之后再处理 URL 日期，才能正确判断是否等于 today
      if (params.get("date")) {
        state.contentQuery.date = params.get("date");
        state.contentQuery.datePinned = params.get("date") !== state.today;
      }
      if (page === "config") {
        renderConfig();
      } else if (page === "edit") {
        await renderEdit();
      } else if (page === "content") {
        await refreshContent();
      } else {
        renderOverview();
      }
    } catch (e) {
      app.innerHTML = `<div class="error">加载失败：${esc(e.message)}<br/><span class="muted">请确认已启动 Web 服务：python -m trendradar.web</span></div>`;
    }
  }

  window.addEventListener("hashchange", render);
  btnRefresh.addEventListener("click", render);
  render();
})();
