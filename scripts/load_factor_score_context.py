#!/usr/bin/env python
"""factor_score_context 적재기(F1). 활성 릴리스 B5 에서 기준일별 시장·WICS 업종·업종 적격 모집단 수·점수 상태를 옮긴다. 기본 dry-run.

  FACTOR_CONTEXT_DB_URL=postgresql://user@host:port/db  (명시 필수, 기본값 없음. 비밀번호는 PGPASSWORD)
  load_factor_score_context.py --b5 B5.parquet --b5-sha SHA --release-id ID --expect-rows N --manifest-out FILE [--apply] [--replace]

계약(모두 맞아야 쓴다. 하나라도 어긋나면 쓰지 않고 종료 1):
  - B5 파일 SHA256 = --b5-sha = factor_score_releases(composite_v2).b5_sha256 = valuation_versions(ready).b5_sha256, release_id 도 같다
  - 기대 행 수는 운영자가 릴리스 기록에서 준 값(--expect-rows)이고 factor_score_releases.row_count·factor_scores(composite_v2) 행 수와 같아야 한다
    (입력에서 관측한 수를 기대값으로 쓰지 않는다)
  - factor_scores(composite_v2) 의 모든 키가 B5 에 꼭 한 번 있다. B5 의 순위·상위 비율·모집단 수가 DB 저장값과 맞는다(rank 같음, |rank/total×100 - top_pct| ≤ 5e-5,
    total = 같은 기준일·업종의 적격 행 수). 시장·업종 결측은 그대로 NULL 로 둔다(추정하지 않는다). 종목코드는 6자리 문자열.
  - 대장에 같은 릴리스가 같은 내용으로 있으면 아무것도 하지 않는다(멱등). 다른 릴리스가 있으면 --replace 없이는 거부한다.
  - 쓰기는 한 트랜잭션: 잠금 → 기존 행 삭제 → 삽입 → 대장 ready → 트랜잭션 안 재검증(행 수·내용 md5) → COMMIT. 실패하면 ROLLBACK(부분 반영 없음).
  - manifest(입력 SHA·행 수·내용 md5·적재기 SHA)를 만들고 그 SHA 를 대장에 남긴다.
"""
from __future__ import annotations

import argparse, hashlib, io, json, os, sys
from pathlib import Path

import pandas as pd
import psycopg2

STRATEGY = "composite_v2"
COLS = ["strategy_version", "stock_code", "as_of_date", "release_id", "market", "wics_code", "wics_name", "composite_rank_total",
        "value_score_status", "growth_score_status", "composite_score_status",
        "value_score_component_count", "peg_status", "peg_warning_flag"]          # 0024: 점수 구성 요소
MANIFEST_SCHEMA = 2                                                                  # 2 = 0024 열 포함
VALUE_FIELDS = ("per", "pbr", "pcr", "psr")                                          # score_repository.VALUE_METRIC_FIELDS
FINANCIAL_WICS = "G40"
CONTENT_MD5 = ("select count(*)||'|'||coalesce(md5(string_agg(concat_ws(',', stock_code, as_of_date, release_id, market, wics_code, wics_name, "
               "composite_rank_total, value_score_status, growth_score_status, composite_score_status, value_score_component_count, peg_status, peg_warning_flag), "
               "'|' order by stock_code, as_of_date)),'') "
               "from factor_score_context where strategy_version = %s")


def sha256(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 22), b""):
            h.update(b)
    return h.hexdigest()


def fail(msg: str) -> None:
    print(f"[중단] {msg} (쓰기 없음)"); sys.exit(1)


def content_md5_of(frame: pd.DataFrame) -> str:
    """DB 의 CONTENT_MD5 와 같은 직렬화(concat_ws 는 NULL 을 건너뛴다)."""
    f = frame.sort_values(["stock_code", "as_of_date"])
    parts = []
    for r in f.itertuples(index=False):
        vals = [r.stock_code, r.as_of_date, r.release_id, r.market, r.wics_code, r.wics_name,
                None if pd.isna(r.composite_rank_total) else str(int(r.composite_rank_total)), r.value_score_status, r.growth_score_status, r.composite_score_status,
                None if pd.isna(r.value_score_component_count) else str(int(r.value_score_component_count)), r.peg_status,
                None if pd.isna(r.peg_warning_flag) else ("t" if bool(r.peg_warning_flag) else "f")]   # concat_ws 는 boolean 을 t/f 로 쓴다
        parts.append(",".join(str(v) for v in vals if v is not None and not (isinstance(v, float) and pd.isna(v))))
    return f"{len(f)}|" + (hashlib.md5("|".join(parts).encode()).hexdigest() if parts else "")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--b5", type=Path, required=True); ap.add_argument("--b5-sha", required=True); ap.add_argument("--release-id", required=True)
    ap.add_argument("--expect-rows", type=int, required=True); ap.add_argument("--manifest-out", type=Path, required=True)
    ap.add_argument("--apply", action="store_true"); ap.add_argument("--replace", action="store_true")
    ap.add_argument("--_fail-before-commit", dest="fail_before_commit", action="store_true", help=argparse.SUPPRESS)
    a = ap.parse_args(argv)
    url = os.environ.get("FACTOR_CONTEXT_DB_URL")
    if not url:
        fail("FACTOR_CONTEXT_DB_URL 을 명시해야 한다(기본값 없음)")
    if a.manifest_out.exists():
        fail(f"manifest 파일이 이미 있다: {a.manifest_out}")
    got = sha256(a.b5)
    if got != a.b5_sha:
        fail(f"B5 SHA256 불일치: {got[:12]} != {a.b5_sha[:12]}")
    conn = psycopg2.connect(url, connect_timeout=5); conn.autocommit = False
    cur = conn.cursor()
    cur.execute("select current_database(), inet_server_port(), (select system_identifier from pg_control_system())")
    db, port, sid = cur.fetchone(); print(f"[대상] db={db} port={port} system_identifier={sid}")
    cur.execute("select b5_sha256, release_id, row_count from factor_score_releases where strategy_version = %s", (STRATEGY,))
    fsr = cur.fetchone()
    cur.execute("select b5_sha256, release_id, status, row_count from valuation_versions where strategy_version = %s and status = 'ready'", (STRATEGY,))
    vvs = cur.fetchall()
    if fsr is None or len(vvs) != 1:
        fail(f"활성 릴리스 기록이 없다(점수 {fsr is not None}, 밸류에이션 ready {len(vvs)}개)")
    if not (fsr[0] == vvs[0][0] == a.b5_sha and fsr[1] == vvs[0][1] == a.release_id):
        fail(f"B5·릴리스가 활성 원장과 다르다: 원장 점수 {fsr[1]}/{fsr[0][:12]}, 밸류에이션 {vvs[0][1]}/{vvs[0][0][:12]}, 요청 {a.release_id}/{a.b5_sha[:12]}")
    if fsr[2] != a.expect_rows:
        fail(f"--expect-rows {a.expect_rows} 가 factor_score_releases.row_count {fsr[2]} 와 다르다")
    cur.execute("select stock_code, as_of_date::text, composite_rank, composite_top_pct from factor_scores where strategy_version = %s", (STRATEGY,))
    fs = pd.DataFrame(cur.fetchall(), columns=["stock_code", "as_of_date", "db_rank", "db_top_pct"])
    if len(fs) != a.expect_rows:
        fail(f"factor_scores({STRATEGY}) {len(fs)}행 != 기대 {a.expect_rows}")
    b = pd.read_parquet(a.b5, columns=["stock_code", "selection_date", "market", "wics_code", "wics_name", "composite_rank", "composite_rank_total", "composite_top_pct",
                                       "value_score_status", "growth_score_status", "composite_score_status",
                                       "value_score_component_count", "peg_status", "peg_warning_flag", *VALUE_FIELDS, *[f"{m}_status" for m in VALUE_FIELDS]])
    b["stock_code"] = b.stock_code.astype(str).str.zfill(6); b["as_of_date"] = pd.to_datetime(b.selection_date).dt.strftime("%Y-%m-%d")
    if b.duplicated(["stock_code", "as_of_date"]).any():
        fail(f"B5 키 중복 {int(b.duplicated(['stock_code', 'as_of_date']).sum())}개")
    j = fs.merge(b, on=["stock_code", "as_of_date"], how="left", indicator=True)
    if (j._merge != "both").any():
        fail(f"factor_scores 키 중 B5 에 없는 것 {int((j._merge != 'both').sum())}개")
    if not j.stock_code.str.fullmatch(r"\d{6}").all():
        fail("종목코드 형식(6자리) 위반")
    ranked = j.db_top_pct.notna()
    if (ranked != j.composite_top_pct.notna()).any():
        fail(f"순위 유무가 DB 와 B5 사이에서 다른 행 {int((ranked != j.composite_top_pct.notna()).sum())}개")
    r = j[ranked]
    pool = r.groupby(["as_of_date", "wics_code"]).stock_code.transform("size")
    errs = dict(rank=int((r.db_rank.astype(int) != r.composite_rank.astype(int)).sum()), total=int((r.composite_rank_total.astype(int) != pool).sum()),
                pct=int(((r.composite_rank / r.composite_rank_total * 100 - r.db_top_pct.astype(float)).abs() > 5.01e-5).sum()), wics_null=int(r.wics_code.isna().sum()))
    if any(errs.values()):
        fail(f"순위·모집단 정합성 실패 {errs}")
    # 0024: 가치지표 유효 개수 = 규칙(상태 ok & 값 > 0, 금융은 PBR·PER) 으로 센 수. 적격 행 전부 같아야 한다(다르면 쓰지 않는다)
    valid = {m: (r[f"{m}_status"] == "ok") & (pd.to_numeric(r[m], errors="coerce") > 0) for m in VALUE_FIELDS}
    gen = sum(valid[m].astype(int) for m in VALUE_FIELDS)
    fin = (valid["pbr"] & valid["per"]).astype(int) * 2 + (valid["pbr"] & ~valid["per"]).astype(int)
    derived = gen.where(r.wics_code != FINANCIAL_WICS, fin)
    bad_cnt = int((derived != r.value_score_component_count).sum())
    if bad_cnt:
        fail(f"가치지표 유효 개수가 규칙과 다른 적격 행 {bad_cnt}개")
    out = pd.DataFrame({"strategy_version": STRATEGY, "stock_code": j.stock_code, "as_of_date": j.as_of_date, "release_id": a.release_id,
                        "market": j.market.where(j.market.notna(), None), "wics_code": j.wics_code.where(j.wics_code.notna(), None),
                        "wics_name": j.wics_name.where(j.wics_name.notna(), None),
                        "composite_rank_total": j.composite_rank_total.where(ranked).astype("Int64"),
                        "value_score_status": j.value_score_status, "growth_score_status": j.growth_score_status, "composite_score_status": j.composite_score_status,
                        "value_score_component_count": j.value_score_component_count.astype("Int64"), "peg_status": j.peg_status.where(j.peg_status.notna(), None),
                        "peg_warning_flag": j.peg_warning_flag.astype("boolean")})
    want_md5 = content_md5_of(out)
    manifest = dict(kind="factor_score_context", schema=MANIFEST_SCHEMA, strategy_version=STRATEGY, release_id=a.release_id, b5_path=str(a.b5), b5_sha256=a.b5_sha, rows=len(out),
                    as_of_min=out.as_of_date.min(), as_of_max=out.as_of_date.max(), content_md5=want_md5, ranked_rows=int(ranked.sum()),
                    market_null=int(out.market.isna().sum()), wics_null=int(out.wics_code.isna().sum()), loader_sha256=sha256(Path(__file__)),
                    component_count_null=int(out.value_score_component_count.isna().sum()), peg_status_null=int(out.peg_status.isna().sum()),
                    peg_warning_true=int(out.peg_warning_flag.fillna(False).astype(bool).sum()))
    mbytes = json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=1).encode(); msha = hashlib.sha256(mbytes).hexdigest()
    print(f"[계획] {len(out):,}행 (순위 {int(ranked.sum()):,}, 시장 결측 {manifest['market_null']}, 업종 결측 {manifest['wics_null']}) 기준일 {manifest['as_of_min']}~{manifest['as_of_max']} md5 {want_md5}")
    cur.execute("select b5_sha256, release_id, status, manifest_sha256 from factor_score_context_releases where strategy_version = %s", (STRATEGY,))
    cur_rel = cur.fetchone(); cur.execute(CONTENT_MD5, (STRATEGY,)); cur_md5 = cur.fetchone()[0]
    if cur_rel and cur_rel[:3] == (a.b5_sha, a.release_id, "ready") and cur_rel[3] == msha and cur_md5 == want_md5:
        print("[완료] 같은 릴리스가 같은 내용으로 이미 적재돼 있다(변경 없음)"); conn.rollback(); return 0
    if cur_rel and (cur_rel[0], cur_rel[1]) != (a.b5_sha, a.release_id) and not a.replace:
        fail(f"대장에 다른 릴리스가 있다({cur_rel[1]}/{cur_rel[0][:12]}). 교체하려면 --replace")
    if not a.apply:
        print("[DRY-RUN] 적재 가능. --apply 없이는 쓰지 않음"); conn.rollback(); return 0
    try:
        cur.execute("SET LOCAL lock_timeout = '10s'")
        cur.execute("LOCK TABLE factor_score_context, factor_score_context_releases IN SHARE ROW EXCLUSIVE MODE")
        cur.execute("delete from factor_score_context where strategy_version = %s", (STRATEGY,))
        buf = io.StringIO(); out[COLS].to_csv(buf, index=False, header=False, na_rep="\\N"); buf.seek(0)
        cur.copy_expert(f"copy factor_score_context ({', '.join(COLS)}) from stdin with (format csv, null '\\N')", buf)
        cur.execute("insert into factor_score_context_releases (strategy_version, b5_sha256, release_id, row_count, as_of_min, as_of_max, manifest_sha256, status) "
                    "values (%s,%s,%s,%s,%s,%s,%s,'ready') on conflict (strategy_version) do update set b5_sha256=excluded.b5_sha256, release_id=excluded.release_id, "
                    "row_count=excluded.row_count, as_of_min=excluded.as_of_min, as_of_max=excluded.as_of_max, manifest_sha256=excluded.manifest_sha256, status='ready', loaded_at=now()",
                    (STRATEGY, a.b5_sha, a.release_id, len(out), manifest["as_of_min"], manifest["as_of_max"], msha))
        cur.execute(CONTENT_MD5, (STRATEGY,)); got_md5 = cur.fetchone()[0]
        if got_md5 != want_md5:
            raise RuntimeError(f"적재 후 내용 md5 불일치 {got_md5} != {want_md5}")
        cur.execute("select count(*) from factor_scores f left join factor_score_context c using (strategy_version, stock_code, as_of_date) where f.strategy_version = %s and c.stock_code is null", (STRATEGY,))
        if cur.fetchone()[0]:
            raise RuntimeError("factor_scores 와 키가 1:1 이 아니다")
        if a.fail_before_commit:
            raise RuntimeError("시험용 실패 주입(COMMIT 직전)")
        conn.commit()
    except Exception as e:  # noqa: BLE001
        conn.rollback(); print(f"[실패] {type(e).__name__}: {str(e)[:200]} (ROLLBACK, 부분 반영 없음)"); return 1
    a.manifest_out.write_bytes(mbytes); print(f"[완료] loaded {len(out):,}행, manifest {a.manifest_out} sha256 {msha}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
