/* 재무·Composite 종목 선정 (로보 어드바이저 → 재무·Composite 종목 선정, app.html#robo-composite)
 * 데이터 기준 3가지(전환식, 섞지 않음):
 *   latest       — 최신 재무·Composite(비공식, 기본값). /api/latest/* 활성 스냅샷. PIT 아님.
 *   composite_v2 — 공식 PIT. /api/quant/financials/* (릴리스 3원장 불일치 시 503 → 표시 안 함).
 *   composite_v1 — 참고용 기존 점수. /api/quant/financials/*.
 * 조회 전용. 선정 규칙·순위·백분위·점수는 서버 저장값 그대로이며 여기서 다시 계산하지 않는다(필터·검색으로도 바뀌지 않음).
 * 최신 데이터가 없어도(404) 공식 데이터로 자동 대체하지 않는다. 연도·분기·기준일·스냅샷 ID·종목 수는 모두 API 응답에서 읽는다(하드코딩 없음).
 * 늦게 도착한 이전 요청의 응답은 버린다(요청 번호 + AbortController). 데이터 기준을 바꾸면 결과·요약·업종 집계·상세·CSV 대상을 모두 지운다. */
import { escHtml } from "/js/common.js";

const BASE = "/api/quant/financials";
const LBASE = "/api/latest";
const LATEST = "latest";
const $ = (id) => document.getElementById(id);
const st = { inited: false, source: null, release: null, snap: null, pop: null, result: null, rows: [], sort: { key: null, dir: 1 }, seq: 0, ctrl: null, dseq: 0, dctrl: null };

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
const RATIO_STATUS = { non_positive_denominator: "분모 0 이하(이익·자본·영업현금흐름·매출 TTM)", missing_financial: "재무자료 없음", missing_market_cap: "시가총액 없음", missing: "값 없음" };
const ratioReason = (it, k) => (it[`${k}_status`] ? (RATIO_STATUS[it[`${k}_status`]] || it[`${k}_status`]) : (st.source === LATEST ? "상태 정보 없음" : "상태 정보 없음(composite_v1)"));
const dash = (v) => (v === null || v === undefined || Number.isNaN(v) ? "—" : v);
const num = (v, d = 2) => (v === null || v === undefined ? "—" : Number(v).toLocaleString("ko-KR", { minimumFractionDigits: d, maximumFractionDigits: d }));
const eok = (v) => (v === null || v === undefined ? "—" : (Number(v) / 1e8).toLocaleString("ko-KR", { maximumFractionDigits: 1 }) + "억 원");
const day = (v) => (v ? String(v).slice(0, 10) : "—");
const kst = (iso) => {
  if (!iso) return "—";
  const t = new Date(iso);
  if (Number.isNaN(t.getTime())) return iso;
  return t.toLocaleString("sv-SE", { timeZone: "Asia/Seoul" }).slice(0, 16);   // YYYY-MM-DD HH:MM (KST)
};
const isLatest = () => st.source === LATEST;

function setStatus(kind, msg, extraHtml = "") {
  const color = { error: "var(--red)", blocked: "var(--red)", warn: "var(--brand)", ok: "var(--text-mute)", info: "var(--text-mute)" }[kind] || "var(--text-mute)";
  $("cp-status").innerHTML = `<span data-state="${kind}" data-source="${escHtml(st.source || "")}" style="color:${color};font-weight:${kind === "ok" || kind === "info" ? 400 : 700};">${escHtml(msg)}</span>${extraHtml}`;
}

function clearDetail() {
  st.dseq++; if (st.dctrl) { st.dctrl.abort(); st.dctrl = null; }
  $("cp-detail-card").classList.add("hidden"); $("cp-detail").innerHTML = "";
}

function clearResult() {
  st.result = null; st.rows = [];
  $("cp-summary").innerHTML = ""; $("cp-table").innerHTML = ""; $("cp-csv").disabled = true;
  clearDetail();
}

// 데이터 기준 전환: 이전 원천에 종속된 모든 상태(결과·요약·업종 목록·기준일·배지·상세·CSV·오류)를 지운다.
function resetForSource() {
  st.seq++; if (st.ctrl) { st.ctrl.abort(); st.ctrl = null; }
  st.release = null; st.snap = null; st.pop = null; st.sort = { key: null, dir: 1 };
  clearResult();
  $("cp-release").innerHTML = ""; $("cp-date").innerHTML = ""; $("cp-filter-note").textContent = "";
  $("cp-sector").innerHTML = `<option value="">전체</option>`; $("cp-sector").value = "";
  const latest = isLatest();
  $("cp-date").disabled = latest;
  $("cp-date-label").textContent = latest ? "시세 기준일(활성 스냅샷)" : "점수 기준일";
  const unscored = $("cp-toppct").querySelector('option[value="all_unscored"]');
  if (unscored) { unscored.disabled = !latest; unscored.hidden = !latest; }
  if (!latest && $("cp-toppct").value === "all_unscored") $("cp-toppct").value = "all";
  $("cp-market").disabled = false;
}

function errorMessage(e) {
  if (e.status === 401) return ["error", "인증이 필요합니다. 다시 로그인해 주세요. (점수를 표시하지 않습니다)"];
  if (isLatest()) {
    if (e.status === 404) return ["warn", `활성(ready) 최신 스냅샷이 없습니다: ${e.message} (공식 데이터로 자동 대체하지 않습니다)`];
    if (e.status === 422) return ["error", `요청을 거부했습니다: ${e.message}`];
    return ["error", `최신 데이터 조회에 실패했습니다: ${e.message} (이전 결과를 지웠습니다)`];
  }
  if (e.status === 404) return ["warn", "이 기능이 서버에서 꺼져 있습니다(QUANT_SELECTION_UI_ENABLED)."];
  if (e.status === 422) return ["error", `요청을 거부했습니다: ${e.message}`];
  if (e.status === 503) return ["blocked", `릴리스가 일치하지 않아 점수를 표시하지 않습니다: ${e.message}`];
  return ["error", `조회에 실패했습니다: ${e.message} (이전 결과를 지웠습니다)`];
}

function showError(e) {
  const [k, m] = errorMessage(e);
  const btn = isLatest() && e.status === 404
    ? ` <button type="button" class="btn-secondary" data-switch-source="composite_v2" style="margin-left:6px;padding:2px 8px;">공식 PIT composite_v2 로 전환</button>` : "";
  setStatus(k, m, btn);
}

// 데이터 기준 진입점(최초 진입·재진입·데이터 기준 변경)
function loadSource() {
  st.source = $("cp-strategy").value;
  resetForSource();
  if (isLatest()) return runLatest();
  return loadRelease();
}

// ════════════════════════ 공식(composite_v2 / v1) ════════════════════════
// ── 릴리스·기준일 배지 ───────────────────────────────────────────────
function renderRelease(r) {
  const latest = r.latest_score_date;
  const sel = $("cp-date").value || latest;
  let html;
  if (r.strategy_version === "composite_v2") {
    const ok = r.consistent;
    html = `<div style="font-weight:700;" data-source="composite_v2">${ok ? `${escHtml(sel || "—")} 기준 점수` : "점수 표시 안 함"} (${escHtml(kst(r.db_refreshed_at).slice(0, 10))} 운영 반영)
        <span style="margin-left:8px;color:${ok ? "var(--green)" : "var(--red)"};">${ok ? "● 릴리스 일치" : "✖ 릴리스 불일치"}</span></div>
      <div style="color:var(--text-dim);margin-top:4px;">데이터 기준: 공식 PIT · 전략 composite_v2 · 릴리스 <code>${escHtml(dash(r.release_id))}</code> · B5 <code>${escHtml((r.b5_sha256 || "").slice(0, 12))}</code>
        · 밸류에이션 ${escHtml(dash(r.valuation_version))} · 운영 DB 반영 ${escHtml(kst(r.db_refreshed_at))} KST · 최신 점수 기준일 ${escHtml(dash(latest))} (${r.score_dates.length}개 기준일)</div>
      <div style="color:var(--text-mute);margin-top:4px;">${escHtml(r.note || "")} 최신 공시는 반영되지 않았습니다. 최신 재무는 데이터 기준 「최신 재무·Composite (비공식)」에서 봅니다.</div>
      ${ok ? "" : `<div data-state="blocked" style="color:var(--red);margin-top:4px;font-weight:700;">${escHtml((r.reasons || []).join(" / "))}</div>`}`;
  } else {
    html = `<div style="font-weight:700;" data-source="composite_v1">${escHtml(sel || "—")} 기준 점수 · composite_v1 (참고·비교용, 비 PIT 기존 점수)</div>
      <div style="color:var(--text-dim);margin-top:4px;">기준일 ${r.score_dates.length}개(${escHtml(r.score_dates[0] || "—")} ~ ${escHtml(dash(latest))}, 월초 일정). composite_v2 기준일(월말)과 다릅니다. 운영 릴리스 결속 없음.</div>
      <div style="color:var(--brand);margin-top:4px;">${escHtml(r.note || "")}</div>`;
  }
  $("cp-release").innerHTML = html;
}

async function loadRelease() {
  const strategy = st.source; const my = ++st.seq;
  if (st.ctrl) st.ctrl.abort(); st.ctrl = new AbortController(); const signal = st.ctrl.signal;
  clearResult(); setStatus("info", "릴리스 정보를 확인하는 중…"); $("cp-run").disabled = true;
  try {
    const r = await req(`${BASE}/release?strategy_version=${encodeURIComponent(strategy)}`, signal);
    if (my !== st.seq) return;
    st.release = r;
    const prev = $("cp-date").value;
    const dates = [...r.score_dates].reverse();
    $("cp-date").innerHTML = dates.map(d => `<option value="${escHtml(d)}">${escHtml(d)}${d === r.latest_score_date ? " (최신)" : ""}</option>`).join("");
    if (dates.includes(prev)) $("cp-date").value = prev;
    $("cp-market").disabled = !r.filters.market;
    if (!r.filters.market) $("cp-market").value = "";
    $("cp-filter-note").textContent = r.filters.market ? "시장·업종은 표시 필터입니다(순위·상위 비율은 바뀌지 않음)." : `시장 필터 비활성: ${r.filter_notes.market || ""}`;
    renderRelease(r);
    if (!r.consistent) { setStatus("blocked", "릴리스 불일치: 점수를 표시하지 않습니다."); return; }
    $("cp-run").disabled = false;
    await loadSectors(my, signal);
    if (my === st.seq) runOfficial();
  } catch (e) {
    if (e.name === "AbortError" || my !== st.seq) return;
    st.release = null; $("cp-release").innerHTML = ""; $("cp-run").disabled = false; showError(e);
  }
}

async function loadSectors(my, signal) {
  const r = st.release; if (!r) return;
  const d = $("cp-date").value; const keep = $("cp-sector").value;
  try {
    const s = await req(`${BASE}/sectors?strategy_version=${encodeURIComponent(r.strategy_version)}&asof_date=${encodeURIComponent(d)}`, signal);
    if (my !== st.seq || st.release !== r) return;          // 늦게 온 이전 원천의 업종 목록은 버린다
    $("cp-sector").innerHTML = `<option value="">전체</option>` + s.sectors.map(x =>
      `<option value="${escHtml(x.wics_code)}">${escHtml(x.wics_code)} ${escHtml(x.wics_name || "")} (적격 ${x.eligible_population}${x.top20_possible ? "" : ", Top20% 불가"})</option>`).join("");
    if ([...$("cp-sector").options].some(o => o.value === keep)) $("cp-sector").value = keep;
  } catch (_) { /* 업종 목록 실패는 조회에서 다시 드러난다 */ }
}

// ── 선정 조회(공식) ─────────────────────────────────────────────────
async function runOfficial() {
  const r = st.release; if (!r || !r.consistent) return;
  const source = st.source; const my = ++st.seq; if (st.ctrl) st.ctrl.abort(); st.ctrl = new AbortController();
  clearResult(); setStatus("info", "조회 중…");
  const tp = $("cp-toppct").value === "all_unscored" ? "all" : $("cp-toppct").value;
  const p = new URLSearchParams({ strategy_version: r.strategy_version, asof_date: $("cp-date").value, top_pct: tp });
  if ($("cp-market").value && !$("cp-market").disabled) p.set("market", $("cp-market").value);
  if ($("cp-sector").value) p.set("sector_wics_code", $("cp-sector").value);
  try {
    const res = await req(`${BASE}/selection?${p}`, st.ctrl.signal);
    if (my !== st.seq || st.source !== source) return;                       // 늦게 온 이전 응답은 버린다
    res.source = source;
    st.result = res; renderRelease(r); renderSummary(res); applyRows(); $("cp-csv").disabled = !res.items.length;
  } catch (e) {
    if (e.name === "AbortError" || my !== st.seq) return;
    clearResult(); showError(e);
  }
}

function zeroMessage(res) {
  const g = res.diagnostics, c = res.counts;
  if (c.selected_total > 0 && c.selected_filtered === 0) return ["warn", `필터 결과 0건입니다. (이 기준일 전체 선정 ${c.selected_total}건)`];
  if (g.zero_kind === "NO_ELIGIBLE") return ["warn", `자료 부족으로 선정 0건: 업종·Composite 점수를 모두 갖춘 적격 종목이 없습니다 (행 ${g.rows}, Composite 결측 ${g.composite_missing}, 성장점수 결측 ${g.growth_missing}, 업종 결측 ${g.wics_missing}).`];
  if (g.zero_kind === "THRESHOLD_NOT_MET") return ["warn", `정상 계산 결과 선정 0건: 적격 종목 ${g.eligible}개, 업종 최대 적격 모집단 ${g.max_sector_population}개로 가장 높은 상위 비율이 ${num(g.best_top_pct, 1)}%입니다 (성장점수 결측 ${g.growth_missing}행).`];
  return ["warn", "결과가 없습니다."];
}

const TOP_LABEL = { "20": "업종별 Top20%", "30": "업종별 Top30%", all: "전체 적격", all_unscored: "전체(점수 없는 종목 포함)" };

function sectorTable(res) {
  const c = res.counts;
  return `<div class="overflow-x-auto"><table class="w-full text-xs" data-k="by_sector"><thead><tr>
      <th class="py-1 px-2" style="text-align:left;">업종</th><th class="py-1 px-2" style="text-align:right;">적격 모집단</th><th class="py-1 px-2" style="text-align:right;">선정</th><th class="py-1 px-2" style="text-align:left;">비고</th></tr></thead><tbody>
      ${c.by_sector.map(s => `<tr data-wics="${escHtml(s.wics_code)}"><td class="py-1 px-2">${escHtml(s.wics_code)} ${escHtml(s.wics_name || "")}</td>
        <td class="py-1 px-2" style="text-align:right;">${s.eligible_population}</td><td class="py-1 px-2" style="text-align:right;font-weight:700;">${s.selected}</td>
        <td class="py-1 px-2" style="color:var(--text-mute);">${s.note !== undefined ? escHtml(s.note) : res.top_pct === "20" && s.eligible_population < 5 ? "적격 5개 미만: Top20% 선정 불가" : res.top_pct === "30" && s.eligible_population < 4 ? "적격 4개 미만: Top30% 선정 불가" : ""}</td></tr>`).join("")}
    </tbody></table></div>`;
}

function renderSummary(res) {
  const c = res.counts;
  const mk = Object.entries(c.by_market).map(([k, v]) => `${escHtml(k)} <b>${v}</b>`).join(" · ") || "—";
  const label = TOP_LABEL[res.top_pct];
  const latest = res.source === LATEST;
  const g = res.diagnostics;
  const basis = latest
    ? `<b>최신 재무·Composite (비공식, PIT 아님)</b> · 스냅샷 <code>${escHtml(res.snapshot.snapshot_id)}</code> · 시세 기준일 <b>${escHtml(day(res.snapshot.price_date))}</b>`
    : `<b>${escHtml(res.asof_date)}</b> 기준 · ${res.official ? "공식 PIT composite_v2" : "composite_v1 (참고용)"}`;
  $("cp-summary").innerHTML = `
    <div class="mb-2" data-source="${escHtml(res.source)}">${basis} · ${escHtml(label)} · 전체 선정 <b data-k="selected_total">${c.selected_total}</b>종목
      · 필터 적용 후 <b data-k="selected_filtered">${c.selected_filtered}</b>종목 · 시장별: <span data-k="by_market">${mk}</span>
      · 적격 ${g.eligible} / ${latest ? "스냅샷 재무" : "기준일"} 행 ${g.rows}</div>
    <div style="color:var(--text-mute);" class="mb-2">규칙: ${escHtml(res.rule)}</div>
    ${sectorTable(res)}`;
  if (!c.selected_filtered) {
    if (latest) setStatus("warn", c.selected_total > 0 ? `필터 결과 0건입니다. (이 스냅샷 전체 선정 ${c.selected_total}건)` : "조건에 맞는 종목이 없습니다.");
    else { const [k, m] = zeroMessage(res); setStatus(k, m); }
  } else if (latest) {
    const stale = res.items.filter(x => x.stale_flag).length;
    const bad = [g.integrity_bad ? `저장된 순위·모집단 불일치 ${g.integrity_bad}행` : "", g.list_vs_pop === false ? "목록·집계 건수 불일치" : ""].filter(Boolean).join(", ");
    setStatus(bad ? "warn" : "ok", `최신 스냅샷 ${res.snapshot.snapshot_id} · 시세 기준일 ${day(res.snapshot.price_date)} · ${c.selected_filtered}종목을 표시합니다 (⚠ 재무 경고 ${stale}건, PIT 아님).${bad ? ` ${bad} — 관리자 확인 필요.` : ""}`);
  } else setStatus("ok", `${res.asof_date} 기준 ${c.selected_filtered}종목을 표시합니다.${res.official ? "" : " (composite_v1 참고용)"}`);
}

// ════════════════════════ 최신(비공식) ════════════════════════
const STALE_TEXT = (r) => {
  const s = String(r);
  if (s.startsWith("OLDER_PERIOD")) return `오래된 재무: ${s.replace(/^OLDER_PERIOD\((.*)\)$/, "$1")} (스냅샷 기준 분기보다 이전)`;
  if (s === "MIXED_ACCOUNT_PERIODS") return "혼합 재무기간: 계정별 기간말이 서로 다름";
  if (s.startsWith("BULK_MISSING_NOT_SUPPLEMENTED")) return `일괄 파일 누락·XBRL 미보완: ${s.replace(/^BULK_MISSING_NOT_SUPPLEMENTED\((.*)\)$/, "$1")}`;
  return s;
};
const SOURCE_TEXT = { OPENDART_BULK: "OpenDART 일괄 파일", OPENDART_XBRL_SUPPLEMENT: "XBRL 보완" };

function renderLatestBanner(s) {
  const prev = (s.history || []).filter(h => h.snapshot_id !== s.snapshot_id).length;
  $("cp-release").innerHTML = `
    <div style="font-weight:700;" data-source="latest" data-snapshot="${escHtml(s.snapshot_id)}">최신 재무·Composite (비공식) · 시세 기준일 ${escHtml(day(s.price_date))}
      <span style="margin-left:8px;color:#b45309;">● ${escHtml(s.basis)} · PIT 아님</span></div>
    <div style="color:var(--text-dim);margin-top:4px;">스냅샷 <code>${escHtml(s.snapshot_id)}</code> (${escHtml(s.status)}) · 재무 원천 ${escHtml(dash(s.financial_cutoff))}
      · WICS 기준 ${escHtml(day(s.wics_base_date))}, 수집 ${escHtml(kst(s.wics_collected_at))} KST · 적재 ${escHtml(kst(s.loaded_at))} KST · 활성화 ${escHtml(kst(s.activated_at))} KST
      · 보존된 이전 스냅샷 ${prev}개</div>
    <div style="margin-top:4px;padding:4px 6px;border:1px solid #f59e0b;border-radius:6px;background:#fffbeb;color:#92400e;">${escHtml(s.basis_note)}
      공식 PIT 점수는 데이터 기준 「공식 PIT composite_v2」로 직접 전환해 보세요(자동 대체 없음).</div>`;
}

// 저장된 순위·상위 비율 정합성(공식 경로와 같은 점검, 다시 계산해 바꾸지 않고 불일치 행 수만 센다)
function integrityBad(pop) {
  const n = {}; for (const r of pop) n[r.wics_code] = (n[r.wics_code] || 0) + 1;
  let bad = 0;
  for (const r of pop) {
    const m = n[r.wics_code];
    if (!r.wics_code || r.composite_rank == null || r.composite_rank > m || r.composite_rank_total !== m
        || Math.abs(r.composite_rank * 100 / m - Number(r.composite_top_pct)) > 5.01e-5) bad++;
  }
  return bad;
}

// 최신: 활성 스냅샷 확인 → 적격 모집단(점수 있는 전체) → 목록. 세 요청은 같은 snapshot_id 로 고정한다.
async function runLatest() {
  const my = ++st.seq; if (st.ctrl) st.ctrl.abort(); st.ctrl = new AbortController(); const signal = st.ctrl.signal;
  clearResult(); setStatus("info", "최신 스냅샷을 확인하는 중…"); $("cp-run").disabled = false;
  const ok = () => my === st.seq && st.source === LATEST;
  try {
    const s = await req(`${LBASE}/snapshot`, signal);                       // 조회할 때마다 현재 활성 스냅샷을 다시 읽는다
    if (!ok()) return;
    st.snap = s; renderLatestBanner(s);
    $("cp-date").innerHTML = `<option value="${escHtml(day(s.price_date))}">${escHtml(day(s.price_date))} (스냅샷 시세 기준일)</option>`;
    $("cp-filter-note").textContent = "시장·업종·검색은 표시 필터입니다(저장된 업종 내 순위·백분위는 바뀌지 않음).";
    const sid = encodeURIComponent(s.snapshot_id);
    const pop = await req(`${LBASE}/screen?snapshot_id=${sid}&top_pct=100&limit=5000`, signal);
    if (!ok()) return;
    if (pop.snapshot_id !== s.snapshot_id) throw new ApiError(0, "스냅샷이 조회 중 바뀌었습니다. 다시 조회해 주세요.");
    if (pop.count >= 5000) throw new ApiError(0, "적격 모집단이 조회 한도(5,000행)에 닿아 집계를 신뢰할 수 없습니다.");
    st.pop = pop.items;
    // 업종 목록: 스냅샷의 업종 전체 + 적격 수(점수 있는 종목)와 Top20% 선정 수(저장값)
    const elig = {}, t20 = {};
    for (const r of st.pop) { elig[r.wics_code] = (elig[r.wics_code] || 0) + 1; if (Number(r.composite_top_pct) <= 20) t20[r.wics_code] = (t20[r.wics_code] || 0) + 1; }
    const keep = $("cp-sector").value;
    $("cp-sector").innerHTML = `<option value="">전체</option>` + (s.sectors || []).map(x =>
      `<option value="${escHtml(x.wics_code)}">${escHtml(x.wics_code)} ${escHtml(x.wics_name || "")} (적격 ${elig[x.wics_code] || 0}${t20[x.wics_code] ? "" : ", Top20% 0"})</option>`).join("");
    $("cp-sector").value = [...$("cp-sector").options].some(o => o.value === keep) ? keep : "";
    setStatus("info", "조회 중…");
    const mode = $("cp-toppct").value;
    const p = new URLSearchParams({ snapshot_id: s.snapshot_id, limit: "5000" });
    if (mode === "all_unscored") p.set("include_unscored", "true");
    else p.set("top_pct", mode === "all" ? "100" : mode);
    if ($("cp-market").value) p.set("market", $("cp-market").value);
    if ($("cp-sector").value) p.set("sector", $("cp-sector").value);
    const list = await req(`${LBASE}/screen?${p}`, signal);
    if (!ok()) return;
    if (list.snapshot_id !== s.snapshot_id) throw new ApiError(0, "스냅샷이 조회 중 바뀌었습니다. 다시 조회해 주세요.");
    st.result = latestResult(s, st.pop, list, mode); renderSummary(st.result); applyRows(); $("cp-csv").disabled = !list.items.length;
  } catch (e) {
    if (e.name === "AbortError" || !ok()) return;
    clearResult(); st.snap = null; st.pop = null; $("cp-release").innerHTML = ""; $("cp-date").innerHTML = "";
    $("cp-sector").innerHTML = `<option value="">전체</option>`; showError(e);
  }
}

// 최신 결과를 공식 결과와 같은 모양으로(집계만, 순위·백분위 재계산 없음). 집계는 공식 API 와 같은 정의:
// 전체 선정·시장별·업종별 선정 = 시장·업종 필터 적용 전 선정 집합, 적격 모집단 = 저장된 백분위가 있는 종목 수.
function latestResult(s, pop, list, mode) {
  const th = mode === "20" ? 20 : mode === "30" ? 30 : null;
  const picked = pop.filter(r => th === null || Number(r.composite_top_pct) <= th);
  const by_market = {}; for (const r of picked) by_market[r.market || "UNKNOWN"] = (by_market[r.market || "UNKNOWN"] || 0) + 1;
  const names = {}; for (const x of s.sectors || []) names[x.wics_code] = x.wics_name;
  const elig = {}; for (const r of pop) { elig[r.wics_code] = (elig[r.wics_code] || 0) + 1; names[r.wics_code] = names[r.wics_code] || r.wics_name; }
  const by_sector = Object.keys(elig).sort().map(w => {
    const sel = picked.filter(r => r.wics_code === w).length;
    return { wics_code: w, wics_name: names[w], eligible_population: elig[w], selected: sel, note: th !== null && !sel ? `저장된 업종 내 백분위 ≤ ${th}% 종목 없음` : "" };
  });
  const items = [...list.items].sort((a, b) => (a.wics_code || "~").localeCompare(b.wics_code || "~") || (a.composite_rank ?? 1e9) - (b.composite_rank ?? 1e9) || a.stock_code.localeCompare(b.stock_code));
  const filters = { market: $("cp-market").value || null, sector_wics_code: $("cp-sector").value || null };
  const expect = picked.filter(r => (!filters.market || r.market === filters.market) && (!filters.sector_wics_code || r.wics_code === filters.sector_wics_code)).length;
  return {
    source: LATEST, official: false, snapshot: s, top_pct: mode, asof_date: day(s.price_date), filters,
    rule: th !== null ? `WICS 업종 내 저장된 composite_top_pct ≤ ${th}(경계 포함). 스냅샷의 저장된 순위·백분위 그대로, 시장·업종·검색은 표시 필터`
      : mode === "all_unscored" ? "스냅샷의 모든 종목(점수 없는 종목 포함, 점수 없는 종목은 순위 —)" : "업종 적격 모집단 전체(저장된 순위·백분위 표시)",
    counts: { selected_total: mode === "all_unscored" ? list.count : picked.length, selected_filtered: list.count, by_market, by_sector },
    diagnostics: { eligible: pop.length, rows: (s.row_counts && s.row_counts.fin_metrics) ?? "—", integrity_bad: integrityBad(pop), list_vs_pop: mode === "all_unscored" ? null : expect === list.count },
    items,
  };
}

// ════════════════════════ 표·정렬·검색(공통) ════════════════════════
const COLS_OFFICIAL = [
  ["stock_code", "종목코드", "s"], ["company_name", "종목명", "s"], ["market", "시장", "s"], ["wics_name", "업종", "s"],
  ["value_score", "가치", "n"], ["growth_score", "성장", "n"], ["composite_score", "Composite", "n"],
  ["composite_rank", "업종 순위", "n"], ["composite_rank_total", "적격 모집단", "n"], ["composite_top_pct", "상위 %", "n"],
  ["per", "PER", "n"], ["pbr", "PBR", "n"], ["psr", "PSR", "n"], ["pcr", "PCR", "n"], ["peg", "PEG", "n"], ["eps_growth_annual_pct", "EPS 성장률(%)", "n"],
];
const COLS_LATEST = [...COLS_OFFICIAL.slice(0, 4), ["period_end", "재무 기준", "s"], ...COLS_OFFICIAL.slice(4)];
const cols = () => (st.result && st.result.source === LATEST ? COLS_LATEST : COLS_OFFICIAL);

function applyRows() {
  const res = st.result; if (!res) return;
  const q = $("cp-search").value.trim().toLowerCase();
  let rows = res.items.filter(it => !q || it.stock_code.toLowerCase().includes(q) || (it.company_name || "").toLowerCase().includes(q));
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
  const latest = st.result.source === LATEST;
  const arrow = (k) => (st.sort.key === k ? (st.sort.dir > 0 ? " ▲" : " ▼") : "");
  const cell = (it, [k, , t]) => {
    if (k === "wics_name") return `${escHtml(dash(it.wics_code))} ${escHtml(it.wics_name || "")}`;
    if (k === "period_end") {
      const w = (it.stale_reasons || []).map(STALE_TEXT);
      return `${escHtml(day(it.period_end))}${it.data_source === "OPENDART_XBRL_SUPPLEMENT" ? ` <span title="XBRL 보완" style="color:var(--text-mute);">X</span>` : ""}${it.stale_flag ? ` <span data-stale="1" title="${escHtml(w.join(" / "))}" style="cursor:help;color:#b45309;">⚠</span>` : ""}`;
    }
    if (t === "s") return escHtml(dash(it[k]));
    if (k === "composite_rank" || k === "composite_rank_total") return dash(it[k]);
    if (k === "eps_growth_annual_pct" && it.eps_cap_applied)
      return `${num(it[k])}<span title="실제 값. 점수 산정 시 500% 상한 적용(산정용 ${num(it.eps_growth_score_input)})" style="cursor:help;color:var(--brand);font-weight:700;"> ▲상한</span>`;
    if ((["per", "pbr", "psr", "pcr"].includes(k) || (latest && k === "peg")) && (it[k] === null || it[k] === undefined))
      return `<span title="${escHtml(ratioReason(it, k))}" style="cursor:help;border-bottom:1px dotted var(--text-mute);">—</span>`;
    return num(it[k], k === "peg" ? 3 : 2);   // PEG 는 작은 값이 많아 셋째 자리까지
  };
  const C = cols();
  $("cp-table").innerHTML = `<table class="w-full text-xs" id="cp-grid" data-source="${escHtml(st.result.source)}"><thead><tr>${C.map(([k, h, t]) =>
      `<th class="py-2 px-2" data-sort="${k}" style="cursor:pointer;white-space:nowrap;text-align:${t === "s" ? "left" : "right"};">${h}${arrow(k)}</th>`).join("")}</tr></thead>
    <tbody>${rows.map(it => `<tr data-code="${escHtml(it.stock_code)}" style="cursor:pointer;">${C.map(c =>
      `<td class="py-1 px-2" style="text-align:${c[2] === "s" ? "left" : "right"};white-space:nowrap;">${cell(it, c)}</td>`).join("")}</tr>`).join("")}</tbody></table>
    <div class="mt-1" style="color:var(--text-mute);">${rows.length}행 (결측은 “—”, 0 으로 바꾸지 않음)${latest ? " · ⚠ 오래된·혼합 재무 경고(마우스를 올리면 사유) · X = XBRL 보완" : ""}</div>`;
}

// ════════════════════════ 종목 상세 ════════════════════════
// 상세는 현재 결과를 만든 원천의 API 만 부른다(최신 결과면 같은 snapshot_id 로 고정).
async function showDetail(code) {
  const res = st.result; const it = res?.items.find(x => x.stock_code === code); if (!res || !it) return;
  clearDetail(); const my = st.dseq; st.dctrl = new AbortController(); const signal = st.dctrl.signal;
  const live = () => my === st.dseq && st.result === res;
  $("cp-detail-card").classList.remove("hidden"); $("cp-detail").innerHTML = "불러오는 중…";
  try {
    if (res.source === LATEST) {
      const d = await req(`${LBASE}/stocks/${encodeURIComponent(code)}?snapshot_id=${encodeURIComponent(res.snapshot.snapshot_id)}`, signal);
      if (!live()) return;
      $("cp-detail").innerHTML = latestDetailHtml(d);
    } else {
      const r = st.release;
      const [snap, sc] = await Promise.all([req(`${BASE}/${encodeURIComponent(code)}/snapshot`, signal),
        req(`${BASE}/${encodeURIComponent(code)}/scores?strategy_version=${encodeURIComponent(res.strategy_version)}&limit=24`, signal)]);
      if (!live()) return;
      $("cp-detail").innerHTML = officialDetailHtml(it, r, snap, sc, res);
    }
  } catch (e) {
    if (e.name === "AbortError" || !live()) return; const [, m] = errorMessage(e); $("cp-detail").innerHTML = `<span data-state="error" style="color:var(--red);">${escHtml(m)}</span>`;
  }
}

function latestDetailHtml(d) {
  const it = d.item;
  const warn = (it.stale_reasons || []);
  const ttm = it.ttm_source && typeof it.ttm_source === "object" ? Object.entries(it.ttm_source).map(([k, v]) => `${escHtml(k)}: ${escHtml(typeof v === "object" ? JSON.stringify(v) : v)}`).join(" · ") : "—";
  const rows = [
    ["데이터 기준", `<span style="color:#b45309;font-weight:700;">${escHtml(d.basis)} · 최신 기준(PIT 아님)</span> — ${escHtml(d.basis_note)}`],
    ["스냅샷", `<code>${escHtml(d.snapshot_id)}</code> (${escHtml(d.status)}) · 시세 기준일 ${escHtml(day(d.price_date))} · 재무 원천 ${escHtml(dash(d.financial_cutoff))} · WICS 기준 ${escHtml(day(d.wics_base_date))}, 수집 ${escHtml(kst(d.wics_collected_at))} KST`],
    ["재무 기준기간", `${escHtml(day(it.period_end))} (${escHtml(it.report_period || "—")}) · 연결/별도 ${escHtml(it.scope || "—")}`],
    ["계정별 기준기간", `매출 ${escHtml(day(it.revenue_period_end))} · 지배순이익 ${escHtml(day(it.net_income_period_end))} · 영업CF ${escHtml(day(it.operating_cash_flow_period_end))} · 자본 ${escHtml(day(it.equity_period_end))}`],
    ["재무 TTM", `매출 ${eok(it.revenue_ttm)} · 지배순이익 ${eok(it.net_income_ttm)} · 영업CF ${eok(it.operating_cash_flow_ttm)} · 자본(최근) ${eok(it.equity_latest)}`],
    ["가치평가", `종가 ${num(it.close_price, 0)}원 · 시가총액 ${eok(it.market_cap)} · PER ${num(it.per)} · PBR ${num(it.pbr, 3)} · PCR ${num(it.pcr)} · PSR ${num(it.psr, 3)}
      ${["per", "pbr", "pcr", "psr"].filter(k => it[k] === null || it[k] === undefined).map(k => `<br><span style="color:var(--brand);">${k.toUpperCase()} 없음: ${escHtml(ratioReason(it, k))}</span>`).join("")}`],
    ["성장", `EPS 성장률(연간) ${num(it.eps_growth_annual_pct)}% (${escHtml(it.annual_growth_status || "상태 정보 없음")}) · PEG ${num(it.peg, 3)} (${escHtml(it.peg_status || "상태 정보 없음")})`],
    ["점수", `가치 ${num(it.value_score)} · 성장 ${num(it.growth_score)} · Composite <b>${num(it.composite_score)}</b> (${escHtml(it.composite_status || "—")})`],
    ["업종 내 순위", `${escHtml(dash(it.wics_code))} ${escHtml(it.wics_name || "")} · ${it.composite_rank ? `${it.composite_rank} / ${it.composite_rank_total}` : "—"} · 업종 내 백분위 ${num(it.composite_top_pct)}% · Composite20 ${it.in_composite20 ? "예" : "아니오"}`],
    ["공시·가용일", `접수번호 ${escHtml(it.filing_rcept_no || "—")} (접수 ${escHtml(day(it.filing_rcept_dt))}) · 정보 가용일 ${escHtml(day(it.info_available_date))}`],
    ["원천", `${escHtml(SOURCE_TEXT[it.data_source] || it.data_source || "—")} · TTM 선택 ${ttm}`],
    ["경고", warn.length ? warn.map(w => `<span data-warn="${escHtml(String(w).replace(/\(.*$/, ""))}" style="color:#b45309;">⚠ ${escHtml(STALE_TEXT(w))}</span>`).join("<br>") : "없음"],
    ["점수 구성 요소", `<span style="color:var(--text-mute);">지표별 유효 여부·점수 포함 여부·세부 규칙: 정보 없음(최신 스냅샷에 저장되지 않음) · EPS 500% 상한 적용 여부: 정보 없음</span>`],
    ["점수 시계열", `<span style="color:var(--text-mute);">시계열 없음(최신 분석은 활성 스냅샷 1개 기준). 기준일별 점수 이력은 데이터 기준 「공식 PIT composite_v2」에서 봅니다.</span>`],
  ];
  return `<div class="mb-2" data-source="latest" data-snapshot="${escHtml(d.snapshot_id)}"><b>${escHtml(it.company_name || "")}</b> (${escHtml(it.stock_code)}) · ${escHtml(dash(it.market))}</div>
    <table class="w-full">${rows.map(([k, v]) => `<tr><td class="p-1 font-semibold" style="width:140px;vertical-align:top;">${k}</td><td class="p-1">${v}</td></tr>`).join("")}</table>`;
}

function officialDetailHtml(it, r, snap, sc, res) {
  const vd = snap.valuation_metrics?.valuation_detail;
  return `
      <div class="mb-2" data-source="${escHtml(res.source)}"><b>${escHtml(it.company_name)}</b> (${escHtml(it.stock_code)}) · ${escHtml(dash(it.market))} · ${escHtml(dash(it.wics_code))} ${escHtml(it.wics_name || "")}
        · ${escHtml(res.asof_date)} 기준 업종 순위 ${dash(it.composite_rank)} / ${dash(it.composite_rank_total)} (상위 ${num(it.composite_top_pct)}%)</div>
      <div class="grid md:grid-cols-3 gap-3 mb-2">
        <div>가치 ${num(it.value_score)} · 성장 ${num(it.growth_score)} · Composite <b>${num(it.composite_score)}</b><br>EPS 성장률 ${num(it.eps_growth_annual_pct)}% · PEG ${num(it.peg, 3)}
          ${it.growth_score_status && it.growth_score_status !== "ok" ? `<br><span style="color:var(--brand);">성장점수 상태: ${escHtml(it.growth_score_status)}</span>` : ""}</div>
        <div>PER ${num(it.per)} · PBR ${num(it.pbr)} · PSR ${num(it.psr)}${it.psr_status ? ` (${escHtml(it.psr_status)}${it.psr_is_fallback ? ", 이전 기간 대체" : ""})` : ""} · PCR ${num(it.pcr)}
          ${["per", "pbr", "psr", "pcr"].filter(k => it[k] === null || it[k] === undefined).map(k => `<br><span style="color:var(--brand);">${k.toUpperCase()} 없음: ${escHtml(ratioReason(it, k))}</span>`).join("")}
          ${vd ? `<br>밸류에이션 릴리스 ${escHtml(vd.release_id)} · 가격일 ${escHtml(vd.market_price_date)}` : ""}</div>
        <div>최근 시세 ${snap.latest_price ? `${num(snap.latest_price.close_price, 0)}원 (${escHtml(snap.latest_price.trade_date)})` : "—"}
          <br><span style="color:var(--text-mute);">시세일은 점수 기준일과 다를 수 있습니다.</span></div>
      </div>
      ${componentsHtml(it, r, res)}
      <div class="font-semibold mt-3 mb-1">점수 시계열</div>
      <div class="overflow-x-auto"><table class="w-full text-xs"><thead><tr><th class="py-1 px-2" style="text-align:left;">기준일</th><th class="py-1 px-2" style="text-align:right;">가치</th>
        <th class="py-1 px-2" style="text-align:right;">성장</th><th class="py-1 px-2" style="text-align:right;">Composite</th><th class="py-1 px-2" style="text-align:right;">순위</th><th class="py-1 px-2" style="text-align:right;">상위 %</th></tr></thead>
        <tbody>${sc.items.map(x => `<tr><td class="py-1 px-2">${escHtml(x.as_of_date)}</td><td class="py-1 px-2" style="text-align:right;">${num(x.value_score)}</td>
          <td class="py-1 px-2" style="text-align:right;">${num(x.growth_score)}</td><td class="py-1 px-2" style="text-align:right;">${num(x.composite_score)}</td>
          <td class="py-1 px-2" style="text-align:right;">${dash(x.composite_rank)}</td><td class="py-1 px-2" style="text-align:right;">${num(x.composite_top_pct)}</td></tr>`).join("")}</tbody></table></div>`;
}

// ── 점수 구성 요소(서버가 준 원천 값·규칙 판정만 표시, 지표별 점수·기여도는 역산하지 않는다) ──
const yn = (v) => (v === true ? "예" : v === false ? "아니오" : "정보 없음");
function componentsHtml(it, rel, res) {
  if (!rel || !rel.official) {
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
    <div style="color:var(--text-mute);" class="mb-2">대체 개월: 주 보고기간에서 값이 비어 이전 기간(최대 12개월 전)으로 대신했을 때의 개월 수입니다. 점수 기준일(${escHtml(res.asof_date)}) 대비 경과 기간이 아닙니다. 지표별 백분위 점수·기여도: 정보 없음(검증된 자료에 저장되지 않음).</div>
    <div class="font-semibold mb-1">성장점수 구성</div>
    <div style="color:var(--text-dim);">${escHtml(it.growth_rule || "")}</div>
    <div>EPS 성장률(실제) <b>${num(it.eps_growth_annual_pct)}%</b> · 점수 산정용 ${num(it.eps_growth_score_input)}% · 500% 상한 적용 ${yn(it.eps_cap_applied)} · 성장점수 포함 ${yn(it.eps_in_growth_score)}</div>
    <div>PEG ${num(it.peg, 3)} · 상태 ${escHtml(it.peg_status || "정보 없음")} · 경고 ${yn(it.peg_warning_flag)} · 성장점수 포함 ${yn(it.peg_in_growth_score)} · 성장점수 <b>${num(it.growth_score)}</b></div>
    <div class="mt-1">Composite = 가치 ${num(it.value_score)} × 0.5 + 성장 ${num(it.growth_score)} × 0.5 = <b>${num(it.composite_score)}</b>(저장값)</div></div>`;
}

// ════════════════════════ CSV(현재 화면과 같은 원천·필터·검색·정렬의 전체 결과) ════════════════════════
const csvCell = (v) => {
  if (v === null || v === undefined) return "";
  const s = Array.isArray(v) ? v.join("; ") : typeof v === "object" ? JSON.stringify(v) : String(v);
  return /[",\r\n]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s;
};
const csvLine = (s) => String(s).replace(/[\r\n]+/g, " ");

function downloadCsv() {
  const res = st.result; if (!res || !st.rows.length || res.source !== st.source) return;
  const search = $("cp-search").value.trim();
  let keys, head, name;
  if (res.source === LATEST) {
    const s = res.snapshot;
    keys = ["stock_code", "company_name", "market", "wics_code", "wics_name", "value_score", "growth_score", "composite_score", "composite_status", "composite_rank", "composite_rank_total",
            "composite_top_pct", "in_composite20", "per", "pbr", "psr", "pcr", "per_status", "pbr_status", "psr_status", "pcr_status", "peg", "peg_status", "eps_growth_annual_pct", "annual_growth_status",
            "close_price", "market_cap", "period_end", "report_period", "scope", "revenue_ttm", "net_income_ttm", "operating_cash_flow_ttm", "equity_latest",
            "revenue_period_end", "net_income_period_end", "operating_cash_flow_period_end", "equity_period_end", "filing_rcept_no", "filing_rcept_dt", "info_available_date",
            "data_source", "stale_flag", "stale_reasons"];
    head = [
      `# data_source=LATEST_SNAPSHOT (최신 재무·Composite 비공식) basis=${s.basis} pit=false`,
      `# snapshot_id=${s.snapshot_id} status=${s.status} price_date=${day(s.price_date)} financial_cutoff=${s.financial_cutoff ?? ""}`,
      `# wics_base_date=${day(s.wics_base_date)} wics_collected_at=${s.wics_collected_at ?? ""} loaded_at=${s.loaded_at ?? ""} activated_at=${s.activated_at ?? ""}`,
      `# top_pct=${res.top_pct} filters market=${res.filters.market ?? "ALL"} sector=${res.filters.sector_wics_code ?? "ALL"} search=${search} rows=${st.rows.length} selected_total=${res.counts.selected_total}`,
      `# rule=${res.rule}`,
      `# 재무 기준기간=행별 period_end(계정별 *_period_end), 시세 기준일=price_date. 결측은 빈 칸(0 아님). 순위·백분위는 스냅샷 저장값. ${s.basis_note}`,
    ];
    name = `composite-latest-${s.snapshot_id}-top${res.top_pct}.csv`;
  } else {
    const rel = st.release;
    keys = ["stock_code", "company_name", "market", "wics_code", "wics_name", "value_score", "growth_score", "composite_score", "composite_rank", "composite_rank_total",
            "composite_top_pct", "per", "pbr", "psr", "pcr", "peg", "eps_growth_annual_pct", "eps_growth_score_input", "eps_cap_applied", "per_status", "pbr_status", "psr_status", "pcr_status",
            "value_score_component_count", "per_in_value_score", "pbr_in_value_score", "pcr_in_value_score", "psr_in_value_score", "peg_status", "peg_warning_flag", "peg_in_growth_score",
            "per_period_lag_months", "pbr_period_lag_months", "psr_period_lag_months", "pcr_period_lag_months", "per_source_period_end", "pbr_source_period_end", "psr_source_period_end", "pcr_source_period_end",
            "growth_score_status", "composite_score_status"];
    head = [
      res.official ? `# data_source=OFFICIAL_PIT (공식 PIT composite_v2) pit=true` : `# data_source=REFERENCE_V1 (composite_v1 참고용, 비 PIT 기존 점수) pit=false`,
      `# strategy_version=${res.strategy_version} official=${res.official} asof_date=${res.asof_date} top_pct=${res.top_pct}`,
      `# release_id=${res.release?.release_id ?? ""} b5_sha256=${res.release?.b5_sha256 ?? ""} valuation_version=${res.release?.valuation_version ?? ""} db_refreshed_at=${res.release?.db_refreshed_at ?? ""}`,
      `# filters market=${res.filters.market ?? "ALL"} sector=${res.filters.sector_wics_code ?? "ALL"} search=${search} rows=${st.rows.length} selected_total=${res.counts.selected_total}`,
      `# rule=${res.rule}`,
      `# 재무 기준기간=점수 기준일(asof_date)까지 공시된 재무, 지표별 원천 기간말은 *_source_period_end. 시세 기준=밸류에이션 릴리스(종목별 가격일은 상세 화면). 결측은 빈 칸(0 아님). 점수 기준일과 운영 반영일은 다르다. eps_growth_annual_pct=실제 값, eps_growth_score_input=점수 산정용(500% 상한). *_period_lag_months=주 보고기간 대비 대체 개월(기준일 대비 아님).${rel && !rel.official ? " composite_v1 참고용." : ""}`,
    ];
    name = `composite-${res.strategy_version}-${res.asof_date}-top${res.top_pct}.csv`;
  }
  const csv = "﻿" + [...head.map(csvLine), keys.join(","), ...st.rows.map(r => keys.map(k => csvCell(r[k])).join(","))].join("\r\n");
  const a = document.createElement("a");
  a.href = URL.createObjectURL(new Blob([csv], { type: "text/csv;charset=utf-8" }));
  a.download = name; a.click();
}

const run = () => (isLatest() ? runLatest() : runOfficial());

function init() {
  if (st.inited) return; st.inited = true;
  $("cp-strategy").addEventListener("change", () => { $("cp-sector").value = ""; loadSource(); });
  $("cp-date").addEventListener("change", async () => {
    if (isLatest() || !st.release) return;
    const my = st.seq; renderRelease(st.release); await loadSectors(my, st.ctrl?.signal); if (my === st.seq) runOfficial();
  });
  ["cp-market", "cp-sector", "cp-toppct"].forEach(id => $(id).addEventListener("change", run));
  $("cp-run").addEventListener("click", () => (isLatest() ? runLatest() : st.release ? runOfficial() : loadRelease()));
  $("cp-search").addEventListener("input", applyRows);
  $("cp-csv").addEventListener("click", downloadCsv);
  $("cp-status").addEventListener("click", (ev) => {
    const b = ev.target.closest("button[data-switch-source]"); if (!b) return;
    $("cp-strategy").value = b.dataset.switchSource; $("cp-sector").value = ""; loadSource();   // 사용자가 누를 때만 전환(자동 대체 아님)
  });
  $("cp-table").addEventListener("click", (ev) => {
    const th = ev.target.closest("th[data-sort]");
    if (th) { const k = th.dataset.sort; st.sort = { key: k, dir: st.sort.key === k ? -st.sort.dir : 1 }; applyRows(); return; }
    const tr = ev.target.closest("tr[data-code]"); if (tr) showDetail(tr.dataset.code);
  });
}

export function onCompositeViewActivated(view) {
  if (view !== "robo-composite") return;
  init(); loadSource();   // 진입할 때마다 현재 데이터 기준을 다시 읽는다(최신이면 그때의 활성 스냅샷)
}
