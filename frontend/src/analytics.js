import "./databaseNavigation.js";
import Chart from "chart.js/auto";
import "./abrain.css";
import { initializeHub } from "./hub.js";
import { annotateMetric, metricCellHtml, metricDefinitionHtml, comparisonHtml, dimensionTableHtml, pageGuideHtml } from "./metricDisplay.js";
Chart.defaults.color = "#aeb7c7";
Chart.defaults.borderColor = "rgba(255,255,255,.09)";
const $ = (id) => document.getElementById(id);
const esc = (v) =>
  String(v ?? "—").replace(
    /[&<>"']/g,
    (c) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[
        c
      ],
  );
const text = (id, v) => {
  $(id).textContent = v ?? "—";
};
const money = (v, c) =>
  v == null
    ? "未返回"
    : `${c} ${Number(v).toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
const num = (v) => (v == null ? "—" : Number(v).toLocaleString("zh-CN"));
const pct = (v) =>
  v == null ? "无可比基期" : `${v > 0 ? "+" : ""}${v.toFixed(1)}%`;
const change = (a, b) =>
  a != null && b != null && Number(b) !== 0
    ? ((Number(a) - Number(b)) / Math.abs(Number(b))) * 100
    : null;
const date = (d) =>
  `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
const add = (d, n) => new Date(d.getFullYear(), d.getMonth(), d.getDate() + n);
function parse(v) {
  const m = v.trim().match(/^(\d{4})[-/](\d{1,2})[-/](\d{1,2})$/);
  if (!m) return null;
  const d = new Date(+m[1], +m[2] - 1, +m[3]);
  return d.getFullYear() === +m[1] &&
    d.getMonth() === +m[2] - 1 &&
    d.getDate() === +m[3]
    ? d
    : null;
}
const today = new Date();
today.setHours(0, 0, 0, 0);
const yesterday = add(today, -1);
const state = {
  site: "MY",
  store: "ALL",
  start: add(yesterday, -6),
  end: yesterday,
  draftStart: add(yesterday, -6),
  draftEnd: yesterday,
  left: new Date(today.getFullYear(), today.getMonth(), 1),
  first: true,
  mode: "detail",
  expense: null,
  sku: "all",
  sort: "orders",
};
let shops = [],
  report = null,
  generation = 0,
  controller = null,
  job = null,
  timer = null,
  chatBusy = false,
  detail = null,
  detailVersion = 0;
const charts = {};
const automaticRequests = new Set();
let displayedProgress = -1;
let displayedDataVersion = null;
const names = {
  orders: "订单与省州",
  finance: "结算与费用",
  affiliate: "联盟与达人",
  performance: "渠道归因GMV",
  videos: "商品关联视频",
};
const statuses = {
  complete: "完整读取",
  partial: "部分数据",
  missing: "未同步",
};
const params = () => ({
  site: state.site,
  shop_id: state.store,
  start_date: date(state.start),
  end_date: date(state.end),
});
const query = () => new URLSearchParams(params()).toString();
const current = () => (report?.shops.length === 1 ? report.shops[0] : null);
async function api(path, options = {}) {
  const r = await fetch(path, {
    ...options,
    headers: {
      "Content-Type": "application/json",
      "X-Shop-ID": localStorage.getItem("shop") || "default",
      ...(sessionStorage.getItem("token")
        ? { Authorization: "Bearer " + sessionStorage.getItem("token") }
        : {}),
      ...options.headers,
    },
  });
  if (!r.ok) {
    const d = await r.json().catch(() => ({}));
    throw Error(
      r.status === 401
        ? "请返回运营助手，在连接与设置中填写工作台访问令牌。"
        : typeof d.detail === "string"
          ? d.detail
          : "请求失败，请检查筛选和连接。",
    );
  }
  return r;
}
const json = async (path, options) => (await api(path, options)).json();
function status(message, error = false) {
  $("dataStatus").classList.toggle("error", error);
  text("dataStatus", message);
}
function chart(id, type, rows, label, opts = {}) {
  charts[id]?.destroy();
  const canvas = $(id),
    box = canvas.parentElement;
  const prefixes = {regionChart:"dimension|regions|",orderStatusChart:"dimension|statuses|",unsignedReasonChart:"dimension|cancellation_reasons|",hourChart:"dimension|hours|",channelChart:"channel|"};
  let entries=Object.entries(current()?.comparisons || {}).filter(([key])=>prefixes[id] && key.startsWith(prefixes[id])).map(([,value])=>value);
  if(id === "compareChart")entries=(report?.shops || []).map(row=>row.comparisons?.["orders.total"]?{...row.comparisons["orders.total"],label:row.shop.name}:null).filter(Boolean);
  if(id === "expenseChart" && state.expense) entries=["has_orders","no_orders","unknown_orders"].map(field=>current()?.comparisons?.[`expense|${state.expense}|${field}`]).filter(Boolean);
  let panel=box.parentElement.querySelector(`[data-chart-comparisons="${id}"]`);
  if(!panel){panel=document.createElement("div");panel.dataset.chartComparisons=id;box.insertAdjacentElement("afterend",panel);}
  const expanded=panel.querySelector("details")?.open;
  panel.innerHTML=entries.length?dimensionTableHtml(entries,report):"";
  if(expanded && panel.querySelector("details"))panel.querySelector("details").open=true;
  box.querySelector(".chart-empty")?.remove();
  canvas.hidden = !rows.length;
  if (!rows.length) {
    const note = document.createElement("div");
    note.className = "chart-empty";
    note.textContent = "当前筛选没有可用数据";
    box.append(note);
    return;
  }
  charts[id] = new Chart(canvas, {
    type,
    data: {
      labels: rows.map((r) => r.label),
      datasets: [
        {
          label,
          data: rows.map((r) => (r.value == null ? null : Number(r.value))),
          backgroundColor:
            type === "doughnut"
              ? [
                  "#2dd4bf",
                  "#2563eb",
                  "#f59e0b",
                  "#e11d48",
                  "#64748b",
                  "#94a3b8",
                ]
              : "#2dd4bf",
          borderColor: "#2dd4bf",
          borderWidth: type === "line" ? 2 : 0,
          borderRadius: 5,
          tension: 0.25,
          pointRadius: 2,
        },
      ...((type === "bar" || type === "line") && entries.length ? [["前一周期","previous","#d8ac70"],["去年同期","year_ago","#a895e8"]].map(([title,key,color])=>({
        label:title,data:rows.map(row=>{const e=entries.find(v=>v.label === row.label);const v=e?.[key];return v?.baseline != null && !["missing_baseline","partial_baseline"].includes(v.status)?Number(v.baseline):null;}),
        backgroundColor:color,borderColor:color,borderWidth:2,borderRadius:4,pointRadius:2,tension:.25,
      })) : []),
      ],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      animation: false,
      plugins: { legend: { display: type === "doughnut" || entries.length > 0, position: "bottom" } },
      ...(type === "doughnut"
        ? {}
        : {
            scales: {
              [opts.indexAxis === "y" ? "x" : "y"]: { beginAtZero: true },
            },
          }),
      ...opts,
    },
  });
}
const rowsHtml = (rows, fn) =>
  rows.length
    ? rows.map(fn).join("")
    : '<tr><td colspan="8" class="empty-data">当前筛选没有可用记录</td></tr>';
function view(mode) {
  state.mode = mode;
  document
    .querySelectorAll("#viewModeGroup button")
    .forEach((b) => b.classList.toggle("active", b.dataset.mode === mode));
  $("detailView").classList.toggle("hidden", mode !== "detail");
  $("compareView").classList.toggle("hidden", mode !== "compare");
}
function filters() {
  const sites = [...new Set(shops.map((s) => s.region))];
  $("siteSelect").innerHTML =
    sites
      .map((s) => `<option value="${esc(s)}">站点：${esc(s)}</option>`)
      .join("") + '<option value="ALL">全部站点 · 按原币对比</option>';
  $("siteSelect").value = state.site;
  const selected = shops.filter(
    (s) => state.site === "ALL" || s.region === state.site,
  );
  if (!selected.some((s) => s.id === state.store)) state.store = "ALL";
  $("storeSelect").innerHTML =
    '<option value="ALL">全部已授权店铺</option>' +
    selected
      .map((s) => `<option value="${esc(s.id)}">${esc(s.name)}</option>`)
      .join("");
  $("storeSelect").value = state.store;
}
function coverage() {
  let cards = "";
  for (const r of report?.shops || [])
    for (const period of ["current", "previous", "year_ago"])
      for (const [s, c] of Object.entries(r[period]?.coverage || {})) {
        const sourceLabels = {platform_affiliate_orders_v1:"联盟达人订单表",platform_order_financial_summaries_v1:"订单财务汇总表",local_database:"原经营缓存"};
        const sourceInfo = c.storage ? `<br>数据来源：${esc(sourceLabels[c.storage] || c.storage)}` : "";
        const scheduleInfo = c.update_schedule ? `<br>${esc(c.update_schedule)}` : "";
        const observedInfo = c.observed_until ? `<br>数据截至：${esc(new Date(c.observed_until * 1000).toLocaleString("zh-CN"))}` : "";
        cards += `<div class="coverage-item"><strong>${esc(r.shop.name)} · ${period === "current" ? "本期" : period === "previous" ? "对比期" : "去年同期"}</strong><br>${names[s]}：${c.unavailable_reason ? esc(c.unavailable_reason) : statuses[c.status]}${c.stale && !c.unavailable_reason ? " · 可刷新" : ""}<br>${c.retrieved_at ? new Date(c.retrieved_at * 1000).toLocaleString("zh-CN") : "未获取"}${sourceInfo}${scheduleInfo}${observedInfo}${c.data_warning ? `<br><strong>${esc(c.data_warning)}</strong>` : ""}<br>来源证据 ${c.evidence.length} 项${c.last_attempt?.status === "failed" ? `<br><strong>最近刷新失败${c.last_attempt.platform_code ? "（平台码 " + c.last_attempt.platform_code + "）" : ""}，当前保留上次成功快照</strong>` : ""}</div>`;
      }
  $("coverageContent").innerHTML =
    '<p class="source-note">全页按店铺当地订单创建日期；结算归属这些订单，尚无流水不计为零结算。未知不补0，金额保留原币。</p><div class="coverage-grid">' +
    cards +
    "</div>";
}
function metricInline(key, definition) {
  return metricCellHtml(current()?.comparisons?.[key], definition, {...report,instance:key});
}
function renderOrderStatuses(orders,coverage){
  const aliases={'未支付':'UNPAID','暂挂':'ON_HOLD','待发货':'AWAITING_SHIPMENT','部分发货':'PARTIALLY_SHIPPING','待揽收':'AWAITING_COLLECTION','运输中':'IN_TRANSIT','已签收':'DELIVERED','已完成':'COMPLETED','已取消':'CANCELLED'};
  const keys=[...document.querySelectorAll('[data-order-status]')].map(c=>c.dataset.orderStatus);
  let counts=orders?.status_counts;
  if(!counts&&Array.isArray(orders?.statuses)){
    counts=Object.fromEntries(keys.map(k=>[k,0]));
    for(const row of orders.statuses){const raw=aliases[row.label]||row.label,key=keys.includes(raw)?raw:'OTHER';counts[key]+=Number(row.value);}
  }
  let sum=0;
  for(const card of document.querySelectorAll('[data-order-status]')){
    const key=card.dataset.orderStatus,value=counts?.[key],known=Number.isFinite(value);
    if(known)sum+=value;
    card.classList.toggle('hidden',['PARTIALLY_SHIPPING','OTHER'].includes(key)&&(!known||value===0));
    const nodes=card.querySelectorAll('[id]');nodes[0].textContent=known?String(value):'—';nodes[1].textContent=known&&orders?.total?((value/orders.total)*100).toFixed(1)+'%':'—';
  }
  const host=$('orderStatusBalance');
  host.textContent=!orders?'等待订单数据，暂不能核对状态合计。':!counts?'状态明细未返回，暂不能核对合计。':sum!==orders.total?`状态合计 ${sum} 单，与总订单 ${orders.total} 单不一致，请核查数据。`:`${coverage?.status==='complete'?'':'已读取订单：'}状态合计 ${sum} 单 ＝ 总订单 ${orders.total} 单。按创建周期筛选，取最近同步状态；佣金不参与数量合计。`;
}
function metricAnnotations() {
  const definitions = {
    kpiTotalOrders:["orders.total"],
    kpiGmvAov:["performance.gmv","performance.avg_order_value"],
    kpiCreatorCommTotal:["affiliate.actual_total"],kpiCreatorCommSplit:["affiliate.actual_std","affiliate.actual_ads"],
    netSettlementVal:["finance.net_settlement"],revAndFeeVal:["finance.revenue","finance.fees"],revAndFeeCompare:["finance.statement_transaction_difference"],
    abnormalSettleVal:["finance.paid_statement_amount"],settledBadge:["finance.statement_count","finance.order_count"],unpaidPlusNegTotal:["finance.adjustment_count"],
    totalExpenseSumLabel:["finance.expense_field_count"],regionTotalBadge:["orders.total"],unsignedBadge:["orders.cancelled"],
  };
  for(const [prefix,kind] of [["normal","positive"],["unpaid","zero"],["neg","negative"]]){
    definitions[prefix+"PayoutCount"]=[`finance.${kind}.orders`];definitions[prefix+"PayoutAmt"]=[`finance.${kind}.amount`];definitions[prefix+"PayoutPct"]=[`finance.${kind}.share`];
  }
  if(state.expense){for(const [id,field] of [["inspHasCount","has_orders"],["inspNoCount","no_orders"],["inspShareRatio","share_pct"]])definitions[id]=[`expense|${state.expense}|${field}`];}
  for(const card of document.querySelectorAll('[data-order-status]')){
    const status=card.dataset.orderStatus,ids=[...card.querySelectorAll('[id]')].map(n=>n.id);
    definitions[ids[0]]=['orders.status_'+status];definitions[ids[1]]=['orders.status_'+status+'_rate'];
  }
  for(const [id,keys] of Object.entries(definitions))annotateMetric($(id),keys,report,current()?.comparisons);
  let guide=$("analyticsMetricGuide");if(!guide){guide=document.createElement("div");guide.id="analyticsMetricGuide";$("dataStatus").insertAdjacentElement("beforebegin",guide);guide.innerHTML=pageGuideHtml("analytics");}
  let ranges=$("metricPeriodRanges");if(!ranges){ranges=document.createElement("div");ranges.id="metricPeriodRanges";ranges.className="metric-range-strip";guide.append(ranges);}
  ranges.textContent=`环比：${report?.previous_window.start_date} — ${report?.previous_window.end_date} · 同比：${report?.year_ago_window?.start_date || "未提供"} — ${report?.year_ago_window?.end_date || "未提供"} · 比例变化用百分点，费用按金额规模比较。${(current()?.comparison_warnings || []).join(" ")}`;
  const headerDefinitions={"本周期销量":"sku.units","上周期销量":"sku.units","变化幅度":"sku.units","视频数据联动":"sku.product_video_count","排名":"rank","联盟订单 / 件数":"creator.orders","已知实际佣金基数":"creator.actual_base","已结算计佣销售额":"creator.actual_base","标准佣金":"creator.actual_std","广告佣金":"creator.actual_ads","佣金合计":"creator.actual_total","已结算订单数":"finance.order_count","总结算金额":"finance.net_settlement","取消率":"orders.cancelled_rate","达人标准佣金":"affiliate.actual_std","达人广告佣金":"affiliate.actual_ads"};
  for(const th of document.querySelectorAll("#dashboardView th")){
    const label=th.dataset.metricLabel || th.textContent.trim();th.dataset.metricLabel=label;
    if(headerDefinitions[label])th.innerHTML=esc(label === "已知实际佣金基数" ? "已结算计佣销售额" : label)+metricDefinitionHtml(headerDefinitions[label],report);
  }
}
function definitionIdentity(node) {
  const owner=node.closest("[data-metric-instance],[data-metric-key],[data-metric-for]");
  return [node.dataset.definition,owner?.dataset.metricInstance || owner?.dataset.metricKey || owner?.dataset.metricFor || node.closest("th")?.dataset.metricLabel,node.closest("[data-shop]")?.dataset.shop,node.closest("[data-chart-comparisons]")?.dataset.chartComparisons].join("::");
}
function renderSyncAlerts() {
  let host = $("syncAlerts");
  if (!host) {
    host = document.createElement("div");host.id = "syncAlerts";
    $("dataStatus").insertAdjacentElement("afterend", host);
  }
  host.innerHTML = (report?.sync_alerts || []).map(alert => {
    const shop = report.shops.find(s => s.shop.id === alert.shop_id)?.shop.name || alert.shop_id;
    const lastSuccess = alert.last_success_at ? new Date(alert.last_success_at * 1000).toLocaleString("zh-CN") : "启用告警后尚无完整成功记录";
    return `<div class="sync-alert" role="alert"><strong>同步告警 · ${esc(shop)}</strong><p>${esc(alert.message)}</p><small>最近完整成功：${esc(lastSuccess)}。已保留上次成功数据；完整同步成功后自动解除。</small></div>`;
  }).join("");
}
function render() {
  renderSyncAlerts();
  const expandedDefinitions=new Set([...document.querySelectorAll("#dashboardView .metric-definition[open]")].map(definitionIdentity));
  const restoreDefinitions=()=>{for(const node of document.querySelectorAll("#dashboardView .metric-definition"))if(expandedDefinitions.has(definitionIdentity(node)))node.open=true;};
  if (document.activeElement !== $("startDateInput"))
    $("startDateInput").value = date(state.start).replaceAll("-", "/");
  if (document.activeElement !== $("endDateInput"))
    $("endDateInput").value = date(state.end).replaceAll("-", "/");
  text(
    "compareRangeText",
    report
      ? `${report.previous_window.start_date} — ${report.previous_window.end_date}`
      : "前一等长周期",
  );
  text(
    "activeWindowSubtitle",
    `${date(state.start)} — ${date(state.end)} · ${current()?.shop.timezone || "各店铺当地时间"} · 对比前一等长周期`,
  );
  coverage();
  sourceSummary();
  comparison();
  const r = current();
  document.querySelector('#viewModeGroup [data-mode="detail"]').disabled = !r;
  if (!r) {
    view("compare");
    restoreDefinitions();
    status(
      report?.shops.length
        ? "已按店铺原币展示横向对比，跨币种金额不相加。点击店铺行查看明细。"
        : "没有符合筛选条件的已授权店铺。",
    );
    return;
  }
  view(state.mode);
  const p = r.current,
    b = r.previous,
    c = r.shop.currency,
    o = p.orders,
    f = p.finance,
    a = p.affiliate;
  text("kpiTotalOrders", o && p.coverage.orders.status !== "complete" ? `已读取 ${num(o.total)}` : num(o?.total));
  $("kpiTotalOrders").classList.add("metric-button");
  $("kpiTotalOrders").onclick = () => openDetails("orders");
  renderOrderStatuses(o, p.coverage.orders);
  text(
    "kpiGmvAov",
    `全页按订单创建期 · 支付期平台GMV/AOV不混入`,
  );
  const comm =
    a?.actual_std != null || a?.actual_ads != null
      ? Number(a?.actual_std || 0) + Number(a?.actual_ads || 0)
      : null;
  text("kpiCreatorCommTotal", money(comm, c));
  text(
    "kpiCreatorCommSplit",
    `已知标准 ${money(a?.actual_std, c)} / 广告 ${money(a?.actual_ads, c)}`,
  );
  for (const [prefix, k] of [
    ["normal", "positive"],
    ["unpaid", "zero"],
    ["neg", "negative"],
  ]) {
    text(prefix + "PayoutCount", num(f?.[k]?.orders));
    text(prefix + "PayoutAmt", money(f?.[k]?.amount, c));
    text(
      prefix + "PayoutPct",
      p.coverage.finance.status !== 'complete' ? '同步未完成，暂不计算占比' : f?.order_count
        ? `占本期结算订单 ${((f[k].orders / f.order_count) * 100).toFixed(1)}%`
        : "无可用结算订单",
    );
  }
  text("normalPayoutRateBadge", `结算：${p.coverage.finance.status === "complete" ? "订单流水已查询" : statuses[p.coverage.finance.status]}`);
  text(
    "settledBadge",
    p.coverage.finance.status !== "complete" ? `已查 ${num(f?.cohort_order_count)} / ${num(o?.total)} 单 · 已取结算 ${num(f?.order_count)} 单` : `${num(f?.statement_count)} 份关联账单 · ${num(f?.order_count)} 单有结算流水`,
  );
  text("netSettlementVal", money(f?.net_settlement, c));
  text(
    "netSettlementCompare",
    `上期 ${money(b.finance?.net_settlement, c)}；完整性与增长率见指标旁`,
  );
  text("revAndFeeVal", `${money(f?.revenue, c)} / ${money(f?.fees, c)}`);
  text(
    "revAndFeeCompare",
    f?.statement_transaction_difference == null
      ? "账单与流水暂不可核对；金额不等于利润"
      : `账单减流水差额 ${money(f.statement_transaction_difference, c)} · ${Number(f.statement_transaction_difference) === 0 ? "已对平" : "待核对"}`,
  );
  text("abnormalSettleVal", money(f?.paid_statement_amount, c));
  text("unpaidPlusNegTotal", `无订单归属的调整不纳入本页`);
  $("payoutReasonList").innerHTML =
    (f?.statement_statuses || [])
      .map(
        (v) =>
          `<div class="reason-row"><strong>${esc(v.label)}</strong><span class="mono"> ${v.value} 份账单</span></div>`,
      )
      .join("") +
    `<p class="source-note">${f?.cohort_order_count != null ? `本期共 ${num(o?.total)} 单，已查询 ${num(f.cohort_order_count)} 单，尚待查询 ${o?.total != null ? num(Math.max(0,o.total-f.cohort_order_count)) : "—"} 单；已查订单中 ${num(f.unsettled_order_count)} 单暂无结算流水。${p.coverage.finance.status !== "complete" ? "以下数量和金额仅为已获取部分，不是整月结果。" : ""}` : ""}${esc(f?.note || "尚未同步结算流水。")}</p><button class="ai-chip-btn" id="settlementDetails">查看结算流水明细</button>`;
  $("settlementDetails").onclick = () => openDetails("settlement");
  const expenses = f?.expenses || [];
  text(
    "totalExpenseSumLabel",
    `非零费用字段 ${expenses.length} 项 · 正数可能为退费`,
  );
  if (!expenses.some((e) => e.id === state.expense))
    state.expense = expenses[0]?.id;
  $("expenseList").innerHTML = expenses.length
    ? expenses
        .map((e) => {
          const prev = b.finance?.expenses.find((v) => v.id === e.id);
          return `<div class="expense-metric-group"><button type="button" class="expense-item ${e.id === state.expense ? "active" : ""}" data-expense="${esc(e.id)}" style="width:100%;text-align:left"><div class="expense-top"><span><span class="expense-name">${esc(e.name)}</span><span class="expense-field mono">${esc(e.id)}</span></span><span class="mono">${money(e.amount, c)}</span></div><div class="expense-meta-mini"><span>非零 ${e.has_orders} 单 / 明确零 ${e.no_orders} 单 / 未知 ${e.unknown_orders} 单</span></div></button><div class="metric-annotation">${metricInline(`expense|${e.id}|amount`,"expense.amount")}<details class="dimension-comparisons"><summary>订单数及营收占比的环比 / 同比</summary>${["has_orders","no_orders","unknown_orders","share_pct"].map(field=>`<div class="metric-annotation-row"><span>${esc(current()?.comparisons?.[`expense|${e.id}|${field}`]?.label || field)}</span>${metricInline(`expense|${e.id}|${field}`,`expense.${field}`)}</div>`).join("")}</details></div></div>`;
        })
        .join("")
    : '<p class="empty-data">暂无非零费用明细；未同步不代表费用为零。</p>';
  $("expenseList")
    .querySelectorAll("[data-expense]")
    .forEach(
      (b) =>
        (b.onclick = () => {
          state.expense = b.dataset.expense;
          render();
        }),
    );
  expense(expenses.find((e) => e.id === state.expense));
  skus();
  creators();
  chart("regionChart", "bar", o?.regions || [], "订单数", { indexAxis: "y" });
  text("regionTotalBadge", `${num(o?.total)} 单 · 仅省州`);
  chart("orderStatusChart", "doughnut", o?.statuses || [], "订单数");
  chart(
    "unsignedReasonChart",
    "bar",
    o?.cancellation_reasons || [],
    "取消订单数",
  );
  text("unsignedBadge", `已取消 ${num(o?.cancelled)} 单`);
  chart(
    "hourChart",
    "line",
    o ? o.hours.map((v, i) => ({ label: `${i}:00`, value: v })) : [],
    "下单数量",
  );
  const peak = o ? Math.max(...o.hours) : 0;
  text(
    "peakHourBadge",
    !o
      ? "下单时段尚未读取"
      : peak
        ? `峰值 ${o.hours.indexOf(peak)}:00 · ${peak} 单`
        : "当前没有下单记录",
  );
  chart(
    "channelChart",
    "bar",
    p.performance?.channels || [],
    `归因GMV（${c}）`,
  );
  text(
    "channelTopBadge",
    `平台截至 ${p.performance?.latest_available_date || "未返回"}`,
  );
  insights();
  metricAnnotations();
  restoreDefinitions();
  if (!job || !["queued", "running"].includes(job.status))
    status(
      `已读取 ${r.shop.name} 的真实快照。${Object.values(p.coverage).some((v) => v.status !== "complete" && !v.unavailable_reason) ? "部分来源未同步或不完整，请查看来源状态。" : "适用来源已完整读取。"}订单与结算均按店铺当地订单创建日期统计。`,
    );
}
function expense(e) {
  const r = current(),
    c = r.shop.currency,
    prev = r.previous.finance?.expenses.find((v) => v.id === e?.id);
  text("inspTitle", e?.name || "请选择费用字段");
  text("inspSub", e ? `${e.id} · ${money(e.amount, c)}` : "没有可用非零费用");
  $("inspMomBadge").innerHTML = comparisonHtml(r.comparisons?.[`expense|${e?.id}|amount`]);
  text("inspHasCount", e ? `${e.has_orders} 单` : "—");
  text("inspHasRate", "点击数量查看订单");
  text("inspNoCount", e ? `${e.no_orders} 单` : "—");
  text(
    "inspNoNote",
    e ? `字段未知 ${e.unknown_orders} 单，未计入明确零` : "字段未返回",
  );
  text(
    "inspShareRatio",
    e?.share_pct == null ? "—" : `${e.share_pct.toFixed(1)}%`,
  );
  text(
    "inspShareFormula",
    e ? `绝对费用 ÷ 对应订单营收 ${money(e.base_revenue, c)}` : "无可计算营收",
  );
  for (const [id, zero] of [
    ["inspHasCount", false],
    ["inspNoCount", true],
  ]) {
    $(id).classList.toggle("metric-button", !!e);
    $(id).onclick = e ? () => openDetails("expense", e.id, zero) : null;
    $(id).setAttribute("role", "button");
    $(id).tabIndex = e ? 0 : -1;
    $(id).onkeydown = (event) => {
      if (e && ["Enter", " "].includes(event.key)) {
        event.preventDefault();
        openDetails("expense", e.id, zero);
      }
    };
  }
  chart(
    "expenseChart",
    "bar",
    e
      ? [
          { label: "非零费用", value: e.has_orders },
          { label: "明确零费用", value: e.no_orders },
          { label: "字段未知", value: e.unknown_orders },
        ]
      : [],
    "订单数",
  );
}
function skus() {
  const r = current();
  if (!r) return;
  const rows = r.skus.filter((v) =>
    state.sku === "up"
      ? v.unit_delta > 0
      : state.sku === "down"
        ? v.unit_delta < 0
        : true,
  );
  $("skuTableBody").innerHTML = rowsHtml(
    rows,
    (v) =>
      `<tr class="clickable-row" data-sku="${esc(v.id)}"><td><strong>${esc(v.name)}</strong><div class="mono">${esc(v.sku)}</div></td><td>${num(v.current_units)} 件${metricDefinitionHtml("sku.units",report)}</td><td>${num(v.previous_units)} 件</td><td>${comparisonHtml(r.comparisons?.[`sku|${v.id}|units`])}<small class="source-note">去年同期 ${num(v.year_units)} 件</small></td><td>${v.product_video_count == null ? "未获取视频" : `${v.product_video_count} 条商品关联视频`}<br><small>商品级，非SKU归因</small>${metricInline(`sku|${v.id}|product_video_count`,"sku.product_video_count")}</td><td>尚无SKU广告归因</td><td>仅展示证据，不推断涨跌原因</td></tr>`,
  );
  $("skuTableBody")
    .querySelectorAll("[data-sku]")
    .forEach(
      (tr) =>
        (tr.onclick = (event) => {
          if(event.target.closest("details"))return;
          const v = rows.find((s) => s.id === tr.dataset.sku);
          text(
            "skuDiagBox",
            `${v.sku}：本期 ${num(v.current_units)} 件，上期 ${num(v.previous_units)} 件。${pct(v.change_pct)}。已支付非取消订单件数，未扣售后退货；无充分证据判断视频或广告导致变化。`,
          );
          openDetails("sku", v.id);
        }),
    );
  if (!rows.length)
    text("skuDiagBox", "当前筛选没有SKU记录，或订单来源尚未同步。");
}
function creators() {
  const r = current();
  if (!r) return;
  const a = r.current.affiliate,
    c = r.shop.currency;
  const cards = [
    [
      "联盟订单 / 未分类",
      a ? `${a.affiliate_orders} / ${num(a.unclassified_orders)}` : "—",
      "未匹配不等于非达人或自营",
      ["affiliate.affiliate_orders","affiliate.unclassified_orders"],
    ],
    [
      "已知实际标准佣金",
      money(a?.actual_std, c),
      "仅SETTLED且明确返回金额的行",
      ["affiliate.actual_std"],
    ],
    [
      "已知实际广告佣金",
      money(a?.actual_ads, c),
      "空字段不补0；预估与实际分开",
      ["affiliate.actual_ads"],
    ],
  ];
  $("creatorSplitCards").innerHTML = cards
    .map(
      (v) =>
        `<div class="recon-stat-card"><div class="recon-stat-label">${v[0]}</div><div class="recon-stat-main mono">${v[1]}</div><div class="recon-stat-sub">${v[2]}</div>${(v[3] || []).map(key=>metricInline(key,key)).join("")}</div>`,
    )
    .join("");
  const key = { orders: "orders", stdComm: "actual_std", adComm: "actual_ads" }[
    state.sort
  ];
  const rows = [...(a?.creators || [])].sort(
    (x, y) => Number(y[key] ?? -Infinity) - Number(x[key] ?? -Infinity),
  );
  $("creatorTableBody").innerHTML = rowsHtml(rows, (v, i) => {
    const total =
      v.actual_std == null && v.actual_ads == null
        ? null
        : Number(v.actual_std || 0) + Number(v.actual_ads || 0);
    return `<tr><td>#${i + 1}</td><td><strong>@${esc(v.name)}</strong><div class="source-note">已结算 ${v.settled_lines}/${v.lines} 行</div>${metricInline(`creator|${v.name}|settled_lines`,"creator.settled_lines")}</td><td class="creator-metric-cell">${v.orders} 单${metricInline(`creator|${v.name}|orders`,"creator.orders")} / ${v.units} 件${metricInline(`creator|${v.name}|units`,"creator.units")}</td><td class="creator-metric-cell">${money(v.actual_base, c)}${metricInline(`creator|${v.name}|actual_base`,"creator.actual_base")}</td><td class="creator-metric-cell">${money(v.actual_std, c)}${metricInline(`creator|${v.name}|actual_std`,"creator.actual_std")}<div class="source-note">预估 ${money(v.estimated_std, c)} · 已知实际 ${v.actual_std_known_lines} 行</div>${metricInline(`creator|${v.name}|estimated_std`,"creator.estimated_std")}</td><td class="creator-metric-cell">${money(v.actual_ads, c)}${metricInline(`creator|${v.name}|actual_ads`,"creator.actual_ads")}<div class="source-note">预估 ${money(v.estimated_ads, c)} · 已知实际 ${v.actual_ads_known_lines} 行</div>${metricInline(`creator|${v.name}|estimated_ads`,"creator.estimated_ads")}</td><td class="creator-metric-cell">${money(total, c)}${metricInline(`creator|${v.name}|actual_total`,"creator.actual_total")}<div class="source-note">已知部分，非完整支出</div></td></tr>`;
  });
}
function comparison() {
  const rows = report?.shops || [];
  $("compareTableBody").innerHTML = rowsHtml(rows, (r) => {
    const p = r.current,
      f = p.finance,
      c = r.shop.currency,
      o = p.orders;
    return `<tr class="clickable-row" data-shop="${esc(r.shop.id)}"><td><strong>${esc(r.shop.name)}</strong><div>${esc(r.shop.region)} · ${statuses[p.coverage.finance.status]}</div></td><td>${c}</td><td>${num(f?.order_count)}${metricCellHtml(r.comparisons?.["finance.order_count"],"finance.order_count",report)}</td><td>${money(f?.net_settlement, c)}${metricCellHtml(r.comparisons?.["finance.net_settlement"],"finance.net_settlement",report)}</td><td>${comparisonHtml(r.comparisons?.["finance.net_settlement"])}</td><td>${o?.total ? ((o.cancelled / o.total) * 100).toFixed(1) + "%" : "—"}${metricCellHtml(r.comparisons?.["orders.cancelled_rate"],"orders.cancelled_rate",report)}</td><td>${money(p.affiliate?.actual_std, c)}${metricCellHtml(r.comparisons?.["affiliate.actual_std"],"affiliate.actual_std",report)}</td><td>${money(p.affiliate?.actual_ads, c)}${metricCellHtml(r.comparisons?.["affiliate.actual_ads"],"affiliate.actual_ads",report)}</td></tr>`;
  });
  $("compareTableBody")
    .querySelectorAll("[data-shop]")
    .forEach(
      (tr) =>
        (tr.onclick = (event) => {
          if(event.target.closest("details"))return;
          const s = shops.find((s) => s.id === tr.dataset.shop);
          state.site = s.region;
          state.store = s.id;
          filters();
          view("detail");
          load();
        }),
    );
  chart(
    "compareChart",
    "bar",
    rows.map((r) => ({
      label: r.shop.name,
      value: r.current.orders?.total ?? null,
    })),
    "当前创建日期窗口订单数",
  );
}
function insights() {
  const r = current(),
    p = r.current,
    o = p.orders,
    f = p.finance;
  const signals = [
    [
      "订单状态",
      o
        ? `本期 ${o.total} 单，已签收/完成 ${o.delivered} 单，已取消 ${o.cancelled} 单。在途和待发 ${o.in_transit} 单单独统计。`
        : "订单尚未同步。",
    ],
    [
      "结算信号",
      f
        ? `所选创建期订单净结算 ${money(f.net_settlement, r.shop.currency)}；本期负净结算订单 ${f.negative.orders} 单。净结算不等于利润。`
        : "结算尚未同步，不能认定为未回款。",
    ],
    [
      "证据完整性",
      `${Object.values(p.coverage).some((v) => v.status !== "complete" && !v.unavailable_reason) ? "存在缺失或部分来源，先刷新或查看来源状态。" : "本次分页已完成，仍需留意平台分析滞后。"}${p.performance?.latest_available_date ? "平台截至 " + p.performance.latest_available_date + "。" : ""} 尚无SKU广告归因，不生成因果结论。`,
    ],
  ];
  $("aiInsightsGrid").innerHTML = signals
    .map(
      (v) =>
        `<div class="ai-insight-item"><strong>${v[0]}</strong><p class="source-note">${esc(v[1])}</p></div>`,
    )
    .join("");
  text("aiContextBadge", `${r.shop.region} · ${r.shop.name}`);
}
function sourceSummary() {
  const entries = report?.shops || [];
  $("sourceSummary").innerHTML = entries
    .map((row) => {
      const counts = (period) => {
        const included = Object.values(period?.coverage || {}).filter(c => !c.unavailable_reason);
        return included.length ? included.filter(c => c.status === "complete").length + "/" + included.length : "暂无适用来源";
      };
      return `<div class="source-summary-shop"><strong>${esc(row.shop.name)}</strong><span>本期完整 ${counts(row.current)} · 对比期完整 ${counts(row.previous)} · 去年同期完整 ${counts(row.year_ago)}</span><div class="source-chips">${Object.entries(
        row.current.coverage,
      )
        .map(
          ([source, c]) => {
            const failed = c.last_attempt?.status === "failed" && (!c.retrieved_at || c.last_attempt.attempted_at > c.retrieved_at);
            if (c.unavailable_reason && !failed)
              return `<span class="source-chip" title="${esc(c.unavailable_reason)}">${names[source]} · 不适用订单创建期</span>`;
            const label = failed ? (c.status === "missing" ? "读取失败" : "已有数据，最近刷新失败") : statuses[c.status];
            const local = c.storage === "local_database" ? ` · 本地覆盖 ${c.observed_days}/${c.total_days} 天` : "";
            return `<span class="source-chip ${c.status}" title="${c.retrieved_at ? esc(new Date(c.retrieved_at * 1000).toLocaleString("zh-CN")) : "该日期尚未获取"}">${names[source]} · ${label}${local}</span>`;
          },
        )
        .join("")}</div></div>`;
    })
    .join("");
}
function missingData(value) {
  return value?.shops.some((row) =>
    ["current", "previous", "year_ago"].some((period) =>
      Object.values(row[period]?.coverage || {}).some((c) => c.status === "missing" || c.missing_dates?.length),
    ),
  );
}
function dashboardVisible() {
  return !$("dashboardView").classList.contains("hidden");
}
async function ensureData(g = generation) {
  if (
    !shops.length ||
    !dashboardVisible() ||
    (job && ["queued", "running"].includes(job.status))
  )
    return;
  const key = `${g}:${query()}`;
  if (automaticRequests.has(key)) return;
  automaticRequests.add(key);
  try {
    const result = await json("/api/analytics/ensure", {
      method: "POST",
      body: JSON.stringify(params()),
    });
    if (g !== generation) return;
    if (result.job) {
      job = result.job;
      displayedProgress = -1;
      displayedDataVersion = null;
      $("refreshDataBtn").disabled = true;
      void poll(job.id, g);
    } else if (result.reason === "history_unavailable")
      status("本期和环比数据已显示；平台拒绝部分去年同期分析日期，对应同比已标注不可查询。");
    else if (result.reason === "recent_failure")
      status(
        "部分来源最近同步失败。当前保留已获取数据，请检查来源状态，或点击“刷新真实数据”重试。",
        true,
      );
  } catch (e) {
    if (g === generation)
      status(
        "自动同步未完成：" + e.message + "。可点击“刷新真实数据”重试。",
        true,
      );
  } finally {
    automaticRequests.delete(key);
  }
}
async function load() {
  const g = ++generation;
  controller?.abort();
  controller = new AbortController();
  clearTimeout(timer);
  job = null;
  displayedProgress = -1;
  displayedDataVersion = null;
  $("refreshDataBtn").disabled = false;
  $("detailView").setAttribute("aria-busy", "true");
  $("aiChatLog").replaceChildren();
  status("正在读取所选日期的数据…");
  try {
    const value = await json("/api/analytics/dashboard?" + query(), {
      signal: controller.signal,
    });
    if (g !== generation) return;
    report = value;
    render();
    if (missingData(value))
      status(
        "已显示所选日期的本地数据；缺少的日期或平台分析正在安排同步。未读取的指标显示为“—”，不代表没有订单。",
      );
  } catch (e) {
    if (e.name !== "AbortError" && g === generation) {
      report = null;
      $("detailView").classList.add("hidden");
      $("compareView").classList.add("hidden");
      status(e.message, true);
    }
  } finally {
    if (g === generation) {
      $("detailView").setAttribute("aria-busy", "false");
      void ensureData(g);
    }
  }
}
async function refresh() {
  if (job && ["queued", "running"].includes(job.status)) return;
  const g = generation;
  $("refreshDataBtn").disabled = true;
  try {
    const value = await json("/api/analytics/refresh", {
      method: "POST",
      body: JSON.stringify(params()),
    });
    if (g !== generation) return;
    job = value;
    displayedProgress = -1;
    displayedDataVersion = null;
    void poll(job.id, g);
  } catch (e) {
    if (g === generation) {
      status(e.message, true);
      $("refreshDataBtn").disabled = false;
    }
  }
}
async function poll(id, g) {
  if (g !== generation) return;
  try {
    const value = await json("/api/analytics/refresh/" + id);
    if (g !== generation) return;
    job = value;
    const running = ["queued", "running"].includes(job.status);
    const progress = job.progress || 0;
    // A fresh job with no checkpoint still has the report load() just rendered.
    const changed = job.data_version != null
      ? displayedDataVersion !== job.data_version
      : progress !== Math.max(0, displayedProgress);
    if (!report || changed || !running) {
      const snapshot = await json("/api/analytics/dashboard?" + query(), {signal: controller?.signal});
      if (g !== generation) return;
      report = snapshot;
      displayedProgress = progress;
      displayedDataVersion = job.data_version ?? null;
      render();
    }
    if (running) {
      const source = job.active_source;
      const count = source?.statements_total != null ? ` · 账单 ${source.statements_read}/${source.statements_total} 份 · 流水 ${source.rows_read} 条`
        : source?.rows_total != null ? ` · 订单明细 ${source.rows_read}/${source.rows_total} 笔` : "";
      status(
        job.status === "queued"
          ? `同步排队中 · 已完成 ${progress}/${job.total} 项。已保存的数据可继续查看，后台将在当前读取结束后优先处理此日期范围。`
          : `数据同步 ${progress}/${job.total} · ${source ? source.shop + " / " + (source.period === "previous" ? "对比期" : source.period === "year_ago" ? "去年同期" : "本期") + " / " + names[source.source] : "正在读取"}${count}。已读取的数据会逐项显示。`,
      );
      timer = setTimeout(() => poll(id, g), 2500);
      return;
    }
    $("refreshDataBtn").disabled = false;
    if (job.status === "failed")
      status("同步任务失败，已保留成功读取的数据，请检查连接后重试。", true);
    else if(job.errors?.length && job.errors.every(e=>e.period === "year_ago" && e.platform_code === 28001022))
      status("本期和环比数据已显示；平台拒绝部分去年同期分析日期，对应同比已标注不可查询。");
    else if (job.errors?.length)
      status(
        `同步结束，${job.errors.length} 个来源/日期失败，其余数据已显示。请查看来源状态后重试。`,
        true,
      );
    else if (job.partial_sources?.length)
      status(
        "同步已结束，部分来源尚未完成分页。请缩小日期范围或查看来源完整性。",
        true,
      );
    else
      status(
        "本期、环比与同比数据同步完成；可比性以每个指标旁的状态为准。下方可查看费用、SKU、地区、状态、时段、渠道及达人明细。",
      );
  } catch (e) {
    if (g === generation) {
      status(e.message + "。已获取的数据仍然保留，可点击刷新重试。", true);
      job = null;
      displayedProgress = -1;
      $("refreshDataBtn").disabled = false;
    }
  }
}
function calendar() {
  let html = "";
  for (let n = 0; n < 2; n++) {
    const month = new Date(
        state.left.getFullYear(),
        state.left.getMonth() + n,
        1,
      ),
      start = add(month, -((month.getDay() + 6) % 7));
    html += `<div><div class="cal-month-head"><button class="cal-nav-btn" data-month="-1" aria-label="上一月">‹</button><span>${month.getFullYear()}年 ${month.getMonth() + 1}月</span><button class="cal-nav-btn" data-month="1" aria-label="下一月">›</button></div><div class="cal-weekdays">${["一", "二", "三", "四", "五", "六", "日"].map((v) => `<span>${v}</span>`).join("")}</div><div class="cal-days-grid">`;
    for (let i = 0; i < 42; i++) {
      const d = add(start, i),
        k = date(d),
        valid = d.getMonth() === month.getMonth();
      html += `<button type="button" class="cal-day mono ${!valid ? "muted" : ""} ${d >= state.draftStart && d <= state.draftEnd ? "in-range" : ""} ${k === date(state.draftStart) ? "range-start" : ""} ${k === date(state.draftEnd) ? "range-end" : ""}" data-date="${k}" ${d > today || k < "2023-07-01" ? "disabled" : ""}>${d.getDate()}</button>`;
    }
    html += "</div></div>";
  }
  $("dualCalendars").innerHTML = html;
  text(
    "rangePreviewText",
    `${date(state.draftStart)} — ${date(state.draftEnd)}（最多31天）`,
  );
}
function commit(start, end) {
  if (
    !start ||
    !end ||
    end < start ||
    (end - start) / 86400000 >= 31 ||
    end > today
  ) {
    status("请选择有效的1至31天日期范围，且不晚于今天。", true);
    return false;
  }
  state.start = start;
  state.end = end;
  load();
  return true;
}
async function openDetails(kind, field = null, zero = false, page = 1) {
  const r = current();
  if (!r) return;
  const v = ++detailVersion;
  detail = { kind, field, zero, page };
  if (!$("detailDialog").open) $("detailDialog").showModal();
  text(
    "detailTitle",
    kind === "expense"
      ? "费用对应订单"
      : kind === "sku"
        ? "SKU关联订单"
        : "结算流水明细",
  );
  text("detailContent", "正在读取…");
  try {
    const q = new URLSearchParams({
      ...params(),
      kind,
      selected_shop: r.shop.id,
      page: String(page),
      page_size: "30",
      zero: String(zero),
      ...(field ? { field } : {}),
    });
    const d = await json("/api/analytics/details?" + q);
    if (v !== detailVersion || !$("detailDialog").open) return;
    const cols =
      kind === "expense"
        ? ["order_id", "amount", "currency", "revenue"]
        : kind === "settlement"
          ? [
              "order_id",
              "type",
              "settlement_amount",
              "revenue_amount",
              "fee_tax_amount",
              "currency",
            ]
          : ["id", "status", "create_time", "payment", "line_items"];
    const labels = {
      order_id: "订单ID",
      amount: "费用原值",
      currency: "币种",
      revenue: "结算营收",
      id: "订单ID",
      status: "状态",
      create_time: "创建时间",
      payment: "买家支付",
      line_items: "商品明细",
      type: "流水类型",
      settlement_amount: "净结算额",
      revenue_amount: "营收",
      fee_tax_amount: "费用税费",
    };
    $("detailContent").innerHTML =
      `<div class="table-wrap"><table><thead><tr>${cols.map((c) => `<th>${labels[c]}</th>`).join("")}</tr></thead><tbody>${rowsHtml(d.rows, (row) => `<tr>${cols.map((c) => `<td>${esc(c === "create_time" ? new Date(row[c] * 1000).toLocaleString("zh-CN", { timeZone: r.shop.timezone }) : typeof row[c] === "object" ? JSON.stringify(row[c]) : row[c])}</td>`).join("")}</tr>`)}</tbody></table></div>`;
    text(
      "detailPage",
      `${page}/${Math.max(1, Math.ceil(d.total / 30))} 页 · ${d.total} 条 · ${statuses[d.coverage]}`,
    );
    $("detailPrev").disabled = page <= 1;
    $("detailNext").disabled = page * 30 >= d.total;
  } catch (e) {
    text("detailContent", e.message);
  }
}
function message(role, value) {
  const el = document.createElement("div");
  el.className = "ai-chat-message " + role;
  el.textContent = (role === "user" ? "你：" : "助手：") + value;
  $("aiChatLog").append(el);
  el.scrollIntoView({ block: "nearest" });
  return el;
}
async function ask(question) {
  if (chatBusy || !question.trim()) return;
  const g = generation;
  chatBusy = true;
  message("user", question);
  $("aiChatInput").value = "";
  const answer = message("bot", "正在解读当前筛选…");
  try {
    const d = await json("/api/analytics/ask", {
      method: "POST",
      body: JSON.stringify({ ...params(), question }),
    });
    if (g === generation)
      answer.innerHTML =
        "助手：" +
        esc(d.answer).replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>") +
        `<p class="source-note">来源：${d.evidence.map((e) => esc(names[e.source]) + " · " + statuses[e.status]).join(" / ")}</p>`;
  } catch (e) {
    if (g === generation) answer.textContent = e.message;
  } finally {
    chatBusy = false;
  }
}
$("siteSelect").onchange = (e) => {
  state.site = e.target.value;
  state.store = "ALL";
  filters();
  load();
};
$("storeSelect").onchange = (e) => {
  state.store = e.target.value;
  load();
};
$("refreshDataBtn").onclick = refresh;
$("openPickerBtn").onclick = (e) => {
  e.stopPropagation();
  state.draftStart = state.start;
  state.draftEnd = state.end;
  state.first = true;
  state.left = new Date(state.draftStart.getFullYear(), state.draftStart.getMonth(), 1);
  $("datePopover").classList.toggle("hidden");
  calendar();
};
$("dualCalendars").onclick = (e) => {
  const b = e.target.closest("button");
  if (!b || b.disabled) return;
  if (b.dataset.month) {
    state.left = new Date(
      state.left.getFullYear(),
      state.left.getMonth() + Number(b.dataset.month),
      1,
    );
    calendar();
    return;
  }
  const d = parse(b.dataset.date);
  if (!d) return;
  document.querySelectorAll("[data-preset]").forEach((v) => v.classList.remove("active"));
  if (state.first) {
    state.draftStart = d;
    state.draftEnd = d;
  } else if (d < state.draftStart) {
    state.draftEnd = state.draftStart;
    state.draftStart = d;
  } else state.draftEnd = d;
  state.first = !state.first;
  calendar();
};
document.querySelectorAll("[data-preset]").forEach(
  (b) =>
    (b.onclick = () => {
      const p = b.dataset.preset;
      state.draftEnd = p === "yesterday" ? yesterday : today;
      state.draftStart = add(
        state.draftEnd,
        p === "last7" ? -6 : p === "last30" ? -29 : 0,
      );
      state.first = true;
      state.left = new Date(state.draftStart.getFullYear(), state.draftStart.getMonth(), 1);
      document
        .querySelectorAll("[data-preset]")
        .forEach((v) => v.classList.toggle("active", v === b));
      calendar();
    }),
);
$("customRangeBtn").onclick = () => {
  state.first = true;
  calendar();
};
$("applyRangeBtn").onclick = () => {
  if (commit(state.draftStart, state.draftEnd))
    $("datePopover").classList.add("hidden");
};
for (const id of ["startDateInput", "endDateInput"])
  $(id).onchange = () =>
    commit(parse($("startDateInput").value), parse($("endDateInput").value));
$("resetDefaultBtn").onclick = () => {
  state.draftStart = today;
  state.draftEnd = today;
  commit(today, today);
};
document.addEventListener("click", (e) => {
  // The day/month handler redraws its button before this event bubbles here.
  // Use the original event path, since the old button is no longer contained.
  if (!e.composedPath().includes($("dateStripWrap")))
    $("datePopover").classList.add("hidden");
});
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") $("datePopover").classList.add("hidden");
});
document.querySelectorAll("#viewModeGroup button").forEach(
  (b) =>
    (b.onclick = () => {
      if (b.dataset.mode === "detail" && !current()) {
        status("请选择一个站点/店铺查看明细；跨站点请使用横向对比。");
        return;
      }
      view(b.dataset.mode);
    }),
);
document.querySelectorAll("#skuFilterGroup button").forEach(
  (b) =>
    (b.onclick = () => {
      state.sku = b.dataset.skuFilter;
      document
        .querySelectorAll("#skuFilterGroup button")
        .forEach((v) => v.classList.toggle("active", v === b));
      skus();
    }),
);
document.querySelectorAll("#creatorSortGroup button").forEach(
  (b) =>
    (b.onclick = () => {
      state.sort = b.dataset.sort;
      document
        .querySelectorAll("#creatorSortGroup button")
        .forEach((v) => v.classList.toggle("active", v === b));
      creators();
    }),
);
for (const [id, compact] of [
  ["densityComfortable", false],
  ["densityCompact", true],
])
  $(id).onclick = () => {
    document.body.classList.toggle("density-compact", compact);
    $("densityComfortable").classList.toggle("active", !compact);
    $("densityCompact").classList.toggle("active", compact);
  };
$("closeDetails").onclick = () => {
  $("detailDialog").close();
  detailVersion++;
};
$("detailPrev").onclick = () =>
  openDetails(detail.kind, detail.field, detail.zero, detail.page - 1);
$("detailNext").onclick = () =>
  openDetails(detail.kind, detail.field, detail.zero, detail.page + 1);
$("aiChatForm").onsubmit = (e) => {
  e.preventDefault();
  ask($("aiChatInput").value);
};
$("aiQuickPrompts")
  .querySelectorAll("button")
  .forEach((b) => (b.onclick = () => ask(b.dataset.q)));
$("clearAiChatBtn").onclick = () => {
  $("aiChatLog").replaceChildren();
};
$("exportCsvBtn").onclick = async () => {
  try {
    const r = await api("/api/analytics/export?" + query()),
      url = URL.createObjectURL(await r.blob()),
      a = document.createElement("a");
    a.href = url;
    a.download = `shop-analytics-${state.site}-${date(state.start)}.csv`;
    a.click();
    URL.revokeObjectURL(url);
  } catch (e) {
    status(e.message, true);
  }
};
let refreshingAuthorizationShops = false;
async function refreshAuthorizationShops() {
  if (refreshingAuthorizationShops || document.hidden) return;
  refreshingAuthorizationShops = true;
  try {
    const latest = (await json("/api/analytics/shops")).shops;
    if (JSON.stringify(latest) !== JSON.stringify(shops)) {
      shops = latest;
      if (state.site !== "ALL" && !shops.some(s => s.region === state.site)) state.site = shops[0]?.region || "ALL";
      filters();
      await load();
    }
  } catch (e) { status(e.message, true); }
  finally { refreshingAuthorizationShops = false; }
}
window.addEventListener("abrain:dashboard-visible", () => {
  void refreshAuthorizationShops();
  void ensureData(generation);
});
window.addEventListener("focus", () => void refreshAuthorizationShops());
window.addEventListener("storage", event => {
  if (event.key === 'shop-authorizations-changed:' + (localStorage.getItem('shop') || 'default')) void refreshAuthorizationShops();
});

initializeHub({
  json,
  resizeCharts: () => Object.values(charts).forEach((chart) => chart.resize()),
});

// Refresh cached snapshots without silently issuing third-party calls.
setInterval(async () => {
  if (document.hidden || (job && ["queued", "running"].includes(job.status)))
    return;
  const g = generation;
  try {
    const d = await json("/api/analytics/dashboard?" + query());
    if (g === generation) {
      report = d;
      render();
      if (missingData(d)) void ensureData(g);
    }
  } catch {
    /* keep the visible snapshot */
  }
}, 60000);
(async () => {
  try {
    shops = (await json("/api/analytics/shops")).shops;
    if (!shops.length) {
      status("尚无已授权Shop店铺，请返回运营助手完成连接。", true);
      return;
    }
    if (!shops.some((s) => s.region === state.site))
      state.site = shops[0].region;
    filters();
    calendar();
    await load();
  } catch (e) {
    status(e.message, true);
  }
})();
