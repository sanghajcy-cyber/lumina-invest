/* F1 재무·Composite 종목 선정 (로보 어드바이저 → 재무·Composite 종목 선정, app.html#robo-composite)
 * 조회 전용. 선정 규칙·순위·점수는 서버(/api/quant/financials/selection)의 저장값 그대로이며 여기서 다시 계산하지 않는다.
 * 상태를 구분한다: 인증 실패(401) · 기능 꺼짐(404) · 파라미터 거부(422) · 릴리스 불일치(503) · 조회 실패 · 자료 부족 0건 · 정상 0건 · 필터 결과 0건.
 * 늦게 도착한 이전 요청의 응답은 버린다(요청 번호 + AbortController). 실패하면 이전 점수를 지운다. */
import { escHtml } from "/js/common.js";

const BASE = "/api/quant/financials";
const $ = (id) => document.getElementById(id);
const st = { inited: false, release: null, result: null, rows: [], sort: { key: null, dir: 1 }, seq: 0, ctrl: null, dseq: 0 };

class ApiError extends Error { constructor(status, msg) { super(msg); this.status = status; } }

async function req(path, signal) {
  let res;
  try { res = await fetch(path, { credentials: "include", signal }); }
  catch (e) { if (e.name === "AbortError") throw e; throw new ApiError(0, "서버에 연결할 수 없습니다."); }
  let data = null; try { data = await res.json(); } catch (_) {}
  if (!res.ok) throw new ApiError(res.status, (data && (data.detail || data.error || data.message)) || `HTTP ${res.status}`);
  return data;
}

// 밸류에이션 지표 결측 사유(P1 계산 계약: 시가총액 ÷ 분모, 분모 결측·0 이하면 값 없음). v1 은 상태 정보가 없다.
const RATIO_STATUS = { non_positive_denominator: "분모 0 이하(이익·자본·영업현금흐름·매출 TTM)", missing_financial: "재무자료 없음", missing_market_cap: "시가총액 없음" };
const ratioReason = (it, k) => (it[`${k}_status`] ? (RATIO_STATUS[it[`${k}_status`]] || it[`${k}_status`]) : "상태 정보 없음(composite_v1)");
const dash = (v) => (v === null || v === undefined || Number.isNaN(v) ? "—" : v);
const num = (v, d = 2) => (v === null || v === undefined ? "—" : Number(v).toLocaleString("ko-KR", { minimumFractionDigits: d, maximumFractionDigits: d }));
const kst = (iso) => {
  if (!iso) return "—";
  const t = new Date(iso);
  if (Number.isNaN(t.getTime())) return iso;
  return t.toLocaleString("sv-SE", { timeZone: "Asia/Seoul" }).slice(0, 16);   // YYYY-MM-DD HH:MM (KST)
};

function setStatus(kind, msg) {
  const color = { error: "var(--red)", blocked: "var(--red)", warn: "var(--brand)", ok: "var(--text-mute)", info: "var(--text-mute)" }[kind] || "var(--text-mute)";
  $("cp-status").innerHTML = `<span data-state="${kind}" style="color:${color};font-weight:${kind === "ok" || kind === "info" ? 400 : 700};">${escHtml(msg)}</span>`;
}

function clearResult() {
  st.result = null; st.rows = [];
  $("cp-summary").innerHTML = ""; $("cp-table").innerHTML = ""; $("cp-csv").disabled = true;
  $("cp-detail-card").classList.add("hidden"); $("cp-detail").innerHTML = "";
}

function errorMessage(e) {
  if (e.status === 401) return ["error", "인증이 필요합니다. 다시 로그인해 주세요. (점수를 표시하지 않습니다)"];
  if (e.status === 404) return ["warn", "이 기능이 서버에서 꺼져 있습니다(QUANT_SELECTION_UI_ENABLED)."];
  if (e.status === 422) return ["error", `요청을 거부했습니다: ${e.message}`];
  if (e.status === 503) return ["blocked", `릴리스가 일치하지 않아 점수를 표시하지 않습니다: ${e.message}`];
  return ["error", `조회에 실패했습니다: ${e.message} (이전 결과를 지웠습니다)`];
}

// ── 릴리스·기준일 배지 ───────────────────────────────────────────────
function renderRelease(r) {
  const latest = r.latest_score_date;
  const sel = $("cp-date").value || latest;
  let html;
  if (r.strategy_version === "composite_v2") {
    const ok = r.consistent;
    html = `<div style="font-weight:700;">${ok ? `${escHtml(sel || "—")} 기준 점수` : "점수 표시 안 함"} (${escHtml(kst(r.db_refreshed_at).slice(0, 10))} 운영 반영)
        <span style="margin-left:8px;color:${ok ? "var(--green)" : "var(--red)"};">${ok ? "● 릴리스 일치" : "✖ 릴리스 불일치"}</span></div>
      <div style="color:var(--text-dim);margin-top:4px;">전략 composite_v2 (공식) · 릴리스 <code>${escHtml(dash(r.release_id))}</code> · B5 <code>${escHtml((r.b5_sha256 || "").slice(0, 12))}</code>
        · 밸류에이션 ${escHtml(dash(r.valuation_version))} · 운영 DB 반영 ${escHtml(kst(r.db_refreshed_at))} KST · 최신 점수 기준일 ${escHtml(dash(latest))} (${r.score_dates.length}개 기준일)</div>
      <div style="color:var(--text-mute);margin-top:4px;">${escHtml(r.note || "")} 최신 공시는 반영되지 않았습니다.</div>
      ${ok ? "" : `<div data-state="blocked" style="color:var(--red);margin-top:4px;font-weight:700;">${escHtml((r.reasons || []).join(" / "))}</div>`}`;
  } else {
    html = `<div style="font-weight:700;">${escHtml(sel || "—")} 기준 점수 · composite_v1 (참고·비교용, 비 PIT 기존 점수)</div>
      <div style="color:var(--text-dim);margin-top:4px;">기준일 ${r.score_dates.length}개(${escHtml(r.score_dates[0] || "—")} ~ ${escHtml(dash(latest))}, 월초 일정). composite_v2 기준일(월말)과 다릅니다. 운영 릴리스 결속 없음.</div>
      <div style="color:var(--brand);margin-top:4px;">${escHtml(r.note || "")}</div>`;
  }
  $("cp-release").innerHTML = html;
}

async function loadRelease() {
  const strategy = $("cp-strategy").value; const my = ++st.seq;
  clearResult(); setStatus("info", "릴리스 정보를 확인하는 중…"); $("cp-run").disabled = true;
  try {
    const r = await req(`${BASE}/release?strategy_version=${encodeURIComponent(strategy)}`);
    if (my !== st.seq) return;
    st.release = r;
    const prev = $("cp-date").value;
    const dates = [...r.score_dates].reverse();
    $("cp-date").innerHTML = dates.map(d => `<option value="${d}">${d}${d === r.latest_score_date ? " (최신)" : ""}</option>`).join("");
    if (dates.includes(prev)) $("cp-date").value = prev;
    $("cp-market").disabled = !r.filters.market;
    if (!r.filters.market) $("cp-market").value = "";
    $("cp-filter-note").textContent = r.filters.market ? "시장·업종은 표시 필터입니다(순위·상위 비율은 바뀌지 않음)." : `시장 필터 비활성: ${r.filter_notes.market || ""}`;
    renderRelease(r);
    if (!r.consistent) { setStatus("blocked", "릴리스 불일치: 점수를 표시하지 않습니다."); return; }
    $("cp-run").disabled = false;
    await loadSectors();
    if (my === st.seq) run();
  } catch (e) {
    if (e.name === "AbortError" || my !== st.seq) return;
    st.release = null; $("cp-release").innerHTML = ""; const [k, m] = errorMessage(e); setStatus(k, m);
  }
}

async function loadSectors() {
  const r = st.release; if (!r) return;
  const d = $("cp-date").value; const keep = $("cp-sector").value;
  try {
    const s = await req(`${BASE}/sectors?strategy_version=${encodeURIComponent(r.strategy_version)}&asof_date=${encodeURIComponent(d)}`);
    $("cp-sector").innerHTML = `<option value="">전체</option>` + s.sectors.map(x =>
      `<option value="${escHtml(x.wics_code)}">${escHtml(x.wics_code)} ${escHtml(x.wics_name || "")} (적격 ${x.eligible_population}${x.top20_possible ? "" : ", Top20% 불가"})</option>`).join("");
    if ([...$("cp-sector").options].some(o => o.value === keep)) $("cp-sector").value = keep;
  } catch (_) { /* 업종 목록 실패는 조회에서 다시 드러난다 */ }
}

// ── 선정 조회 ───────────────────────────────────────────────────────
async function run() {
  const r = st.release; if (!r || !r.consistent) return;
  const my = ++st.seq; if (st.ctrl) st.ctrl.abort(); st.ctrl = new AbortController();
  clearResult(); setStatus("info", "조회 중…");
  const p = new URLSearchParams({ strategy_version: r.strategy_version, asof_date: $("cp-date").value, top_pct: $("cp-toppct").value });
  if ($("cp-market").value && !$("cp-market").disabled) p.set("market", $("cp-market").value);
  if ($("cp-sector").value) p.set("sector_wics_code", $("cp-sector").value);
  try {
    const res = await req(`${BASE}/selection?${p}`, st.ctrl.signal);
    if (my !== st.seq) return;                       // 늦게 온 이전 응답은 버린다
    st.result = res; renderRelease(r); renderSummary(res); applyRows(); $("cp-csv").disabled = !res.items.length;
  } catch (e) {
    if (e.name === "AbortError" || my !== st.seq) return;
    clearResult(); const [k, m] = errorMessage(e); setStatus(k, m);
  }
}

function zeroMessage(res) {
  const g = res.diagnostics, c = res.counts;
  if (c.selected_total > 0 && c.selected_filtered === 0) return ["warn", `필터 결과 0건입니다. (이 기준일 전체 선정 ${c.selected_total}건)`];
  if (g.zero_kind === "NO_ELIGIBLE") return ["warn", `자료 부족으로 선정 0건: 업종·Composite 점수를 모두 갖춘 적격 종목이 없습니다 (행 ${g.rows}, Composite 결측 ${g.composite_missing}, 성장점수 결측 ${g.growth_missing}, 업종 결측 ${g.wics_missing}).`];
  if (g.zero_kind === "THRESHOLD_NOT_MET") return ["warn", `정상 계산 결과 선정 0건: 적격 종목 ${g.eligible}개, 업종 최대 적격 모집단 ${g.max_sector_population}개로 가장 높은 상위 비율이 ${num(g.best_top_pct, 1)}%입니다 (성장점수 결측 ${g.growth_missing}행).`];
  return ["warn", "결과가 없습니다."];
}

function renderSummary(res) {
  const c = res.counts, g = res.diagnostics;
  const mk = Object.entries(c.by_market).map(([k, v]) => `${escHtml(k)} <b>${v}</b>`).join(" · ") || "—";
  const label = { "20": "업종별 Top20%", "30": "업종별 Top30%", all: "전체 적격" }[res.top_pct];
  $("cp-summary").innerHTML = `
    <div class="mb-2"><b>${escHtml(res.asof_date)}</b> 기준 · ${escHtml(label)} · 전체 선정 <b data-k="selected_total">${c.selected_total}</b>종목
      · 필터 적용 후 <b data-k="selected_filtered">${c.selected_filtered}</b>종목 · 시장별: <span data-k="by_market">${mk}</span>
      · 적격 ${g.eligible} / 기준일 행 ${g.rows}</div>
    <div style="color:var(--text-mute);" class="mb-2">규칙: ${escHtml(res.rule)}</div>
    <div class="overflow-x-auto"><table class="w-full text-xs" data-k="by_sector"><thead><tr>
      <th class="py-1 px-2" style="text-align:left;">업종</th><th class="py-1 px-2" style="text-align:right;">적격 모집단</th><th class="py-1 px-2" style="text-align:right;">선정</th><th class="py-1 px-2" style="text-align:left;">비고</th></tr></thead><tbody>
      ${c.by_sector.map(s => `<tr data-wics="${escHtml(s.wics_code)}"><td class="py-1 px-2">${escHtml(s.wics_code)} ${escHtml(s.wics_name || "")}</td>
        <td class="py-1 px-2" style="text-align:right;">${s.eligible_population}</td><td class="py-1 px-2" style="text-align:right;font-weight:700;">${s.selected}</td>
        <td class="py-1 px-2" style="color:var(--text-mute);">${res.top_pct === "20" && s.eligible_population < 5 ? "적격 5개 미만: Top20% 선정 불가" : res.top_pct === "30" && s.eligible_population < 4 ? "적격 4개 미만: Top30% 선정 불가" : ""}</td></tr>`).join("")}
    </tbody></table></div>`;
  if (!c.selected_filtered) { const [k, m] = zeroMessage(res); setStatus(k, m); }
  else setStatus("ok", `${res.asof_date} 기준 ${c.selected_filtered}종목을 표시합니다.${res.official ? "" : " (composite_v1 참고용)"}`);
}

const COLS = [
  ["stock_code", "종목코드", "s"], ["company_name", "종목명", "s"], ["market", "시장", "s"], ["wics_name", "업종", "s"],
  ["value_score", "가치", "n"], ["growth_score", "성장", "n"], ["composite_score", "Composite", "n"],
  ["composite_rank", "업종 순위", "n"], ["composite_rank_total", "적격 모집단", "n"], ["composite_top_pct", "상위 %", "n"],
  ["per", "PER", "n"], ["pbr", "PBR", "n"], ["psr", "PSR", "n"], ["pcr", "PCR", "n"], ["peg", "PEG", "n"], ["eps_growth_annual_pct", "EPS 성장률(%)", "n"],
];

function applyRows() {
  const res = st.result; if (!res) return;
  const q = $("cp-search").value.trim().toLowerCase();
  let rows = res.items.filter(it => !q || it.stock_code.includes(q) || (it.company_name || "").toLowerCase().includes(q));
  const { key, dir } = st.sort;
  if (key) rows = [...rows].sort((a, b) => {
    const x = a[key], y = b[key];
    if (x === null || x === undefined) return 1; if (y === null || y === undefined) return -1;   // 결측은 항상 뒤
    return (typeof x === "number" ? x - y : String(x).localeCompare(String(y), "ko")) * dir;
  });
  st.rows = rows; renderTable(rows, q);
}

function renderTable(rows, q) {
  if (!rows.length) { $("cp-table").innerHTML = st.result.items.length ? `<div style="color:var(--text-mute);">검색 결과가 없습니다 (“${escHtml(q)}”).</div>` : ""; return; }
  const arrow = (k) => (st.sort.key === k ? (st.sort.dir > 0 ? " ▲" : " ▼") : "");
  const cell = (it, [k, , t]) => {
    if (k === "wics_name") return `${escHtml(dash(it.wics_code))} ${escHtml(it.wics_name || "")}`;
    if (t === "s") return escHtml(dash(it[k]));
    if (k === "composite_rank" || k === "composite_rank_total") return dash(it[k]);
    if (k === "eps_growth_annual_pct" && it.eps_cap_applied)
      return `${num(it[k])}<span title="실제 값. 점수 산정 시 500% 상한 적용(산정용 ${num(it.eps_growth_score_input)})" style="cursor:help;color:var(--brand);font-weight:700;"> ▲상한</span>`;
    if (["per", "pbr", "psr", "pcr"].includes(k) && (it[k] === null || it[k] === undefined))
      return `<span title="${escHtml(ratioReason(it, k))}" style="cursor:help;border-bottom:1px dotted var(--text-mute);">—</span>`;
    return num(it[k], k === "peg" ? 3 : 2);   // PEG 는 작은 값이 많아 셋째 자리까지
  };
  $("cp-table").innerHTML = `<table class="w-full text-xs" id="cp-grid"><thead><tr>${COLS.map(([k, h, t]) =>
      `<th class="py-2 px-2" data-sort="${k}" style="cursor:pointer;white-space:nowrap;text-align:${t === "s" ? "left" : "right"};">${h}${arrow(k)}</th>`).join("")}</tr></thead>
    <tbody>${rows.map(it => `<tr data-code="${escHtml(it.stock_code)}" style="cursor:pointer;">${COLS.map(c =>
      `<td class="py-1 px-2" style="text-align:${c[2] === "s" ? "left" : "right"};white-space:nowrap;">${cell(it, c)}</td>`).join("")}</tr>`).join("")}</tbody></table>
    <div class="mt-1" style="color:var(--text-mute);">${rows.length}행 (결측은 “—”, 0 으로 바꾸지 않음)</div>`;
}

// ── 종목 상세 ───────────────────────────────────────────────────────
async function showDetail(code) {
  const r = st.release; const it = st.result?.items.find(x => x.stock_code === code); if (!r || !it) return;
  const my = ++st.dseq; $("cp-detail-card").classList.remove("hidden"); $("cp-detail").innerHTML = "불러오는 중…";
  try {
    const [snap, sc] = await Promise.all([req(`${BASE}/${code}/snapshot`), req(`${BASE}/${code}/scores?strategy_version=${encodeURIComponent(r.strategy_version)}&limit=24`)]);
    if (my !== st.dseq) return;
    const vd = snap.valuation_metrics?.valuation_detail;
    $("cp-detail").innerHTML = `
      <div class="mb-2"><b>${escHtml(it.company_name)}</b> (${escHtml(code)}) · ${escHtml(dash(it.market))} · ${escHtml(dash(it.wics_code))} ${escHtml(it.wics_name || "")}
        · ${escHtml(st.result.asof_date)} 기준 업종 순위 ${dash(it.composite_rank)} / ${dash(it.composite_rank_total)} (상위 ${num(it.composite_top_pct)}%)</div>
      <div class="grid md:grid-cols-3 gap-3 mb-2">
        <div>가치 ${num(it.value_score)} · 성장 ${num(it.growth_score)} · Composite <b>${num(it.composite_score)}</b><br>EPS 성장률 ${num(it.eps_growth_annual_pct)}% · PEG ${num(it.peg, 3)}
          ${it.growth_score_status && it.growth_score_status !== "ok" ? `<br><span style="color:var(--brand);">성장점수 상태: ${escHtml(it.growth_score_status)}</span>` : ""}</div>
        <div>PER ${num(it.per)} · PBR ${num(it.pbr)} · PSR ${num(it.psr)}${it.psr_status ? ` (${escHtml(it.psr_status)}${it.psr_is_fallback ? ", 이전 기간 대체" : ""})` : ""} · PCR ${num(it.pcr)}
          ${["per", "pbr", "psr", "pcr"].filter(k => it[k] === null || it[k] === undefined).map(k => `<br><span style="color:var(--brand);">${k.toUpperCase()} 없음: ${escHtml(ratioReason(it, k))}</span>`).join("")}
          ${vd ? `<br>밸류에이션 릴리스 ${escHtml(vd.release_id)} · 가격일 ${escHtml(vd.market_price_date)}` : ""}</div>
        <div>최근 시세 ${snap.latest_price ? `${num(snap.latest_price.close_price, 0)}원 (${escHtml(snap.latest_price.trade_date)})` : "—"}
          <br><span style="color:var(--text-mute);">시세일은 점수 기준일과 다를 수 있습니다.</span></div>
      </div>
      ${componentsHtml(it, r)}
      <div class="font-semibold mt-3 mb-1">점수 시계열</div>
      <div class="overflow-x-auto"><table class="w-full text-xs"><thead><tr><th class="py-1 px-2" style="text-align:left;">기준일</th><th class="py-1 px-2" style="text-align:right;">가치</th>
        <th class="py-1 px-2" style="text-align:right;">성장</th><th class="py-1 px-2" style="text-align:right;">Composite</th><th class="py-1 px-2" style="text-align:right;">순위</th><th class="py-1 px-2" style="text-align:right;">상위 %</th></tr></thead>
        <tbody>${sc.items.map(x => `<tr><td class="py-1 px-2">${escHtml(x.as_of_date)}</td><td class="py-1 px-2" style="text-align:right;">${num(x.value_score)}</td>
          <td class="py-1 px-2" style="text-align:right;">${num(x.growth_score)}</td><td class="py-1 px-2" style="text-align:right;">${num(x.composite_score)}</td>
          <td class="py-1 px-2" style="text-align:right;">${dash(x.composite_rank)}</td><td class="py-1 px-2" style="text-align:right;">${num(x.composite_top_pct)}</td></tr>`).join("")}</tbody></table></div>`;
  } catch (e) {
    if (my !== st.dseq) return; const [, m] = errorMessage(e); $("cp-detail").innerHTML = `<span data-state="error" style="color:var(--red);">${escHtml(m)}</span>`;
  }
}

// ── 점수 구성 요소(서버가 준 원천 값·규칙 판정만 표시, 지표별 점수·기여도는 역산하지 않는다) ──
const yn = (v) => (v === true ? "예" : v === false ? "아니오" : "정보 없음");
function componentsHtml(it, rel) {
  if (!rel.official) {
    return `<div class="mt-3 p-2" style="border:1px dashed var(--surf3, #e2e8f0);border-radius:6px;"><b>점수 구성 요소</b> · composite_v1:
      PER ${num(it.per)} · PBR ${num(it.pbr)} · PSR ${num(it.psr)} · PCR ${num(it.pcr)} · EPS 성장률 ${num(it.eps_growth_annual_pct)}% · PEG ${num(it.peg, 3)}
      <br><span style="color:var(--text-mute);">지표 상태·유효 개수·점수 포함 여부·PEG 상태·경과 기간: 정보 없음(composite_v1 원천에 없음). 가치·성장 ${num(it.value_score)} · ${num(it.growth_score)} · Composite ${num(it.composite_score)}</span></div>`;
  }
  const row = (m) => `<tr><td class="py-1 px-2">${m.toUpperCase()}</td><td class="py-1 px-2" style="text-align:right;">${num(it[m])}</td>
      <td class="py-1 px-2">${escHtml(it[`${m}_status`] || "정보 없음")}${it[m] === null || it[m] === undefined ? ` <span style="color:var(--text-mute);">(${escHtml(ratioReason(it, m))})</span>` : ""}</td>
      <td class="py-1 px-2">${yn(it[`${m}_valid`])}</td>
      <td class="py-1 px-2" style="font-weight:700;color:${it[`${m}_in_value_score`] ? "var(--green)" : "var(--text-mute)"};">${it[`${m}_in_value_score`] ? "포함" : (it.wics_code === "G40" && (m === "pcr" || m === "psr") ? "미반영(금융: 조회용)" : "미포함")}</td>
      <td class="py-1 px-2" style="text-align:right;">${dash(it[`${m}_period_lag_months`])}</td><td class="py-1 px-2">${escHtml(dash(it[`${m}_source_period_end`]))}</td></tr>`;
  return `<div class="mt-3 p-2" style="border:1px solid var(--surf3, #e2e8f0);border-radius:6px;">
    <div class="font-semibold mb-1">가치점수 구성 (${escHtml(it.wics_code === "G40" ? "금융 업종 규칙" : "일반 업종 규칙")})</div>
    <div style="color:var(--text-dim);">${escHtml(it.value_rule || "")}</div>
    <div class="mb-1">가치지표 유효 개수 <b>${dash(it.value_score_component_count)}</b>(B5) · 규칙 판정 ${dash(it.value_valid_count_rule)} ${it.value_component_check ? "일치" : "<span style='color:var(--red)'>불일치</span>"}
      · 가중: ${escHtml(it.value_weight || "")} · 가치점수 <b>${num(it.value_score)}</b></div>
    <table class="w-full text-xs"><thead><tr><th class="py-1 px-2" style="text-align:left;">지표</th><th class="py-1 px-2" style="text-align:right;">실제 값</th><th class="py-1 px-2" style="text-align:left;">상태</th>
      <th class="py-1 px-2" style="text-align:left;">유효</th><th class="py-1 px-2" style="text-align:left;">가치점수 포함</th><th class="py-1 px-2" style="text-align:right;" title="주 보고기간에 값이 없어 이전 기간으로 대체한 개월 수(0 = 주 기간 그대로). 점수 기준일 대비 경과가 아님">대체 개월</th>
      <th class="py-1 px-2" style="text-align:left;" title="값을 가져온 보고기간의 기간말(YYYY-MM)">원천 기간말</th></tr></thead>
      <tbody>${["per", "pbr", "pcr", "psr"].map(row).join("")}</tbody></table>
    <div style="color:var(--text-mute);" class="mb-2">대체 개월: 주 보고기간에서 값이 비어 이전 기간(최대 12개월 전)으로 대신했을 때의 개월 수입니다. 점수 기준일(${escHtml(st.result.asof_date)}) 대비 경과 기간이 아닙니다. 지표별 백분위 점수·기여도: 정보 없음(검증된 자료에 저장되지 않음).</div>
    <div class="font-semibold mb-1">성장점수 구성</div>
    <div style="color:var(--text-dim);">${escHtml(it.growth_rule || "")}</div>
    <div>EPS 성장률(실제) <b>${num(it.eps_growth_annual_pct)}%</b> · 점수 산정용 ${num(it.eps_growth_score_input)}% · 500% 상한 적용 ${yn(it.eps_cap_applied)} · 성장점수 포함 ${yn(it.eps_in_growth_score)}</div>
    <div>PEG ${num(it.peg, 3)} · 상태 ${escHtml(it.peg_status || "정보 없음")} · 경고 ${yn(it.peg_warning_flag)} · 성장점수 포함 ${yn(it.peg_in_growth_score)} · 성장점수 <b>${num(it.growth_score)}</b></div>
    <div class="mt-1">Composite = 가치 ${num(it.value_score)} × 0.5 + 성장 ${num(it.growth_score)} × 0.5 = <b>${num(it.composite_score)}</b>(저장값)</div></div>`;
}

// ── CSV(현재 필터·검색의 전체 결과, 페이지 없음) ─────────────────────
function downloadCsv() {
  const res = st.result, rel = st.release; if (!res || !st.rows.length) return;
  const cell = (v) => (v === null || v === undefined ? "" : /[",\r\n]/.test(String(v)) ? `"${String(v).replace(/"/g, '""')}"` : String(v));
  const keys = ["stock_code", "company_name", "market", "wics_code", "wics_name", "value_score", "growth_score", "composite_score", "composite_rank", "composite_rank_total",
                "composite_top_pct", "per", "pbr", "psr", "pcr", "peg", "eps_growth_annual_pct", "eps_growth_score_input", "eps_cap_applied", "per_status", "pbr_status", "psr_status", "pcr_status",
                "value_score_component_count", "per_in_value_score", "pbr_in_value_score", "pcr_in_value_score", "psr_in_value_score", "peg_status", "peg_warning_flag", "peg_in_growth_score",
                "per_period_lag_months", "pbr_period_lag_months", "psr_period_lag_months", "pcr_period_lag_months", "per_source_period_end", "pbr_source_period_end", "psr_source_period_end", "pcr_source_period_end",
                "growth_score_status", "composite_score_status"];
  const head = [
    `# strategy_version=${res.strategy_version} official=${res.official} asof_date=${res.asof_date} top_pct=${res.top_pct}`,
    `# release_id=${res.release?.release_id ?? ""} b5_sha256=${res.release?.b5_sha256 ?? ""} db_refreshed_at=${res.release?.db_refreshed_at ?? ""}`,
    `# filters market=${res.filters.market ?? "ALL"} sector=${res.filters.sector_wics_code ?? "ALL"} search=${$("cp-search").value.trim()} rows=${st.rows.length} selected_total=${res.counts.selected_total}`,
    `# rule=${res.rule}`, `# 결측은 빈 칸(0 아님). 점수 기준일과 운영 반영일은 다르다. eps_growth_annual_pct=실제 값, eps_growth_score_input=점수 산정용(500% 상한). *_period_lag_months=주 보고기간 대비 대체 개월(기준일 대비 아님).${rel && !rel.official ? " composite_v1 참고용." : ""}`,
  ];
  const csv = "﻿" + [...head, keys.join(","), ...st.rows.map(r => keys.map(k => cell(r[k])).join(","))].join("\r\n");
  const a = document.createElement("a");
  a.href = URL.createObjectURL(new Blob([csv], { type: "text/csv;charset=utf-8" }));
  a.download = `composite-${res.strategy_version}-${res.asof_date}-top${res.top_pct}.csv`; a.click();
}

function init() {
  if (st.inited) return; st.inited = true;
  $("cp-strategy").addEventListener("change", () => { $("cp-sector").value = ""; loadRelease(); });
  $("cp-date").addEventListener("change", async () => { renderRelease(st.release); await loadSectors(); run(); });
  ["cp-market", "cp-sector", "cp-toppct"].forEach(id => $(id).addEventListener("change", run));
  $("cp-run").addEventListener("click", run);
  $("cp-search").addEventListener("input", applyRows);
  $("cp-csv").addEventListener("click", downloadCsv);
  $("cp-table").addEventListener("click", (ev) => {
    const th = ev.target.closest("th[data-sort]");
    if (th) { const k = th.dataset.sort; st.sort = { key: k, dir: st.sort.key === k ? -st.sort.dir : 1 }; applyRows(); return; }
    const tr = ev.target.closest("tr[data-code]"); if (tr) showDetail(tr.dataset.code);
  });
}

export function onCompositeViewActivated(view) {
  if (view !== "robo-composite") return;
  init(); loadRelease();
}
