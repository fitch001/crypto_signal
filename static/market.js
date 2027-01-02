/* WhaleScope CN / Market Wind modular controller
 *
 * Fixes applied:
 *  - Global 1H / 24H toggle (default 1H, persisted in localStorage)
 *  - Real document.hidden active-tab detection passed to /api/market?active=1|0
 *  - Classic left sidebar (3 groups / 8 views) with mobile drawer toggle
 *  - Alert rule direction (`dir`) filter + display
 *  - Alert Toast deduplication by `txid` (no spam on refresh / add / delete)
 *  - Rule add/delete only re-renders rules list from cached state (no extra API call)
 *  - Noise filter toggle ("过滤内部划转/做市噪音")
 *  - Timestamps, copy address button, clickable Etherscan / Mempool explorer links
 *  - Consistent 4-factor verdict sub-scores & independent confidence score
 */

(function () {
  const LS_TF = "ws_market_tf";
  const LS_RULES = "ws_whale_rules_v2";
  const LS_NOISE = "ws_filter_noise";

  const NAV_GROUPS = [
    {
      title: "监控中心",
      items: [
        { id: "overview", label: "总览研判" },
        { id: "feed", label: "实时异动流" },
      ],
    },
    {
      title: "市场研判",
      items: [
        { id: "derivatives", label: "衍生品与宏观" },
        { id: "leaderboard", label: "巨鲸地址榜" },
        { id: "insights", label: "深度解读" },
      ],
    },
    {
      title: "工具与配置",
      items: [
        { id: "rules", label: "预警规则" },
        { id: "api", label: "API 接入" },
      ],
    },
  ];

  const state = {
    tf: localStorage.getItem(LS_TF) || "1h",
    activeView: "overview",
    filterNoise: localStorage.getItem(LS_NOISE) !== "0",
    data: null,
    seenTxids: new Set(),
    rules: loadRules(),
  };

  function esc(s) {
    return String(s ?? "").replace(/[&<>"']/g, (c) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  }

  function loadRules() {
    try {
      const raw = JSON.parse(localStorage.getItem(LS_RULES) || "[]");
      return Array.isArray(raw) ? raw : [];
    } catch {
      return [];
    }
  }

  function saveRules() {
    localStorage.setItem(LS_RULES, JSON.stringify(state.rules));
  }

  function fmtUsd(n) {
    const v = Number(n || 0);
    const abs = Math.abs(v);
    if (abs >= 1e9) return `${v < 0 ? "-" : ""}$${(abs / 1e9).toFixed(2)}B`;
    if (abs >= 1e6) return `${v < 0 ? "-" : ""}$${(abs / 1e6).toFixed(2)}M`;
    if (abs >= 1e3) return `${v < 0 ? "-" : ""}$${(abs / 1e3).toFixed(1)}K`;
    return `${v < 0 ? "-" : ""}$${abs.toFixed(0)}`;
  }

  function fmtTime(ts) {
    if (!ts) return "—";
    const d = new Date(typeof ts === "number" && ts < 1e12 ? ts * 1000 : ts);
    if (Number.isNaN(d.getTime())) return String(ts);
    return d.toLocaleTimeString("zh-CN", { hour12: false });
  }

  function explorerUrl(item) {
    const chain = String(item.chain || "").toUpperCase();
    const txid = String(item.txid || "");
    if (!txid) return "";
    if (chain.includes("BTC")) return `https://mempool.space/tx/${txid}`;
    return `https://etherscan.io/tx/${txid}`;
  }

  function notifyToast(msg) {
    if (typeof window.toast === "function") {
      window.toast(msg);
      return;
    }
    console.info("[WhaleScope Alert]", msg);
  }

  function evaluateAlerts(items) {
    for (const item of items) {
      const txid = String(item.txid || "");
      if (!txid || state.seenTxids.has(txid)) continue;

      for (const r of state.rules) {
        const minUsd = Number(r.usd || 0);
        const matchUsd = Number(item.usd || 0) >= minUsd;
        const matchChain = !r.coin || String(item.chain || "").toUpperCase() === r.coin.toUpperCase();
        const itemDir = item.direction || "";
        const matchDir = !r.dir || itemDir === r.dir;

        if (matchUsd && matchChain && matchDir) {
          state.seenTxids.add(txid);
          const dirText = r.dir === "in" ? "充值流入" : r.dir === "out" ? "提币流出" : "任意方向";
          notifyToast(`巨鲸预警 [${item.chain} · ${dirText}] ${fmtUsd(item.usd)} (${txid.slice(0, 10)}...)`);
          break;
        }
      }
    }
  }

  function copyText(text) {
    if (!text) return;
    navigator.clipboard?.writeText(text).then(() => notifyToast("已复制: " + text.slice(0, 12) + "..."));
  }

  function renderSidebar() {
    const nav = document.getElementById("ws-sidebar");
    if (!nav) return;
    nav.innerHTML = NAV_GROUPS.map(
      (g) => `
      <div>
        <div class="ws-nav-group-title">${g.title}</div>
        ${g.items
          .map(
            (item) =>
              `<button class="ws-nav-btn ${state.activeView === item.id ? "active" : ""}" data-ws-view="${item.id}">
                <span>${item.label}</span>
              </button>`
          )
          .join("")}
      </div>`
    ).join("");

    nav.querySelectorAll("[data-ws-view]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.activeView = btn.dataset.wsView;
        nav.classList.remove("open");
        renderSidebar();
        renderActiveView();
      });
    });
  }

  function filteredWhales() {
    const raw = (state.data && ((state.data.whales||{}).items || state.data.whale_feed)) || [];
    if (!state.filterNoise) return raw;
    return raw.filter((x) => !x.is_noise);
  }

  function renderOverview(container) {
    const d = state.data || {};
    const v = d.verdict || {};
    const factors = Array.isArray(v.factors) ? v.factors : [];
    const net = Number(v.net_outflow_usd ?? 0);
    const hasLabels = Boolean(v.has_exchange_labels);
    const netText = !hasLabels
      ? "暂无标注数据"
      : net === 0
      ? "$0（持平）"
      : net > 0
      ? `+${fmtUsd(net)}（净流出 · 偏吸筹）`
      : `${fmtUsd(net)}（净流入 · 偏派发）`;

    const netCls = !hasLabels ? "ws-muted" : net > 0 ? "ws-bull" : net < 0 ? "ws-bear" : "ws-muted";

    container.innerHTML = `
      <div class="ws-grid-4">
        <div class="ws-card">
          <div class="ws-card-title">综合研判 (${state.tf.toUpperCase()})</div>
          <div class="ws-kpi-val ${v.bias === "bullish" ? "ws-bull" : v.bias === "bearish" ? "ws-bear" : ""}">
            ${v.score ?? "—"} <span style="font-size:13px;font-weight:500;">${esc(v.label || "待加载")}</span>
          </div>
          <div class="ws-muted" style="font-size:12px;margin-top:4px;">置信度 ${v.confidence ?? 0}% · 覆盖率 ${v.coverage_pct ?? 0}%</div>
        </div>
        <div class="ws-card">
          <div class="ws-card-title">巨鲸净流向</div>
          <div class="ws-kpi-val ${netCls}" style="font-size:16px;">${netText}</div>
          <div class="ws-muted" style="font-size:12px;margin-top:4px;">流入 ${fmtUsd(v.inflow_usd)} / 流出 ${fmtUsd(v.outflow_usd)}${d.ef_error ? " · " + esc(d.ef_error) : ""}</div>
        </div>
        <div class="ws-card">
          <div class="ws-card-title">总市值 / BTC 占比</div>
          <div class="ws-kpi-val" style="font-size:18px;">${d.macro?.mcap ? fmtUsd(d.macro.mcap) : "—"}</div>
          <div class="ws-muted" style="font-size:12px;margin-top:4px;">BTC.D ${d.macro?.btc_dominance ? d.macro.btc_dominance.toFixed(1) + "%" : "—"}</div>
        </div>
        <div class="ws-card">
          <div class="ws-card-title">恐慌贪婪指数</div>
          <div class="ws-kpi-val">${d.macro?.fear_greed?.value ?? "—"}</div>
          <div class="ws-muted" style="font-size:12px;margin-top:4px;">${esc(v.fear_greed_label || d.macro?.fear_greed?.label || "—")}</div>
        </div>
      </div>

      <div class="ws-grid-4">
        ${factors
          .map(
            (f) => `
          <div class="ws-card">
            <div class="ws-card-title">${esc(f.name)} · 权重 ${(f.weight_nominal * 100).toFixed(0)}%${
              f.available && f.weight_effective ? `（实权 ${(f.weight_effective * 100).toFixed(0)}%）` : ""
            }</div>
            <div class="ws-kpi-val" style="font-size:20px;">${f.available ? f.score : "未接入"}</div>
            <div class="ws-muted" style="font-size:12px;margin-top:4px;">${esc(f.note || "")}</div>
          </div>`
          )
          .join("")}
      </div>

      <div class="ws-card" style="margin-top:12px;">
        <div class="ws-card-title">衍生品拥挤度（OKX 合约）<span style="float:right;"><input id="ws-deriv-input2" placeholder="加币种" style="width:64px;"><button id="ws-deriv-go2">加</button></span></div>
        ${["BTC","ETH"].map((c)=>{const x=(d.derivatives||{})[c]||{};
          const px=x.px_change_1h, oi=x.oi_change_1h;
          const quad=(px==null||oi==null)?"":px>=0&&oi>=0?"价涨+OI涨 · 新多进场":px>=0?"价涨+OI跌 · 空头回补":oi>=0?"价跌+OI涨 · 新空进场":"价跌+OI跌 · 多头离场";
          const fund=x.funding; const extreme=fund!=null&&(fund>0.05||fund<-0.02);
          return `<div class="ws-row"><span><b>${c}</b> <span class="ws-muted">${quad}</span></span><span class="v">费率 <span class="${extreme?"ws-bear":fund>=0?"ws-bull":"ws-bear"}">${fund!=null?fund.toFixed(4)+"%":"—"}${extreme?" ⚠极端":""}</span> · OI ${fmtUsd(x.oi_usd)} (${oi!=null?(oi>=0?"+":"")+oi.toFixed(2)+"%":"—"}) · 多空比 ${x.ls_ratio!=null?x.ls_ratio.toFixed(2):"—"}${x.top_ls_account!=null?` · 大户人数 ${x.top_ls_account.toFixed(2)}/仓位 ${x.top_ls_position!=null?x.top_ls_position.toFixed(2):"—"}`:""}<br><span class="ws-muted" style="font-size:11.5px;">费率 币安 ${x.funding_binance!=null?x.funding_binance.toFixed(4)+"%":"—"} · 欧易 ${fund!=null?fund.toFixed(4)+"%":"—"} · Bitget ${x.funding_bitget!=null?x.funding_bitget.toFixed(4)+"%":"—"}${(x.funding_binance!=null&&fund!=null&&Math.sign(x.funding_binance)!==Math.sign(fund))||(x.funding_bitget!=null&&fund!=null&&Math.sign(x.funding_bitget)!==Math.sign(fund))?" · ⚠跨所分歧":""}</span></span></div>`;}).join("")}
        <div id="ws-deriv-extra"></div>
      </div>
      <div class="ws-grid-2">
      <div class="ws-card">
        <div class="ws-card-title">清算热力（Blockmetric 真实仓位）
          <span style="float:right;">
            ${["BTC","ETH","SOL","HYPE"].map((c) =>
              `<button class="ws-liq-coin" data-coin="${c}" style="margin-left:6px;">${c}</button>`).join("")}
            <input id="ws-liq-input" placeholder="币种" style="width:64px;margin-left:6px;">
            <button id="ws-liq-go">查</button>
          </span>
        </div>
        <div id="ws-liq-body" class="ws-muted" style="font-size:13px;line-height:1.9;">加载中…</div>
      </div>
      <div class="ws-card">
        <div class="ws-card-title">ETF 资金流（美股收盘后日更，非实时）</div>
        ${d.etf && d.etf.assets
          ? d.etf.assets.map((a) =>
              `<div class="ws-row"><span>${esc(a.symbol)} <span class="ws-muted">${esc(a.date)}</span></span><span class="v ${a.netFlowUsdM >= 0 ? "ws-bull" : "ws-bear"}">${a.netFlowUsdM >= 0 ? "+" : ""}$${Number(a.netFlowUsdM).toFixed(1)}M</span></div>`
            ).join("") +
            (d.etf.bitcoin && d.etf.bitcoin.funds
              ? d.etf.bitcoin.funds.slice(0, 4).map((f) =>
                  `<div class="ws-row"><span class="ws-muted">${esc(f.ticker)}</span><span class="v ${f.netFlowUsdM >= 0 ? "ws-bull" : "ws-bear"}">${f.netFlowUsdM >= 0 ? "+" : ""}$${Number(f.netFlowUsdM || 0).toFixed(1)}M</span></div>`
                ).join("")
              : "")
          : `<div class="ws-muted">${esc((d.etf && d.etf.error) || "暂未接入")}</div>`}
      </div>
      </div>
      <div class="ws-grid-2">
      <div class="ws-card">
        <div class="ws-card-title">聪明钱动向（web3smartmoney 快照对比，非实时成交）</div>
        ${(()=>{const acts=(d.smartmoney&&d.smartmoney.activity||[]).slice(0,6);let net=0;
          acts.forEach((a)=>{const mm=String(a.reason).match(/([+-])\$([\d.]+)M/);if(mm&&a.side)net+=(a.side==="多"?1:-1)*(mm[1]==="+"?1:-1)*parseFloat(mm[2]);});
          return acts.length?`<div class="ws-row"><span class="ws-muted">近 ${acts.length} 条净额</span><span class="v ${net>=0?"ws-bull":"ws-bear"}">${net>=0?"净多":"净空"} $${Math.abs(net).toFixed(1)}M</span></div>`:"";})()}
        <div class="ws-muted" style="font-size:13px;line-height:1.9;">${
          d.smartmoney && d.smartmoney.activity && d.smartmoney.activity.length
            ? d.smartmoney.activity.slice(0,6).map((a) =>
                `<div class="ws-row"><span>${esc(a.name)} <span class="ws-muted">${esc(a.board)}</span></span><span class="v">${a.side?`<span class="${a.side==="多"?"ws-bull":"ws-bear"}">${a.side}头</span> `:""}${esc(a.reason)}${a.px?` <span class="ws-muted">当时价 ${a.px.price}${a.at?` · ${esc(a.at)}`:""}</span>`:""}</span></div>`
              ).join("")
            : esc((d.smartmoney && d.smartmoney.error) || "暂无数据")
        }</div>
      </div>
      <div class="ws-card">
        <div class="ws-card-title">交易所净流向（Coin Metrics 日频，T+1，正=净流入交易所）</div>
        <div class="ws-muted" style="font-size:13px;line-height:1.9;">${
          d.exflow && d.exflow.assets && d.exflow.assets.length
            ? d.exflow.assets.map((a) =>
                `<div class="ws-row"><span>${esc(a.symbol)} <span class="ws-muted">${esc(a.date)}</span></span><span class="v">当日 <span class="${a.net1d >= 0 ? "ws-bear" : "ws-bull"}">${a.net1d >= 0 ? "+" : ""}${a.net1d}</span> · 7日 <span class="${a.net7d >= 0 ? "ws-bear" : "ws-bull"}">${a.net7d >= 0 ? "+" : ""}${a.net7d}</span> · 30日 <span class="${a.net30d >= 0 ? "ws-bear" : "ws-bull"}">${a.net30d >= 0 ? "+" : ""}${a.net30d}</span> · 存量 ${Number(a.supply).toLocaleString()}</span></div>`
              ).join("")
            : esc((d.exflow && d.exflow.error) || "暂无数据")
        }</div>
      </div>
      </div>
    `;
    loadLiq(window.__wsLiqCoin || "ETH");
    loadDerivExtra();
  }


  function renderInsights(container) {
    const d = state.data || {}; const v = d.verdict || {};
    const lines = [];
    lines.push(`综合研判 ${v.score ?? "—"} 分（${esc(v.label || "")}），置信度 ${v.confidence ?? 0}%，数据覆盖率 ${v.coverage_pct ?? 0}%。`);
    (v.factors || []).forEach((f) => {
      lines.push(f.available ? `${esc(f.name)}：${f.score} 分。${esc(f.note || "")}` : `${esc(f.name)}：未接入，该因子权重已自动分给其他因子。`);
    });
    const dv = d.derivatives || {};
    ["BTC", "ETH"].forEach((c) => { const x = dv[c] || {};
      if (x.funding != null) lines.push(`${c} 合约：资金费率 ${x.funding.toFixed(4)}%（${x.funding > 0.05 ? "多头过热，警惕挤压" : x.funding < -0.02 ? "空头过热，警惕反弹挤压" : "费率正常"}），多空比 ${x.ls_ratio != null ? x.ls_ratio.toFixed(2) : "—"}，OI 1h ${x.oi_change_1h != null ? x.oi_change_1h.toFixed(2) + "%" : "—"}。`);
    });
    const acts = (d.smartmoney && d.smartmoney.activity || []).slice(0, 6);
    if (acts.length) { let net = 0; acts.forEach((a) => { const mm = String(a.reason).match(/([+-])\$([\d.]+)M/); if (mm && a.side) net += (a.side === "多" ? 1 : -1) * (mm[1] === "+" ? 1 : -1) * parseFloat(mm[2]); });
      lines.push(`聪明钱近 ${acts.length} 条动向净额：${net >= 0 ? "净多" : "净空"} $${Math.abs(net).toFixed(1)}M，大户${net >= 0 ? "偏多" : "偏空"}。`); }
    if (d.etf && d.etf.assets) { const b = d.etf.assets[0];
      if (b) lines.push(`ETF 最新（${esc(b.date)}）：${esc(b.symbol)} 净${b.netFlowUsdM >= 0 ? "流入" : "流出"} $${Math.abs(b.netFlowUsdM).toFixed(1)}M，机构${b.netFlowUsdM >= 0 ? "在买" : "在卖"}。`); }
    if (d.exflow && d.exflow.assets && d.exflow.assets[0]) { const a = d.exflow.assets[0];
      lines.push(`交易所净流向（Coin Metrics 日频）：BTC 当日 ${a.net1d >= 0 ? "净流入" : "净流出"} ${Math.abs(a.net1d)} 枚，7 日 ${a.net7d >= 0 ? "净流入" : "净流出"} ${Math.abs(a.net7d)} 枚。`); }
    lines.push("以上为程序按当前数据自动生成的判读，只展示不构成交易建议；合约决策以你的盘面为准。");
    container.innerHTML = `<div class="ws-card"><div class="ws-card-title">深度解读（自动生成）</div>` +
      lines.map((s) => `<div style="padding:6px 0;border-bottom:1px solid rgba(255,255,255,.05);font-size:13.5px;line-height:1.7;">${s}</div>`).join("") + `</div>`;
  }

  function renderFeed(container) {
    const items = filteredWhales();
    if (!items.length) {
      const d = state.data || {};
      const acts = (d.smartmoney && d.smartmoney.activity) || [];
      const exs = d.exchanges || [];
      container.innerHTML = `<div class="ws-card"><div class="ws-card-title">实时异动流（聪明钱动向 + 交易所资金流）</div>` +
        acts.map((a) => `<div class="ws-row"><span>${esc(a.name)} <span class="ws-muted">${esc(a.board)}</span></span><span class="v">${a.side ? `<span class="${a.side === "多" ? "ws-bull" : "ws-bear"}">${a.side}头</span> ` : ""}${esc(a.reason)}</span></div>`).join("") +
        exs.slice(0, 10).map((e) => { const net = e.outUsd - e.inUsd;
          return `<div class="ws-row"><span><b>${esc(e.exchange)}</b> <span class="ws-muted">24h资金流</span></span><span class="v">流入 ${fmtUsd(e.inUsd)} · 流出 ${fmtUsd(e.outUsd)} · <span class="${net >= 0 ? "ws-bull" : "ws-bear"}">${net >= 0 ? "净流出" : "净流入"} ${fmtUsd(Math.abs(net))}</span></span></div>`; }).join("") +
        (acts.length || exs.length ? "" : `<div class="ws-muted">暂无数据</div>`) + `</div>`;
      return;
    }
    container.innerHTML = `
      <div class="ws-card">
        <div class="ws-card-title">实时巨鲸异动流（当前 ${items.length} 条${state.filterNoise ? " · 已过滤内部/做市噪音" : ""}）</div>
        <div class="ws-table-wrap">
          <table class="ws-table">
            <thead>
              <tr>
                <th>时间</th>
                <th>链/币种</th>
                <th>方向</th>
                <th>金额</th>
                <th>来源</th>
                <th>去向</th>
                <th>交易哈希</th>
              </tr>
            </thead>
            <tbody>
              ${
                items.length
                  ? items
                      .map((it) => {
                        const url = explorerUrl(it);
                        const dirCls = it.direction === "in" ? "in" : it.direction === "out" ? "out" : "internal";
                        return `<tr>
                          <td class="ws-muted">${fmtTime(it.time || it.timestamp)}</td>
                          <td>${esc(it.chain || "—")}</td>
                          <td><span class="ws-badge ${dirCls}">${esc(it.direction_label || it.direction || "转账")}</span></td>
                          <td style="font-weight:600;">${fmtUsd(it.usd)}</td>
                          <td>${esc(it.from_label || it.from || "—")}</td>
                          <td>${esc(it.to_label || it.to || "—")}</td>
                          <td>
                            ${
                              url
                                ? `<a class="ws-link" href="${url}" target="_blank" rel="noopener">${String(it.txid).slice(0, 10)}...</a>`
                                : String(it.txid || "—").slice(0, 10)
                            }
                            ${it.txid ? `<button class="ws-copy-btn" data-copy="${esc(it.txid)}">复制</button>` : ""}
                          </td>
                        </tr>`;
                      })
                      .join("")
                  : `<tr><td colspan="7" class="ws-muted">暂无符合条件的记录</td></tr>`
              }
            </tbody>
          </table>
        </div>
      </div>`;

    container.querySelectorAll("[data-copy]").forEach((btn) => {
      btn.addEventListener("click", () => copyText(btn.dataset.copy));
    });
  }

  function renderRules(container) {
    container.innerHTML = `
      <div class="ws-card">
        <div class="ws-card-title">新增巨鲸预警规则（按 txid 去重，仅本地重绘不触发全量刷新）</div>
        <div class="ws-controls" style="margin-top:8px;">
          <input id="ws-rule-coin" placeholder="币种如 BTC / ETH (空=全部)" style="padding:6px 8px;border-radius:6px;border:1px solid var(--ws-border);background:var(--ws-bg);color:var(--ws-text);" />
          <input id="ws-rule-usd" type="number" placeholder="最小 USD" value="1000000" style="width:130px;padding:6px 8px;border-radius:6px;border:1px solid var(--ws-border);background:var(--ws-bg);color:var(--ws-text);" />
          <select id="ws-rule-dir" style="padding:6px 8px;border-radius:6px;border:1px solid var(--ws-border);background:var(--ws-bg);color:var(--ws-text);">
            <option value="">任意方向</option>
            <option value="in">充值流入</option>
            <option value="out">提币流出</option>
          </select>
          <button id="ws-rule-add" class="ws-tf-btn active" style="padding:6px 12px;">添加规则</button>
        </div>
        <div id="ws-rule-list" style="margin-top:12px;"></div>
      </div>`;

    const listEl = container.querySelector("#ws-rule-list");
    const drawList = () => {
      if (!state.rules.length) {
        listEl.innerHTML = `<div class="ws-muted" style="font-size:12px;">暂无自定义预警规则</div>`;
        return;
      }
      listEl.innerHTML = state.rules
        .map((r, idx) => {
          const dirText = r.dir === "in" ? "充值流入" : r.dir === "out" ? "提币流出" : "任意方向";
          return `<div style="display:flex;justify-content:space-between;align-items:center;padding:8px 0;border-bottom:1px solid var(--ws-border);font-size:13px;">
            <span>${esc(r.coin || "全部币种")} · ${dirText} · ≥ ${fmtUsd(r.usd)}</span>
            <button class="ws-copy-btn" data-del-rule="${idx}">删除</button>
          </div>`;
        })
        .join("");

      listEl.querySelectorAll("[data-del-rule]").forEach((btn) => {
        btn.addEventListener("click", () => {
          state.rules.splice(Number(btn.dataset.delRule), 1);
          saveRules();
          drawList();
        });
      });
    };

    container.querySelector("#ws-rule-add").addEventListener("click", () => {
      const coin = container.querySelector("#ws-rule-coin").value.trim().toUpperCase();
      const usd = Number(container.querySelector("#ws-rule-usd").value || 0);
      const dir = container.querySelector("#ws-rule-dir").value;
      if (usd <= 0) return;
      state.rules.push({ coin, usd, dir });
      saveRules();
      drawList();
      evaluateAlerts(filteredWhales());
    });

    drawList();
  }

  function renderLeaderboard(container) {
    const exs = (state.data && state.data.exchanges) || [];
    if (exs.length) {
      container.innerHTML = `<div class="ws-card"><div class="ws-card-title">交易所资金流榜（Blockmetric 24h）</div>` +
        exs.slice(0, 20).map((e) => { const net = e.outUsd - e.inUsd;
          return `<div class="ws-row"><span><b>${esc(e.exchange)}</b> <span class="ws-muted">${esc((e.assets || []).slice(0, 4).join("/"))}</span></span><span class="v">流入 ${fmtUsd(e.inUsd)} · 流出 ${fmtUsd(e.outUsd)} · <span class="${net >= 0 ? "ws-bull" : "ws-bear"}">${net >= 0 ? "净流出" : "净流入"} ${fmtUsd(Math.abs(net))}</span></span></div>`; }).join("") +
        `</div>`;
      return;
    }
    const items = filteredWhales();
    const agg = new Map();
    for (const it of items) {
      const seen = new Set();
      for (const [label, cat] of [[it.from_label || it.from, it.from_category],
                                  [it.to_label || it.to, it.to_category]]) {
        if (!label || label === "未知地址" || seen.has(label)) continue;
        seen.add(label);
        const cur = agg.get(label) || { label, cat: cat || "unknown", n: 0, usd: 0 };
        cur.n += 1; cur.usd += Number(it.usd || 0);
        agg.set(label, cur);
      }
    }
    const rows = [...agg.values()].sort((a, b) => b.usd - a.usd);
    container.innerHTML = `
      <div class="ws-card">
        <div class="ws-card-title">巨鲸地址榜（当前窗口实时聚合）</div>
        <input id="ws-lb-search" placeholder="搜索地址/标签" style="padding:6px 8px;border-radius:6px;border:1px solid var(--ws-border);background:var(--ws-bg);color:var(--ws-text);margin:8px 0;">
        <div class="ws-table-wrap"><table class="ws-table">
          <thead><tr><th>实体标签 / 地址</th><th>类型</th><th>笔数</th><th>累计 USD</th><th></th></tr></thead>
          <tbody id="ws-lb-body"></tbody></table></div>
      </div>`;
    const draw = (q) => {
      const list = rows.filter((r) => !q || r.label.toLowerCase().includes(q));
      container.querySelector("#ws-lb-body").innerHTML = list.length
        ? list.map((r) => `<tr><td>${esc(r.label)}</td><td>${esc(r.cat)}</td><td>${r.n}</td>
            <td style="font-weight:600;">${fmtUsd(r.usd)}</td>
            <td><button class="ws-copy-btn" data-copy="${esc(r.label)}">复制</button></td></tr>`).join("")
        : `<tr><td colspan="5" class="ws-muted">当前窗口暂无活跃地址</td></tr>`;
      container.querySelectorAll("[data-copy]").forEach((b) =>
        b.addEventListener("click", () => copyText(b.dataset.copy)));
    };
    draw("");
    container.querySelector("#ws-lb-search").addEventListener("input", (e) =>
      draw(e.target.value.trim().toLowerCase()));
  }

  function renderPlaceholder(container, title, desc) {
    container.innerHTML = `
      <div class="ws-card">
        <div class="ws-card-title">${title}</div>
        <div class="ws-muted" style="font-size:13px;line-height:1.6;">${desc}</div>
      </div>`;
  }

  function renderActiveView() {
    const body = document.getElementById("ws-content");
    if (!body) return;
    switch (state.activeView) {
      case "overview":
        renderOverview(body);
        break;
      case "feed":
        renderFeed(body);
        break;
      case "rules":
        renderRules(body);
        break;
      case "derivatives": {
        const dv = (state.data && state.data.derivatives) || {};
        body.innerHTML = `<div class="ws-card"><div class="ws-card-title">衍生品与宏观（OKX）
          <span style="float:right;">${["SOL","HYPE","DOGE","XRP"].map((c)=>`<button class="ws-deriv-coin" data-coin="${c}" style="margin-left:6px;">${c}</button>`).join("")}
          <input id="ws-deriv-input" placeholder="币种" style="width:64px;margin-left:6px;"><button id="ws-deriv-go">查</button></span></div>
          <div id="ws-deriv-body" class="ws-muted" style="font-size:13px;margin-bottom:8px;"></div>
          <div class="ws-table-wrap"><table class="ws-table">
          <thead><tr><th></th><th>资金费率</th><th>持仓量</th><th>OI 1h</th><th>多空比</th><th>多单爆仓</th><th>空单爆仓</th></tr></thead>
          <tbody>${["BTC", "ETH"].map((c) => { const x = dv[c] || {}; return `<tr><td>${c}</td>
            <td>${x.funding != null ? x.funding.toFixed(4) + "%" : "—"}</td>
            <td>${fmtUsd(x.oi_usd)}</td>
            <td>${x.oi_change_1h != null ? x.oi_change_1h.toFixed(2) + "%" : "—"}</td>
            <td>${x.ls_ratio != null ? x.ls_ratio.toFixed(2) : "—"}</td>
            <td>${fmtUsd(x.liq_long)}</td><td>${fmtUsd(x.liq_short)}</td></tr>`; }).join("")}
          </tbody></table></div>
          <div id="ws-deriv-extra"></div></div>`;
        loadDerivExtra();
        break;
      }
      case "leaderboard":
        renderLeaderboard(body);
        break;
      case "insights":
        renderInsights(body);
        break;
      case "api":
        body.innerHTML = `<div class="ws-card"><div class="ws-card-title">API 接入与配额监控</div>
          <div id="ws-api-body" class="ws-muted">加载中…</div></div>`;
        fetch("/api/market/status").then((r) => r.json()).then((s) => {
          const el = document.getElementById("ws-api-body");
          if (el) el.innerHTML = `<pre style="white-space:pre-wrap;font-size:12px;">${esc(JSON.stringify(s, null, 2))}</pre>`;
        }).catch(() => {
          const el = document.getElementById("ws-api-body");
          if (el) el.textContent = "状态拉取失败";
        });
        break;
    }
  }

  async function fetchMarket() {
    notifyToast("市场风向刷新中…");
    const active = document.hidden ? 0 : 1;
    try {
      const res = await fetch(`/api/market?active=${active}&tf=${state.tf}`);
      if (!res.ok) return;
      state.data = await res.json();
      evaluateAlerts(filteredWhales());
      renderActiveView();
      notifyToast("✓ 市场风向已更新");
    } catch (e) {
      console.warn("[WhaleScope] fetch failed:", e);
      notifyToast("市场风向拉取失败，请稍后重试");
    }
  }

  function mount(rootEl) {
    if (!rootEl) return;
    rootEl.innerHTML = `
      <div class="ws-shell">
        <aside id="ws-sidebar" class="ws-sidebar"></aside>
        <section class="ws-main">
          <div class="ws-topbar">
            <div class="ws-controls">
              <button id="ws-drawer-btn" class="ws-drawer-toggle">菜单</button>
              <strong style="font-size:14px;">市场风向 · WhaleScope CN</strong>
            </div>
            <div class="ws-controls">
              <label class="ws-toggle-label">
                <input type="checkbox" id="ws-noise-toggle" ${state.filterNoise ? "checked" : ""} />
                过滤内部划转/做市噪音
              </label>
              <div class="ws-tf-group">
                <button class="ws-tf-btn ${state.tf === "1h" ? "active" : ""}" data-tf="1h">1H</button>
                <button class="ws-tf-btn ${state.tf === "24h" ? "active" : ""}" data-tf="24h">24H</button>
              </div>
              <button id="ws-refresh-btn" class="ws-copy-btn">刷新</button>
            </div>
          </div>
          <div id="ws-content"></div>
        </section>
      </div>`;

    rootEl.querySelector("#ws-drawer-btn").addEventListener("click", () => {
      rootEl.querySelector("#ws-sidebar").classList.toggle("open");
    });

    rootEl.querySelector("#ws-noise-toggle").addEventListener("change", (e) => {
      state.filterNoise = e.target.checked;
      localStorage.setItem(LS_NOISE, state.filterNoise ? "1" : "0");
      renderActiveView();
    });

    rootEl.querySelectorAll("[data-tf]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.tf = btn.dataset.tf;
        localStorage.setItem(LS_TF, state.tf);
        rootEl.querySelectorAll("[data-tf]").forEach((b) => b.classList.toggle("active", b.dataset.tf === state.tf));
        fetchMarket();
      });
    });

    rootEl.querySelector("#ws-refresh-btn").addEventListener("click", fetchMarket);

    renderSidebar();
    renderActiveView();
    fetchMarket();
  }

  window.WhaleScopeMarket = { mount, refresh: fetchMarket };
})();

  function fmtUsd(v) {
    if (v >= 1e8) return (v / 1e8).toFixed(2) + "亿";
    if (v >= 1e4) return (v / 1e4).toFixed(1) + "万";
    return String(Math.round(v));
  }
  function liqBars(list, side, color) {
    if (!list || !list.length) return `<div class="ws-muted">${side}单清算区：近价无</div>`;
    const max = Math.max(...list.map((b) => b.usd)) || 1;
    return list.map((b) => `<div style="display:flex;align-items:center;gap:8px;margin:3px 0;">
      <span style="width:118px;text-align:right;font-variant-numeric:tabular-nums;">${side} ${esc(b.px)} <span class="ws-muted">${b.dist > 0 ? "+" : ""}${b.dist}%</span></span>
      <span style="flex:1;background:rgba(255,255,255,.06);border-radius:4px;height:14px;"><span style="display:block;height:14px;border-radius:4px;background:${color};opacity:.75;width:${Math.max(4, b.usd / max * 100)}%"></span></span>
      <span style="width:76px;font-variant-numeric:tabular-nums;">${fmtUsd(b.usd)}</span></div>`).join("");
  }
  function derivCoins() { try { return JSON.parse(localStorage.getItem("wsDerivCoins") || "[]"); } catch (e) { return []; } }
  function saveDerivCoin(coin) { const l = derivCoins(); if (!l.includes(coin)) { l.push(coin); localStorage.setItem("wsDerivCoins", JSON.stringify(l)); } }
  async function derivRow(coin) {
    const r = await fetch("/api/market/deriv?coin=" + encodeURIComponent(coin));
    const x = await r.json();
    if (x.error) return `<div class="ws-row"><span><b>${esc(coin)}</b></span><span class="v ws-muted">${esc(x.error)} <button class="ws-deriv-del" data-coin="${esc(coin)}">删</button></span></div>`;
    const px = x.px_change_1h, oi = x.oi_change_1h;
    const quad = (px == null || oi == null) ? "" : px >= 0 && oi >= 0 ? "价涨+OI涨 · 新多进场" : px >= 0 ? "价涨+OI跌 · 空头回补" : oi >= 0 ? "价跌+OI涨 · 新空进场" : "价跌+OI跌 · 多头离场";
    return `<div class="ws-row"><span><b>${esc(x.coin)}</b> <span class="ws-muted">${quad}</span></span><span class="v">费率 ${x.funding != null ? x.funding.toFixed(4) + "%" : "—"} · OI ${fmtUsd(x.oi_usd)} (${oi != null ? (oi >= 0 ? "+" : "") + oi.toFixed(2) + "%" : "—"}) · 多空比 ${x.ls_ratio != null ? x.ls_ratio.toFixed(2) : "—"}${x.top_ls_account != null ? ` · 大户人数 ${x.top_ls_account.toFixed(2)}/仓位 ${x.top_ls_position != null ? x.top_ls_position.toFixed(2) : "—"}` : ""} <button class="ws-deriv-del" data-coin="${esc(x.coin)}">删</button></span></div>`;
  }
  async function loadDerivExtra() {
    const el = document.getElementById("ws-deriv-extra");
    if (!el) return;
    const coins = derivCoins();
    if (!coins.length) { el.innerHTML = ""; return; }
    el.innerHTML = (await Promise.all(coins.map(derivRow))).join("");
  }
  async function loadDeriv(coin) {
    const el = document.getElementById("ws-deriv-body");
    if (!el) return;
    el.textContent = coin + " 加载中…";
    try {
      const r = await fetch("/api/market/deriv?coin=" + encodeURIComponent(coin));
      const x = await r.json();
      if (x.error) { el.textContent = x.error; return; }
      saveDerivCoin(x.coin);
      const px = x.px_change_1h, oi = x.oi_change_1h;
      const quad = (px == null || oi == null) ? "" : px >= 0 && oi >= 0 ? "价涨+OI涨 · 新多进场" : px >= 0 ? "价涨+OI跌 · 空头回补" : oi >= 0 ? "价跌+OI涨 · 新空进场" : "价跌+OI跌 · 多头离场";
      el.innerHTML = `<div class="ws-row"><span><b>${esc(x.coin)}</b> <span class="ws-muted">${quad}</span></span><span class="v">费率 ${x.funding != null ? x.funding.toFixed(4) + "%" : "—"} · OI ${fmtUsd(x.oi_usd)} (${oi != null ? (oi >= 0 ? "+" : "") + oi.toFixed(2) + "%" : "—"}) · 多空比 ${x.ls_ratio != null ? x.ls_ratio.toFixed(2) : "—"} · 多单爆仓 ${fmtUsd(x.liq_long)} · 空单爆仓 ${fmtUsd(x.liq_short)}</span></div>`;
    } catch (e) { el.textContent = "衍生品数据拉取失败"; }
  }
  async function loadLiq(coin) {
    window.__wsLiqCoin = coin;
    const el = document.getElementById("ws-liq-body");
    if (!el) return;
    el.textContent = "加载中…";
    try {
      const ctl = new AbortController(); setTimeout(() => ctl.abort(), 20000);
      const r = await fetch("/api/market/liq?coin=" + encodeURIComponent(coin), { signal: ctl.signal });
      const d = await r.json();
      if (d.error) { el.textContent = d.error; return; }
      const tot = d.liq24h.long + d.liq24h.short || 1;
      const sp = Math.round(d.liq24h.short / tot * 100);
      el.innerHTML =
        esc(d.coin) + " 当前 " + esc(d.mark) + (d.has_key ? "" : "（免Key试用额度，填Key后更稳）") + "<br>" +
        liqBars(d.above, "空", "#f87171") + liqBars(d.below, "多", "#34d399") +
        "近24h爆仓：多单 " + fmtUsd(d.liq24h.long) + "（" + (100 - sp) + "%）· 空单 " +
        fmtUsd(d.liq24h.short) + "（" + sp + "%）" +
        (sp >= 60 ? "，空头爆仓为主，上涨挤压空单" : sp <= 40 ? "，多头爆仓为主，下跌挤压多单" : "，多空爆仓均衡");
    } catch (e) { el.textContent = "清算数据拉取失败（超时或网络问题），点币种按钮重试"; }
  }
  document.addEventListener("click", (e) => {
    const b = e.target.closest && e.target.closest(".ws-liq-coin");
    if (b) loadLiq(b.dataset.coin);
    const del = e.target.closest && e.target.closest(".ws-deriv-del");
    if (del) { localStorage.setItem("wsDerivCoins", JSON.stringify(derivCoins().filter((c) => c !== del.dataset.coin))); loadDerivExtra(); const b2 = document.getElementById("ws-deriv-body"); if (b2) b2.innerHTML = ""; return; }
    const db = e.target.closest && e.target.closest(".ws-deriv-coin");
    if (db) loadDeriv(db.dataset.coin);
    if (e.target.id === "ws-deriv-go2") {
      const v = document.getElementById("ws-deriv-input2").value.trim();
      if (v) { saveDerivCoin(v.toUpperCase()); loadDerivExtra(); }
    }
    if (e.target.id === "ws-deriv-go") {
      const v = document.getElementById("ws-deriv-input").value.trim();
      if (v) loadDeriv(v.toUpperCase());
    }
    if (e.target.id === "ws-liq-go") {
      const v = document.getElementById("ws-liq-input").value.trim();
      if (v) loadLiq(v.toUpperCase());
    }
  });
  setTimeout(() => loadLiq("ETH"), 800);
