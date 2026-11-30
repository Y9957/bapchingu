# 밥친구

경성대학교 복학생을 위한 공강 기반 식사 친구 매칭 서비스.
v4.4까지는 HTML 한 파일과 브라우저 localStorage로 동작하는 프로토타입이었고,
지금은 PostgreSQL + FastAPI 백엔드로 옮기는 중이다.

## 진행 단계

- [x] **1단계: DB 스키마와 시드 데이터**
- [x] **2단계: 읽기 API (`GET /api/posts`, `GET /api/restaurants`)와 프론트엔드 연동**
- [ ] 3단계: 쓰기 API (참여, 예약금, 확정, 완료, 평가)
- [ ] 4단계: 이벤트 로깅
- [ ] 5단계: 맛집 수집 파이프라인 자동화
- [ ] 6단계: 사용자 테스트와 퍼널 분석

## 폴더 구조

```
api/main.py                    읽기 API (FastAPI). 프론트엔드도 같은 서버에서 제공
frontend/index.html            앱 화면. 모집글·맛집을 API에서 받는다
frontend/adapter.js            API 응답 -> 화면용 객체 변환 (순수 함수, Node로 테스트)
db/schema.sql                  테이블 정의 (13개 테이블 + 조회용 뷰)
db/check.sql                   적재 후 확인 쿼리
scripts/extract_seed.py        프로토타입 HTML -> seed/*.csv 추출
scripts/load_seed.py           seed/*.csv -> PostgreSQL 적재
seed/posts.csv                 데모 모집글 80개
seed/restaurants.csv           경성대 주변 맛집 43곳
seed/source/prototype_v4.4.html  시드의 원본인 v4.4 프로토타입 (보관용)
tests/                         API 테스트 (pytest, 실제 PostgreSQL 사용)
tests/frontend/                adapter.js 테스트 (node --test)
docker-compose.yml             로컬 PostgreSQL 16
```

## 실행 방법

[Docker Desktop](https://www.docker.com/products/docker-desktop/), Python 3.10 이상이 필요하다.
테스트까지 돌리려면 Node.js 18 이상도 필요하다. 아래 명령은 Windows PowerShell 기준이다.

```powershell
# 1. DB 띄우기
docker compose up -d

# 2. 파이썬 패키지 설치
python -m venv .venv
.venv\Scripts\activate             # macOS/Linux: source .venv/bin/activate
pip install -r requirements-dev.txt

# 3. 테이블 만들기 (db/ 폴더가 컨테이너의 /db 로 연결돼 있다)
docker compose exec -T db psql -U bap -d bapchingu -f /db/schema.sql

# 4. 시드 데이터 적재 (오늘 날짜 기준으로 약속 시각이 계산됨)
python scripts/load_seed.py

# 5. API 서버 실행
uvicorn api.main:app --reload
```

- 앱: <http://localhost:8000>
- API 문서(자동 생성): <http://localhost:8000/docs>

DB 접속 주소는 `DATABASE_URL` 환경 변수로 바꿀 수 있다 (`.env.example` 참고, 기본값은 docker-compose의 개발용 계정).

`index.html`을 파일로 직접 열면 API를 부를 수 없어 오류 화면이 나온다. 반드시 서버 주소로 연다.

## API

| 메서드 | 경로 | 설명 |
| --- | --- | --- |
| GET | `/api/health` | DB 연결 확인. DB가 없으면 503 |
| GET | `/api/posts` | 모집글 목록. 기본은 지금 이후의 `open`·`full` 글을 약속 시각 순으로 |
| GET | `/api/posts/{id}` | 모집글 하나. 없으면 404 |
| GET | `/api/restaurants` | 맛집 목록 |

`/api/posts` 쿼리: `status`(open/full/closed/cancelled), `upcoming`(기본 true), `limit`(1~200, 기본 100), `offset`

`/api/restaurants` 쿼리: `area`, `category`, `max_price`(1인 가격이 확인된 곳 중 이 금액 이하)

```json
// GET /api/posts?limit=1  (2026-11-30 14시대에 실제로 받은 응답)
[{
  "id": 10, "title": "오늘 17시 혼자 말고 햄버거!",
  "description": "게임 좋아하는 분이면 더 좋고 아니어도 환영!",
  "place": "대연역 근처", "restaurant": null,
  "meet_at": "2026-11-30T17:00:00+09:00",
  "capacity": 3, "joined": 1, "match_type": "group", "status": "open",
  "topics": ["햄버거", "게임"],
  "host": {"id": "72ca5081-…", "nickname": "재현", "emoji": "🧑🏽",
           "department": "소프트웨어학과", "grade": 2, "bapkg": 64}
}]
```

응답 모델에 이메일 같은 개인정보 필드가 없으므로, DB에 값이 생겨도 응답에 섞이지 않는다.

## 테스트

```powershell
pytest                      # 32개: API 26개 + DB 제약·적재 멱등성 6개. 실제 PostgreSQL에 bapchingu_test DB를 새로 만들어 사용
node --test "tests/frontend/*.test.mjs" # adapter.js 10개
```

pytest는 docker compose의 DB 컨테이너에 별도 DB(`bapchingu_test`)를 만들어 쓰므로 개발용 DB는 건드리지 않는다.
테스트 데이터의 기준일을 '내일'로 잡아서, 실행하는 시각과 상관없이 결과가 같다.
GitHub Actions(`.github/workflows/test.yml`)에서도 같은 테스트를 PostgreSQL 서비스 컨테이너로 돌린다.

## 데이터 흐름

```
seed/source/prototype_v4.4.html --(extract_seed.py)--> seed/*.csv --(load_seed.py)--> PostgreSQL
                                                                                          |
                                     frontend/index.html <--(GET /api/*)-- api/main.py <--+
```

추출과 적재를 분리했다. HTML 구조가 바뀌어도 적재 스크립트는 CSV만 보면 되고,
중간 CSV를 스프레드시트로 열어 데이터 품질을 직접 확인할 수 있다.
데모 데이터를 바꿀 때는 `python scripts/extract_seed.py seed/source/prototype_v4.4.html`로 CSV를 다시 만든다.

## 설계 결정

### 1단계: 스키마

프로토타입 코드를 분석해서 찾은 문제와, 스키마에서 해결한 방법.

| 프로토타입의 문제 | 스키마에서의 해결 |
| --- | --- |
| 사람을 `이름 · 학과` 문자열로 구분해 동명이인(승민, 시온)이 섞임 | `users.id` UUID 기본키 |
| 밥kg 평가가 모집글 단위라 그룹 식사에서 호스트만 평가됨 | `ratings (post_id, rater_id, ratee_id)` 복합 기본키 |
| 참여 인원 숫자와 참여 목록이 따로 저장돼 어긋날 수 있음 | 인원은 저장하지 않고 `participants` 행 수로 계산 (`post_summary` 뷰) |
| 날짜가 `'오늘'`, `'내일'` 문자열이라 하루 지나도 그대로 | `meet_at TIMESTAMPTZ` 절대 시각 |
| 예약금, 확정, 식사 완료가 각각 다른 객체 | `appointments.status` 상태 하나로 관리 |
| 가격 모르는 식당과 0원 식당이 구분 안 됨 | `price_krw`는 NULL 허용 + `CHECK (price_krw > 0)` |

"한 번만" 규칙(중복 참여, 중복 평가, 중복 투표, 자기 자신 차단)은 앱 코드가 아니라
DB 제약으로 강제한다. 프론트나 API에 버그가 있어도 잘못된 데이터는 들어가지 않는다.
(`tests/test_constraints.py`에서 실제로 거부되는지 확인한다)

### 2단계: API와 프론트엔드 연동

| 문제 | 해결 |
| --- | --- |
| 공강 일치를 `'오늘'=화요일, '내일'=수요일`로 고정 계산 (수업 시연일 기준) | 약속의 실제 시각(`meet_at`)에서 KST 요일·시를 구해 시간표와 비교 |
| 1단계에서 `budgetEligible`(1인 가격인지)을 옮기지 않아, '삼겹살 100g 10,000원'이 1만원 이하 예산에 잡힐 수 있음 | `restaurants.price_per_person` 컬럼 추가. 예산 필터는 이 값이 true인 곳만 |
| QR 이미지 95KB가 프로토타입 id(BAP-1…) 기준으로 미리 만들어져 있어, DB id와 어긋남 | 초대코드로 QR을 화면에서 생성 (qrcode-generator, SRI 해시로 고정) |
| 데모 데이터 60KB가 HTML에 하드코딩 | API에서 받는다. 원본은 `seed/source/`에 보관 |
| Google Sheets 수집 주소가 코드에 박혀 있어 공개 저장소에 올리면 누구나 쓸 수 있음 | 코드에서 제거. 필요하면 앱의 설정 화면에서 기기별로 입력 |
| 서버가 없거나 DB가 꺼지면 원인을 알 수 없음 | 로딩 화면, 오류 화면(원인과 해결 방법), 다시 시도 버튼 |

변환 로직(`frontend/adapter.js`)은 화면 코드와 분리한 순수 함수라, 브라우저 없이 Node로 테스트한다.
시각 계산은 브라우저 시간대와 상관없이 항상 KST 기준이다.

**DB 재시작 복구**: DB 컨테이너를 내렸다 올리는 실험을 해 보니, 처음 구현에서는 DB가 돌아온 뒤에도
약 100초 동안 503이 났다. DB가 꺼진 동안 시작된 연결 시도가 응답 없이 매달려 있었기 때문이다.
연결 풀에 `connect_timeout=5`와 연결 검사(`check`)를 넣은 뒤에는 2초 안에 복구되는 것을 확인했다.
DB가 꺼져 있는 동안 API는 5초 안에 503을 돌려준다. (이 실험은 Docker를 직접 조작해야 해서 자동 테스트에는 넣지 않았다)

### 아직 하지 않은 것 (3단계 범위)

쓰기 API가 없어서, 참여·모집글 작성·채팅·평가·투표는 지금도 **이 브라우저에만** 저장된다.

- 참여한 글은 화면에서만 인원 +1로 보인다. 서버의 인원은 바뀌지 않는다.
- 내가 만든 모집글은 음수 id로 이 기기에만 있다 (서버 id와 겹치지 않게).
- 시드를 다시 적재하면 데모 모집글 id가 새로 매겨져, 이전에 참여한 기록은 화면에서 사라진다.
- 맛집 투표 수는 프로토타입의 숫자를 옮기지 않았으므로 0표부터 시작한다.
- 학교 인증은 프로토타입과 같은 화면 시연용이다.

## 사용자 테스트 (프로토타입 v3.3~3.4)

2026년 11월, 프로토타입 앱 안의 설문 양식으로 받은 응답을 정리했다.
원본 응답은 공개하지 않고, 아래 집계와 주제 분류만 싣는다. (응답에 이름·학번 같은 개인정보는 받지 않았다)

### 응답 현황

| 항목 | 결과 |
| --- | --- |
| 전체 응답 | 13건 (v3.3 1건, v3.4 12건) |
| 실제 테스트 세션 응답 | 9건 (11월 10일 한 차례 세션) |
| 제외한 응답 | 4건. 양식 시험으로 보이는 응답 ("11", 빈칸 등) |
| 사용 편의성 (1~5) | 13명 모두 5점 |
| 실제 사용 의향 | 12명 "사용하고 싶다", 1명 "상황에 따라" |

**해석할 때 주의할 점**
- 표본이 작고, 응답자가 같은 수업의 학생들이라 호의적으로 답했을 가능성이 크다.
- 편의성 점수가 전부 5점이라 점수로는 차이를 알 수 없다. 그래서 점수보다 **자유 의견**을 근거로 삼았다.
- 응답은 v3.x 기준이다. 현재 프로토타입(v4.4)에는 그 뒤에 추가된 기능(차단, 밥kg 안내 등)이 있다.

### 자유 의견 분류

좋았던 점 (복수 주제 가능)

| 주제 | 건수 |
| --- | --- |
| 공강 시간에 맞춰 밥약속을 추천·매칭 | 2 |
| 시간과 메뉴를 직접 정해 약속을 잡음 | 1 |
| 맛집 정보와 연결 | 2 |
| 밥kg(매너 점수) 표현, 평가로 불편한 사람을 피할 수 있음 | 2 |
| 처음 써도 간편함 | 1 |

개선 의견 (내용이 있는 5건)

| 주제 | 건수 | 요지 |
| --- | --- | --- |
| 평가 제도(밥kg)가 이해·사용하기 어려움 | 3 | 단지 안 맞았을 뿐인 상대를 평가하기 부담스럽다 · 비유의 원래 서비스를 모르면 이해가 어렵다 · 이름 때문에 식사량으로 오해할 수 있다 |
| 신뢰와 안전 | 2 | 본인 인증이 있으면 좋겠다 · 불편한 상대를 차단하고 싶다 |

### 3단계에 반영할 내용

응답자가 신경 쓴 것은 예약금이 아니라 **평가와 안전**이었다. 그래서 3단계 쓰기 API는 다음 순서로 만든다.

1. **참여**: 동시에 신청해도 정원을 넘지 않게 DB에서 처리 (서비스의 핵심 동작)
2. **차단을 서버에 저장**: 차단한 상대의 글이 목록에서 빠지게 (지금은 이 기기에만 저장)
3. **사람 단위 평가**: 낮은 평가는 바로 반영하지 않고 '검토 대기'로 둔다.
   스키마의 `ratings.status`(`pending_review`)가 이미 이 흐름을 갖고 있다.
4. 예약금·확정은 그 다음으로 미룬다.

밥kg 이름과 설명을 바꿀지는 화면(UX) 문제라 이 저장소의 백엔드 작업과 따로 다룬다.
2단계에서 고친 맛집 가격 문제는 코드를 검토하다 찾은 것이며, 이 설문에서 나온 의견은 아니다.

## 적재 스크립트

- **멱등성**: 여러 번 실행해도 결과가 같다. 데모 데이터(`is_demo = true`)는 지우고 다시 넣고,
  맛집은 원본 id(`source_key`) 기준으로 upsert 한다.
- **트랜잭션**: 전체가 하나의 트랜잭션이라 중간에 실패하면 아무것도 바뀌지 않는다.
- **상대 날짜 변환**: `'오늘'`, `'내일'`, `'목요일'`을 `--base-date` 기준 절대 시각(KST)으로 바꾼다.
  언제 적재해도 데모 모집글이 앞으로의 약속으로 보인다.
  단, API는 지난 약속을 숨기므로 오후에 적재하면 그날 점심 글은 목록에 나오지 않는다.
  시연할 때 전부 보이게 하려면 `python scripts/load_seed.py --base-date 2026-12-01`처럼 다음 날을 기준으로 적재한다.

## 시드 데이터 현황

- 모집글 80개 (정원 2명 22개, 3명 21개, 4명 37개)
- 맛집 43곳: 경성대 주변 20곳, 경성대·부경대역 23곳. 가격 확인 39곳, 미확인 4곳.
  가격 확인 39곳 중 9곳은 100g·2인 세트 등이라 1인 예산 비교에서 제외
- 데모 사용자 89명: 호스트 80명, 테스트용 '새내기 복학생' 1명, 데모 참여자 8명
- 맛집 투표 수는 사용자별 기록이 없어 옮기지 않았다

## 검증

`db/check.sql`로 확인한 결과:

- 정원을 넘은 모집글 0건
- 공강 매칭 쿼리: 테스트 사용자(월 12시, 화 13시, 수 12시 공강)에게 화요일 13시대 모집글이 일치로 먼저 정렬됨
- 앱의 '공강 일치' 필터가 같은 결과를 보여주는 것을 브라우저에서 확인함 (2026-11-30 기준 6건)
