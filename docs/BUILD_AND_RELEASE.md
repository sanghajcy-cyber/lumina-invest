# 이미지 빌드와 출처 (O1-C)

## 빌드(격리, 운영 Compose 와 무관)

```
git -C <worktree> archive --format=tar <commit> | tar -x -C <ctx>          # 추적 파일만(.env 없음)
docker build --target runtime --build-context wheelhouse=<휠 폴더> \
  --build-arg GIT_COMMIT=<commit> -t lumina-invest-app:o1-build-<x>-<commit> <ctx>
```

- **운영 Compose 에서 `docker compose build` 하지 않는다.** 운영 실행은 `compose.prod.yml`(이미지 ID 고정) 을 쓴다.
- 시험 이미지: `--target test --build-context wheelhouse_dev=<시험 휠 폴더>`.

## 고정 요소

| 요소 | 값 |
|---|---|
| 기반 | `python:3.12.16-slim-trixie@sha256:191083cdf6c7bda8c76158983163ead5d5cf7b77cf3033e805bb0f5296f51b4b`(index). linux/amd64 manifest `sha256:4a68d3169325c47e1bafbb86425220f03fbdff6f079a419e8d39407183288217`. docker-library 리비전 `3d7e9559…`, 2026-11-24 |
| apt | `snapshot.debian.org` 20261123T000000Z(기반 이미지 Debian 스냅숏과 같은 시점). 서명 검증 유지, `Check-Valid-Until: no` 만 사용 |
| Python | `requirements.lock`(해시) + 사전 확보 휠 |
| RDS CA | `docker/certs/rds-global-bundle.pem` |

## Amazon RDS CA bundle

- 공식 출처: `https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem`(AWS RDS 문서 "Using SSL/TLS to encrypt a connection to a DB instance"의 global bundle)
- 확보: 2026-11-26T13:51:07Z, HTTPS(TLS 검증 유지)
- SHA256 `90a6f1a7978a1b1b096dca6c57511ca48d3b8cf052f8e704baf358f34ea2f21b`, 174,560 bytes, 인증서 114개
- 유효기간: 가장 이른 시작 2021-05-18, 가장 이른 만료 2061-05-18, 가장 늦은 만료 2126-09-02
- 기존 운영 이미지(4f7fab47·760eb2f0)의 번들과 바이트 동일
- **갱신 절차**:
  1. 공식 출처에서 HTTPS 로 받는다(검증 끄지 않음).
  2. SHA256·인증서 수·유효기간을 기록하고 기존 파일과의 차이(추가·삭제 인증서)를 확인한다.
  3. `docker/certs/` 파일과 `.sha256`, Dockerfile 의 해시를 함께 바꾼다.
  4. 이미지 재빌드 → 회귀 → 승인.

## 재현성 등급

- 보장: 같은 커밋·기반 digest·apt 스냅숏·lock → 같은 pip/dpkg 목록·판, 같은 코드 지문, 같은 RDS 지문, 같은 실행 설정.
- 보장하지 않음: 이미지 ID 바이트 동일(빌드 시각 등).
