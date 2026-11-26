# 운영 Compose 실행 구조 (O1-C)

- 개발: `docker-compose.yml`(서비스 app·worker·beat·ingest 에 `build: .`). 개발·격리에서만 빌드한다.
- 운영: 위 파일 + 운영 `docker-compose.override.yml`(추적 밖, 127.0.0.1 포트) + **`compose.prod.yml`**(이 저장소).
  `compose.prod.yml` 은 서비스별 이미지를 로컬 이미지 ID(= RepoDigest) 로 고정하고 `build` 를 제거(`!reset null`)하며 모든 서비스의 `pull_policy: never` 를 지정한다.
- 운영 `.env`(비밀·F1 플래그)는 운영 디렉터리(`~/github/lumina-invest/.env`)에만 있다. 저장소 파일로 덮지 않는다.

## 운영 명령(서비스 하나씩, 빌드·pull 없음)

```
P=~/github/lumina-invest; R=<o1-integration 저장소>
docker image inspect <compose.prod.yml 의 해당 image 참조> >/dev/null || exit 1     # 참조 존재 사전 확인
docker compose -p lumina-invest --project-directory $P -f $P/docker-compose.yml -f $P/docker-compose.override.yml -f $R/compose.prod.yml \
  up -d --no-deps --no-build <서비스>
docker inspect <컨테이너> --format '{{.Image}}'                                     # compose.prod.yml 의 ID 와 같아야 한다
```

금지(두 Git 갈래 통합과 운영 전환·재생성 검증이 끝나고 별도 결정이 있을 때까지): `docker compose build`, `up --build`, `pull`, 서비스 이름 없는 `up -d`.

## O1-C 실측(장난감 프로젝트·읽기 전용 렌더링)

| 사항 | 결과 |
|---|---|
| `build: !reset null`(Compose v5.5.1) | 최종 렌더링에서 build 제거됨 |
| 레지스트리 없는 로컬 이미지의 `repo@sha256:<ID>` 참조 + `pull_policy: never` | 기동됨 |
| 같은 설정으로 다시 `up` | 재생성 없음 |
| image 참조 문자열만 바뀜(같은 ID, digest↔태그) | **재생성됨** |
| `pull_policy` 만 추가 | 재생성 없음 |
| 없는 digest 참조로 `up` | 실패(rc 1), 기존 컨테이너는 **그대로 남음**, pull 시도 없음 |
| `docker restart` | 같은 컨테이너·같은 이미지 |

## 현재 운영에 대한 렌더링 결과(쓰기 없음)

- 덧씌움을 적용하면 app·worker·trading worker·beat·ingest 가 재생성 대상(image 참조 변경). 외부 서비스는 재생성 없음.
- **덧씌움이 없어도** 지금 `up -d`(서비스 이름 없이) 를 하면 worker·trading worker·beat·ingest 가 재생성된다(현재 컨테이너 config-hash 와 다름. 이 서비스들이 읽는 `.env` 가 2026-11-26 F1 배포 때 바뀐 것으로 보임). → 서비스 이름 없는 `up` 금지 이유.
- 따라서 worker·beat 에 덧씌움을 처음 적용(= 재생성)하는 일은 장외·주문 0·손절 감시 시간 밖 창에서 서비스별로, 별도 승인 후에만 한다. app 은 O1-E 운영 전환 때 함께 적용한다.

## 복구

- app: `compose.prod.yml` 의 app ID 를 이전 값(예: F1 `4f7fab47…`, 그 이전 `760eb2f0…`, 태그 `pre-f1-760eb2f0`) 으로 되돌리고 같은 명령으로 재생성.
- 덧씌움 자체를 빼려면: 기존 방식(`-f docker-compose.yml -f docker-compose.override.yml up -d --no-deps --no-build app`). 이미지는 `lumina-invest-app:latest` 태그를 따른다.
