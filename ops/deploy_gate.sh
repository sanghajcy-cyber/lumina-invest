#!/bin/bash
# 운영 배포 시간 게이트 v1 (O1-C). 기존 P1 ao_cutover.sh / F1 f1_deploy.sh 의 게이트는 고치지 않고, 이후 배포 도구가 이것을 쓴다.
# 판정은 호스트 venv 가 아니라 **검증 이미지 안의 표준 라이브러리 모듈**(app.lib.krx_calendar)로 한다.
#
# 사용: ops/deploy_gate.sh --image <이미지 참조> --expect-id sha256:<ID> [--extra-env-file <파일>] [--record <JSON 경로>]
#   --extra-env-file: KRX_EXTRA_HOLIDAYS 를 읽을 env 파일(값만 읽고 출력하지 않는다). 배포 판정에서는 미확인 휴장일로 본다
# 종료 코드: 0 허용 / 15 차단(거래일 장중) / 16 차단(시각·시간대 신뢰 불가) / 17 차단(이미지 불일치) / 18 차단(판정 실패 + 장중 또는 시각 불명)
# 정책(완화 금지): 판정 실패·자료 누락 → 거래일 간주. 시각·시간대를 신뢰할 수 없으면 차단. 거래일 KST 08:00 ≤ t < 15:45 차단.
# 시험 전용: --test-now <ISO>, --test-ntp yes|no, --test-tz <이름>, --test-break-module (기록에 test_mode=true 를 남긴다)
set -uo pipefail
IMG=""; EXP=""; EXTRA_FILE=""; REC=""; T_NOW=""; T_NTP=""; T_TZ=""; T_BREAK=0
while [ $# -gt 0 ]; do case "$1" in
  --image) IMG=$2; shift 2;; --expect-id) EXP=$2; shift 2;; --extra-env-file) EXTRA_FILE=$2; shift 2;; --record) REC=$2; shift 2;;
  --test-now) T_NOW=$2; shift 2;; --test-ntp) T_NTP=$2; shift 2;; --test-tz) T_TZ=$2; shift 2;; --test-break-module) T_BREAK=1; shift;;
  *) echo "알 수 없는 인자: $1" >&2; exit 64;; esac; done
[ -n "$IMG" ] && [ -n "$EXP" ] || { echo "사용: deploy_gate.sh --image <참조> --expect-id sha256:<ID>" >&2; exit 64; }
TEST=$([ -n "$T_NOW$T_NTP$T_TZ" ] || [ $T_BREAK = 1 ] && echo true || echo false)
emit(){ # $1 종료코드 $2 결정 JSON(없으면 {}) $3 사유
  local j; j=$(python3 -c 'import json,sys; d=json.loads(sys.argv[1] or "{}"); d.update(gate="ops/deploy_gate.sh v1", gate_exit=int(sys.argv[2]), gate_reason=sys.argv[3], gate_allowed=(sys.argv[2]=="0"), image=sys.argv[4], image_id_expected=sys.argv[5], image_id_actual=sys.argv[6], host_now=sys.argv[7], host_tz=sys.argv[8], host_ntp=sys.argv[9], test_mode=(sys.argv[10]=="true")); print(json.dumps(d, ensure_ascii=False))' \
      "${2:-}" "$1" "$3" "$IMG" "$EXP" "${ACT:-}" "${NOW:-}" "${TZN:-}" "${NTP:-}" "$TEST")
  echo "$j"; [ -n "$REC" ] && echo "$j" > "$REC"; exit $1; }
# 1) 이미지
ACT=$(docker image inspect "$IMG" --format '{{.Id}}' 2>/dev/null || true)
[ "$ACT" = "$EXP" ] || emit 17 "" "이미지 ID 불일치 또는 없음(판정 환경을 신뢰할 수 없음)"
# 2) 시각·시간대
NTP=${T_NTP:-$(timedatectl show -p NTPSynchronized --value 2>/dev/null || echo unknown)}
TZN=${T_TZ:-$(timedatectl show -p Timezone --value 2>/dev/null || echo unknown)}
NOW=${T_NOW:-$(date --iso-8601=seconds 2>/dev/null || true)}
[ "$NTP" = yes ] || emit 16 "" "시계 동기화 확인 불가(NTPSynchronized=$NTP)"
[ "$TZN" = Asia/Seoul ] || emit 16 "" "호스트 시간대가 Asia/Seoul 이 아님($TZN): 시각 해석을 신뢰할 수 없음"
[[ "$NOW" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:]{8}[+-][0-9]{2}:[0-9]{2}$ ]] || emit 16 "" "현재 시각을 확인할 수 없음($NOW)"
# 3) 추가 휴장일(값은 출력하지 않음)
EXTRA=""; if [ -n "$EXTRA_FILE" ]; then EXTRA=$(grep -m1 '^KRX_EXTRA_HOLIDAYS=' "$EXTRA_FILE" 2>/dev/null | cut -d= -f2- | tr -d '"'"'"' ' || true); fi
# 4) 검증 이미지 안에서 판정(네트워크 없음, KST 명시)
MOD=app.lib.krx_calendar; [ $T_BREAK = 1 ] && MOD=app.lib.krx_calendar_broken
OUT=$(docker run --rm --network none -e TZ=Asia/Seoul --entrypoint python "$EXP" -m $MOD decide --now "$NOW" --extra "$EXTRA" 2>/dev/null); RC=$?
ALLOWED=$(python3 -c 'import json,sys; d=json.loads(sys.argv[1]); print({True:"yes",False:"no"}[d["allowed"]] if d.get("trading_day_for_deploy") is not None else "fail")' "$OUT" 2>/dev/null || echo fail)
if [ $RC != 0 ] || [ "$ALLOWED" = fail ]; then
  # 판정 실패 → 거래일 간주. 호스트 KST 시각으로 차단 시간만 판단(시각은 위에서 검증됨)
  HM=$(TZ=Asia/Seoul date -d "$NOW" +%H%M 2>/dev/null || echo 0900)
  if [ "$HM" -ge 0800 ] && [ "$HM" -lt 1545 ]; then emit 18 "${OUT:-}" "판정 실패(rc=$RC) → 거래일 간주, KST $HM 차단 시간"; fi
  emit 0 "${OUT:-}" "판정 실패(rc=$RC) → 거래일 간주, KST $HM 차단 시간 밖이라 허용"
fi
[ "$ALLOWED" = yes ] && emit 0 "$OUT" "허용" || emit 15 "$OUT" "차단"
