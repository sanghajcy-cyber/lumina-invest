# Python 의존성 lock (O1-C)

| 파일 | 역할 |
|---|---|
| `requirements.txt` | 의도(직접 의존성 33개, `>=`). 개발자가 읽는 목록. 설치에 직접 쓰지 않는다 |
| `requirements-prod.in` | 직접 의존성 33개를 **운영 판 `==`** 로 고정(extras 포함). lock 의 입력 |
| `requirements.lock` | 운영 전체 130개(직접 33 + 간접 97) `==` + PyPI 휠 SHA256. 이미지 설치의 유일한 원천 |
| `requirements-dev.lock` | 시험 전용(pytest 9.2.0, iniconfig, pluggy, Pygments). 운영 이미지에 들어가지 않는다 |

- 기준: 2026-11-26 운영 앱 이미지 `sha256:4f7fab47…`(F1)의 실제 설치 판. 판 차이 0.
- 지원 플랫폼: linux/amd64, CPython 3.12(현행 3.12.16). 휠만 사용(sdist 0). 기반 이미지의 pip 25.0.1 을 쓴다(setuptools·wheel 없음).
- 원래 운영 이미지가 설치한 휠 파일의 해시는 남아 있지 않다(UNKNOWN). 대신 새 휠로 설치한 131개 배포의 설치 파일(RECORD 경로·해시)이 운영 이미지와 **모두 같음**을 확인했다(O1-C 보고서).

## 설치(이미지 빌드 안)

```
pip install --no-index --find-links <wheelhouse> --require-hashes --no-deps --only-binary=:all: -r requirements.lock && pip check
```

## 휠 확보(재확보)

격리 컨테이너(고정 기반 이미지) 안에서:

```
pip download --no-deps --only-binary=:all: -d <wheelhouse> -r <(sed -n 's/ \\$//p' requirements.lock | grep '==')
```

받은 뒤 `requirements.lock` 의 해시와 대조한다(`pip install --require-hashes` 가 자동 검증). 휠 폴더는 Git 에 넣지 않는다(약 166MB).

## 갱신 절차(판 변경은 승인 사항)

1. `requirements-prod.in` 만 고친다(수동으로 lock 을 고치지 않는다).
2. 고정 기반 이미지 컨테이너에서 새 판 휠을 받고, lock 을 다시 만든다(이름==판 + SHA256).
3. 닫힘 검사: `pip install --dry-run --ignore-installed --no-index --find-links <wheelhouse> -r requirements-prod.in --report r.json` 의 선택 집합 = lock 집합.
4. 빈 기반에서 lock 설치 + `pip check` + 앱 import.
5. 운영 판과의 차이 목록을 만들고 승인받는다. 보안 사유 판 변경도 별도 승인.
6. 이미지 재빌드 → 회귀(O1-D 기준).
