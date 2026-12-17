/* FU-5 최신 기업분석(app.html#latest-analysis). 조회 전용. 값·순위·백분위는 서버(/api/latest/*) 저장값 그대로이며 다시 계산하지 않는다.
 * 모든 화면에 "최신 기준(PIT 아님)"과 기준일(시세·재무·WICS 기준/수집·갱신)을 표시하고, 오래된 재무·원본 누락은 ⚠ 로 표시한다. */
import { escHtml } from "/js/common.js";

const BASE = "/api/latest";
const $ = (id) => document.getElementById(id);
const st = { inited: false, snap: null, seq: 0 };
const num = (v, d = 2) => (v === null || v === undefined ? "—" : Number(v).toLocaleString("ko-KR", { minimumFractionDigits: d, maximumFractionDigits: d }));
const eok = (v) => (v === null || v === undefined ? "—" : (Number(v) / 1e8).toLocaleString("ko-KR", { maximumFractionDigits: 0 }) + "억");
const dt = (v) => (v ? String(v).slice(0, 10) : "—");
const kst = (v) => { if (!v) return "—"; const t = new Date(v); return Number.isNaN(t.getTime()) ? String(v) : t.toLocaleString("ko-KR", { timeZone: "Asia/Seoul", hour12: false }) + " KST"; };

async function req(path) {
  const res = await fetch(path, { credentials: "include" });
  let data = null; try { data = await res.json(); } catch (_) {}
  if (!res.ok) { const e = new Error((data && data.detail) || `HTTP ${res.status}`); e.status = res.status; throw e; }
  return data;
}

function status(state, text) { $("la-status").innerHTML = `<span data-state="${state}">${escHtml(text)}</span>`; }

function renderMeta(s) {
  $("la-basis").textContent = s.basis_note;
  $("la-meta").innerHTML = `<b>스냅샷</b> ${escHtml(s.snapshot_id)} (${escHtml(s.status)}) · <b>시세 기준일</b> ${dt(s.price_date)} · <b>재무 원천</b> ${escHtml(s.financial_cutoff)}
    · <b>WICS</b> 기준 ${dt(s.wics_base_date)}, 수집 ${escHtml(kst(s.wics_collected_at))} · <b>갱신(적재)</b> ${escHtml(kst(s.loaded_at))}
    · <b>활성화</b> ${escHtml(kst(s.activated_at))} · <b>구분</b> <span style="color:#b45309">${escHtml(s.basis)} (PIT 아님)</span>
    <br><span style="color:var(--text-mute)">행 수: ${escHtml(JSON.stringify(s.row_counts))}</span>`;
  const sel = $("la-sector"); const cur = sel.value;
  sel.innerHTML = `<option value="">전체</option>` + (s.sectors || []).map((x) => `<option value="${escHtml(x.wics_code)}">${escHtml(x.wics_name)}</option>`).join("");
  sel.value = cur;
}

const COLS = [["stock_code", "코드"], ["company_name", "종목명"], ["wics_name", "업종"], ["period_end", "재무 기준"], ["per", "PER"], ["pbr", "PBR"], ["pcr", "PCR"], ["psr", "PSR"],
  ["eps_growth_annual_pct", "EPS성장(연,%)"], ["peg", "PEG"], ["value_score", "가치"], ["growth_score", "성장"], ["composite_score", "Composite"], ["composite_rank", "업종 순위"], ["composite_top_pct", "업종 백분위(%)"]];

function cell(it, k) {
  if (k === "period_end") return dt(it.period_end) + (it.stale_flag ? ` <span title="${escHtml((it.stale_reasons || []).join(", "))}">⚠</span>` : "");
  if (k === "composite_rank") return it.composite_rank ? `${it.composite_rank}/${it.composite_rank_total}` : "—";
  if (["per", "pbr", "pcr", "psr", "peg"].includes(k)) return it[k] === null ? `<span title="${escHtml(it[k + "_status"] || "")}">—</span>` : num(it[k]);
  if (["value_score", "growth_score", "composite_score", "composite_top_pct", "eps_growth_annual_pct"].includes(k)) return num(it[k]);
  return escHtml(it[k] ?? "—");
}

async function run() {
  const my = ++st.seq; status("loading", "조회 중…");
  const tp = $("la-toppct").value; const p = new URLSearchParams();
  if (tp === "all") p.set("include_unscored", "true"); else if (tp) p.set("top_pct", tp); else p.set("top_pct", "100");
  for (const [k, id] of [["sector", "la-sector"], ["market", "la-market"], ["q", "la-search"]]) if ($(id).value) p.set(k, $(id).value.trim());
  try {
    const d = await req(`${BASE}/screen?${p}`); if (my !== st.seq) return;
    const stale = d.items.filter((x) => x.stale_flag).length;
    $("la-table").innerHTML = `<table id="la-grid" class="w-full text-xs"><thead><tr>${COLS.map(([, h]) => `<th class="text-left p-1">${h}</th>`).join("")}</tr></thead><tbody>` +
      d.items.map((it) => `<tr data-code="${escHtml(it.stock_code)}" style="cursor:pointer">${COLS.map(([k]) => `<td class="p-1">${cell(it, k)}</td>`).join("")}</tr>`).join("") + `</tbody></table>`;
    status(d.count ? "ok" : "empty", d.count ? `${d.count}건 (⚠ 오래된 재무 ${stale}건) · 기준: ${tp === "all" ? "전체(미산출 포함)" : tp ? "업종별 Top" + tp + "%" : "점수 있는 전체"}` : "조건에 맞는 종목이 없습니다.");
    $("la-status").querySelector("span").dataset.count = String(d.count);
  } catch (e) { if (my !== st.seq) return; $("la-table").innerHTML = ""; status("error", e.status === 404 ? "활성 스냅샷이 없습니다(관리자 승인 뒤 활성화)." : e.status === 401 ? "로그인이 필요합니다." : `조회 실패: ${e.message}`); }
}

async function detail(code) {
  try {
    const d = await req(`${BASE}/stocks/${encodeURIComponent(code)}`); const it = d.item;
    const rows = [["재무 기준기간", `${dt(it.period_end)} (${escHtml(it.report_period || "—")}) · 연결/별도 ${escHtml(it.scope || "—")} · 결산월 ${escHtml(it.fiscal_year_end_month || "—")}`],
      ["계정별 기간말", `매출 ${dt(it.revenue_period_end)} · 순이익 ${dt(it.net_income_period_end)} · 영업CF ${dt(it.operating_cash_flow_period_end)} · 자본 ${dt(it.equity_period_end)}`],
      ["TTM", `매출 ${eok(it.revenue_ttm)} · 지배순이익 ${eok(it.net_income_ttm)} · 영업CF ${eok(it.operating_cash_flow_ttm)} · 자본 ${eok(it.equity_latest)}`],
      ["가치평가", `종가 ${num(it.close_price, 0)} · 시총 ${eok(it.market_cap)} · PER ${num(it.per)} · PBR ${num(it.pbr)} · PCR ${num(it.pcr)} · PSR ${num(it.psr)}`],
      ["성장", `EPS 성장률(연간) ${num(it.eps_growth_annual_pct)}% (${escHtml(it.annual_growth_status || "—")}) · PEG ${num(it.peg)} (${escHtml(it.peg_status || "—")})`],
      ["점수", `가치 ${num(it.value_score)} · 성장 ${num(it.growth_score)} · Composite ${num(it.composite_score)} · 업종 ${escHtml(it.wics_name || "—")} ${it.composite_rank ? it.composite_rank + "/" + it.composite_rank_total : "—"} (상위 ${num(it.composite_top_pct)}%) · Composite20 ${it.in_composite20 ? "예" : "아니오"}`],
      ["공시·가용일", `접수 ${escHtml(it.filing_rcept_no || "—")} (${dt(it.filing_rcept_dt)}) · 정보 가용일 ${dt(it.info_available_date)}`],
      ["원천", `${escHtml(it.data_source || "—")} · TTM 선택 ${escHtml(JSON.stringify(it.ttm_source || {}))}`],
      ["경고", it.stale_flag ? `⚠ ${escHtml((it.stale_reasons || []).join(", "))}` : "없음"],
      ["기준", `${escHtml(d.basis)} — ${escHtml(d.basis_note)} · 시세 ${dt(d.price_date)} · WICS ${dt(d.wics_base_date)}`]];
    $("la-detail").innerHTML = `<b>${escHtml(it.company_name || "")} (${escHtml(it.stock_code)})</b><table class="w-full mt-2">${rows.map(([k, v]) => `<tr><td class="p-1 font-semibold" style="width:140px">${k}</td><td class="p-1">${v}</td></tr>`).join("")}</table>`;
    $("la-detail-card").classList.remove("hidden");
  } catch (e) { $("la-detail").textContent = `상세 조회 실패: ${e.message}`; $("la-detail-card").classList.remove("hidden"); }
}

async function init() {
  if (st.inited) return; st.inited = true;
  $("la-run").addEventListener("click", run);
  $("la-search").addEventListener("keydown", (e) => { if (e.key === "Enter") run(); });
  $("la-table").addEventListener("click", (ev) => { const tr = ev.target.closest("tr[data-code]"); if (tr) detail(tr.dataset.code); });
}

async function loadSnapshot() {
  try { st.snap = await req(`${BASE}/snapshot`); renderMeta(st.snap); await run(); }
  catch (e) { $("la-meta").textContent = e.status === 404 ? "활성 스냅샷이 없습니다(관리자 승인 뒤 활성화)." : `스냅샷 조회 실패: ${e.message}`; status("error", $("la-meta").textContent); }
}

export function onLatestViewActivated(view) {
  if (view !== "latest-analysis") return;
  init(); loadSnapshot();
}
