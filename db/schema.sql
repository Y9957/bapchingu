-- 밥친구 서비스 DB 스키마 (PostgreSQL 16)
-- 외래키가 가리키는 테이블이 먼저 만들어지도록 순서를 맞췄다.
-- 다시 실행해도 되도록 맨 위에서 전부 지운다. (개발용)
-- 실제 사용자가 한 명이라도 있으면 멈춘다. 개발 DB를 일부러 지우고 다시 만들려면:
--   psql ... -c "SET bap.allow_reset = 'on'" -f db/schema.sql
-- 트랜잭션으로 묶어서, psql이 오류 뒤에 다음 문장을 계속 보내도 아무것도 지워지지 않는다.
BEGIN;
DO $$
DECLARE
  has_people BOOLEAN := false;
BEGIN
  IF to_regclass('public.users') IS NOT NULL THEN
    EXECUTE 'SELECT EXISTS (SELECT 1 FROM public.users WHERE NOT is_demo)' INTO has_people;
  END IF;
  IF has_people AND coalesce(current_setting('bap.allow_reset', true), '') <> 'on' THEN
    RAISE EXCEPTION '실제 사용자가 있는 DB입니다. 지우지 않고 멈춥니다';
  END IF;
END $$;

DROP TABLE IF EXISTS demo_state, restaurant_reports, collection_runs, events, feedback, restaurant_votes, saved_friends, reports, blocks,
  ratings, messages, deposits, appointments, participants, posts, free_slots, restaurants, sessions, users CASCADE;
DROP FUNCTION IF EXISTS enforce_capacity() CASCADE;

CREATE EXTENSION IF NOT EXISTS pgcrypto;  -- gen_random_uuid()

-- 1. 사람 ---------------------------------------------------------------
-- 현재 앱은 '이름 · 학과' 문자열로 사람을 구분해서 동명이인이 섞인다.
-- UUID 기본키로 바꿔 차단·평가·신고가 정확한 사람에게 걸리게 한다.
CREATE TABLE users (
  id           UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  email        TEXT UNIQUE,                 -- 학교 이메일 (데모 사용자는 NULL)
  nickname     TEXT NOT NULL,
  -- 인증 전에는 본인이 고른 값, 인증하면 구글 계정의 학교로 바뀌고 고정된다 (NULL: 고르지 않음)
  school       TEXT CHECK (school IN ('경성대', '부경대')),
  emoji        TEXT,
  department   TEXT,
  grade        SMALLINT CHECK (grade BETWEEN 1 AND 6),
  bapkg        SMALLINT NOT NULL DEFAULT 50 CHECK (bapkg BETWEEN 0 AND 100),
  is_demo      BOOLEAN NOT NULL DEFAULT false,
  verified_at  TIMESTAMPTZ,                 -- NULL이면 학교 인증 전
  verified_hash TEXT UNIQUE,                -- 학교 구글 계정 번호의 해시 (한 계정이 한 사람만 인증)
  created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 게스트 세션 (3단계). 학교 인증을 붙이기 전까지 브라우저마다 익명 계정을 하나 만들고
-- 토큰으로 구분한다. 토큰 원문은 저장하지 않고 SHA-256 해시만 저장한다.
CREATE TABLE sessions (
  token_hash  TEXT PRIMARY KEY,
  user_id     UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE free_slots (
  user_id  UUID REFERENCES users(id) ON DELETE CASCADE,
  weekday  SMALLINT CHECK (weekday BETWEEN 1 AND 5),  -- ISO 요일, 1 = 월
  hour     SMALLINT CHECK (hour BETWEEN 11 AND 15),
  PRIMARY KEY (user_id, weekday, hour)
);

-- 2. 맛집 ---------------------------------------------------------------
CREATE TABLE restaurants (
  id              BIGSERIAL PRIMARY KEY,
  source_key      TEXT UNIQUE,               -- 원본 데이터의 id (예: real-1). 재적재 시 기준
  name            TEXT NOT NULL,
  area            TEXT NOT NULL,
  category        TEXT NOT NULL,
  menu            TEXT,
  price_krw       INTEGER CHECK (price_krw > 0),  -- 확인 못 하면 NULL (0이 아님)
  price_verified  BOOLEAN NOT NULL DEFAULT false,
  -- 가격이 1인 한 끼 기준인가. '삼겹살 100g', '2인 세트' 가격은 false라서 예산 필터에서 빠진다.
  price_per_person BOOLEAN NOT NULL DEFAULT false,
  source_url      TEXT,
  -- suggested: 수집 파이프라인이 찾았지만 사람이 아직 검토하지 않음 (앱에 보이지 않는다)
  -- rejected: 검토에서 뺀 곳. 다음 수집에서 다시 후보로 올라오지 않는다
  status          TEXT NOT NULL DEFAULT 'active'
                  CHECK (status IN ('active', 'suggested', 'rejected', 'closed')),
  collected_at    TIMESTAMPTZ,
  -- 5단계: 카카오 로컬 API로 수집·연결한 정보
  kakao_place_id  TEXT UNIQUE,
  address         TEXT,
  lng             DOUBLE PRECISION,
  lat             DOUBLE PRECISION,
  last_seen_at    TIMESTAMPTZ,               -- 마지막 수집에서 카카오 검색 결과에 있었던 시각
  UNIQUE (name, area)
);

-- 사용자 제보: 새 맛집 추천(suggest)과 이미 있는 맛집의 가격 제보(price).
-- 제보한 메뉴·가격은 여기에만 둔다. 검토하는 사람이 확인해야 restaurants.menu/price_krw로 옮겨진다.
-- 같은 곳을 여러 명이 추천·제보하면 행이 여러 개가 되고, 검토는 사람 수가 많은 곳부터 한다.
CREATE TABLE restaurant_reports (
  id             BIGSERIAL PRIMARY KEY,
  restaurant_id  BIGINT NOT NULL REFERENCES restaurants(id) ON DELETE CASCADE,
  user_id        UUID REFERENCES users(id) ON DELETE SET NULL,
  kind           TEXT NOT NULL CHECK (kind IN ('suggest', 'price')),
  menu           TEXT,
  price_krw      INTEGER CHECK (price_krw > 0),
  per_person     BOOLEAN,
  reason         TEXT,
  status         TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'accepted', 'dismissed')),
  created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
  reviewed_at    TIMESTAMPTZ,
  CHECK (kind <> 'price' OR price_krw IS NOT NULL)   -- 가격 제보에는 가격이 있어야 한다
);
-- 한 사람은 한 맛집에 같은 종류의 '검토 대기' 제보를 하나만 둔다 (다시 보내면 고쳐 쓴다)
CREATE UNIQUE INDEX restaurant_reports_one_pending ON restaurant_reports (restaurant_id, user_id, kind)
  WHERE status = 'pending';
CREATE INDEX restaurant_reports_user_time ON restaurant_reports (user_id, created_at);

-- 3. 모집과 참여 ---------------------------------------------------------
CREATE TABLE posts (
  id             BIGSERIAL PRIMARY KEY,
  host_id        UUID NOT NULL REFERENCES users(id),
  title          TEXT NOT NULL,
  description    TEXT,
  restaurant_id  BIGINT REFERENCES restaurants(id),
  place_text     TEXT,                       -- 식당을 고르지 않았을 때의 자유 입력
  meet_at        TIMESTAMPTZ NOT NULL,       -- '오늘'·'내일' 같은 상대 표현 대신 절대 시각
  capacity       SMALLINT NOT NULL CHECK (capacity BETWEEN 2 AND 8),
  match_type     TEXT NOT NULL CHECK (match_type IN ('one_to_one', 'group')),
  status         TEXT NOT NULL DEFAULT 'open'
                 CHECK (status IN ('open', 'full', 'closed', 'cancelled')),
  topics         TEXT[] NOT NULL DEFAULT '{}',
  created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
  CHECK (match_type <> 'one_to_one' OR capacity = 2)
);
CREATE INDEX posts_open_meet_at ON posts (meet_at) WHERE status = 'open';

-- 참여 인원은 숫자로 저장하지 않고 이 테이블의 행 수로 계산한다.
-- 복합 기본키가 같은 사람의 중복 참여를 막는다.
CREATE TABLE participants (
  post_id    BIGINT REFERENCES posts(id) ON DELETE CASCADE,
  user_id    UUID REFERENCES users(id),
  joined_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (post_id, user_id)
);

-- 정원 초과 방지 (3단계). 앱 코드가 '남은 자리 확인 -> 추가'를 하면, 두 사람이 동시에
-- 마지막 자리를 확인하고 둘 다 들어오는 경쟁 상태가 생긴다. 그래서 DB가 직접 막는다.
-- 모집글 행을 잠근(FOR UPDATE) 뒤 인원을 세므로, 같은 글에 대한 참여는 한 번에 하나씩 처리된다.
-- 마지막 자리가 차면 상태를 'full'로 바꿔 status와 실제 인원이 어긋나지 않게 한다.
CREATE FUNCTION enforce_capacity() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
  cap SMALLINT;
  n   INTEGER;
BEGIN
  SELECT capacity INTO cap FROM posts WHERE id = NEW.post_id FOR UPDATE;
  IF NOT FOUND THEN
    RETURN NEW;  -- 없는 글이면 외래키 제약이 거부한다
  END IF;
  SELECT count(*) INTO n FROM participants WHERE post_id = NEW.post_id;
  IF n >= cap THEN
    RAISE EXCEPTION '모집글 %의 정원(%명)이 찼습니다', NEW.post_id, cap
      USING ERRCODE = 'check_violation', CONSTRAINT = 'participants_capacity';
  END IF;
  IF n + 1 = cap THEN
    UPDATE posts SET status = 'full' WHERE id = NEW.post_id AND status = 'open';
  END IF;
  RETURN NEW;
END $$;

CREATE TRIGGER participants_capacity
  BEFORE INSERT ON participants
  FOR EACH ROW EXECUTE FUNCTION enforce_capacity();

-- 예약금 예치, 확정, 식사 완료를 상태 하나로 관리한다 (상태 머신).
CREATE TABLE appointments (
  post_id         BIGINT PRIMARY KEY REFERENCES posts(id) ON DELETE CASCADE,
  status          TEXT NOT NULL DEFAULT 'pending_deposit'
                  CHECK (status IN ('pending_deposit', 'confirmed', 'completed', 'no_show', 'cancelled')),
  deposit_amount  INTEGER NOT NULL DEFAULT 3000,
  confirmed_at    TIMESTAMPTZ,
  completed_at    TIMESTAMPTZ,
  CHECK (status <> 'completed' OR completed_at IS NOT NULL)
);

-- 예약금 (3단계). 참여자마다 한 줄. 실제 결제는 연결하지 않고 예치·반환 '기록'만 남긴다.
-- 외래키가 participants를 가리키므로 그 약속의 참여자만 예치할 수 있다 (DB가 강제).
CREATE TABLE deposits (
  post_id      BIGINT,
  user_id      UUID,
  amount       INTEGER NOT NULL CHECK (amount > 0),
  status       TEXT NOT NULL DEFAULT 'held' CHECK (status IN ('held', 'returned', 'forfeited')),
  held_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
  returned_at  TIMESTAMPTZ,
  PRIMARY KEY (post_id, user_id),
  FOREIGN KEY (post_id, user_id) REFERENCES participants (post_id, user_id) ON DELETE CASCADE,
  CHECK (status <> 'returned' OR returned_at IS NOT NULL)
);

CREATE TABLE messages (
  id         BIGSERIAL PRIMARY KEY,
  post_id    BIGINT NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
  sender_id  UUID NOT NULL REFERENCES users(id),
  body       TEXT NOT NULL CHECK (length(body) BETWEEN 1 AND 1000),
  sent_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX messages_post_time ON messages (post_id, sent_at);

-- 4. 평가와 안전 ---------------------------------------------------------
-- 현재 앱은 모집글 단위로 평가해서 그룹 식사에서 호스트만 평가된다.
-- (약속, 평가자, 평가 대상) 단위로 바꾸고, 기본키로 '한 약속당 1회'를 강제한다.
CREATE TABLE ratings (
  post_id     BIGINT REFERENCES appointments(post_id) ON DELETE CASCADE,
  rater_id    UUID REFERENCES users(id),
  ratee_id    UUID REFERENCES users(id),
  delta       SMALLINT NOT NULL CHECK (delta IN (-3, 0, 3)),
  status      TEXT NOT NULL CHECK (status IN ('applied', 'pending_review', 'appealed', 'rejected')),
  created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (post_id, rater_id, ratee_id),
  CHECK (rater_id <> ratee_id)
);

CREATE TABLE blocks (
  user_id     UUID REFERENCES users(id) ON DELETE CASCADE,
  blocked_id  UUID REFERENCES users(id) ON DELETE CASCADE,
  created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (user_id, blocked_id),
  CHECK (user_id <> blocked_id)
);

CREATE TABLE reports (
  id           BIGSERIAL PRIMARY KEY,
  reporter_id  UUID NOT NULL REFERENCES users(id),
  target_id    UUID NOT NULL REFERENCES users(id),
  post_id      BIGINT REFERENCES posts(id),
  kind         TEXT NOT NULL,
  detail       TEXT CHECK (length(detail) <= 280),
  status       TEXT NOT NULL DEFAULT 'received',
  created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 5. 기타 ---------------------------------------------------------------
CREATE TABLE saved_friends (
  user_id    UUID REFERENCES users(id) ON DELETE CASCADE,
  friend_id  UUID REFERENCES users(id) ON DELETE CASCADE,
  note       TEXT,
  PRIMARY KEY (user_id, friend_id)
);

CREATE TABLE restaurant_votes (
  restaurant_id  BIGINT REFERENCES restaurants(id) ON DELETE CASCADE,
  user_id        UUID REFERENCES users(id) ON DELETE CASCADE,
  PRIMARY KEY (restaurant_id, user_id)
);

CREATE TABLE feedback (
  id           BIGSERIAL PRIMARY KEY,
  user_id      UUID REFERENCES users(id),
  app_version  TEXT NOT NULL,
  ease         SMALLINT CHECK (ease BETWEEN 1 AND 5),
  intent       TEXT,
  good         TEXT,
  bad          TEXT,
  created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 데모 모집글을 마지막으로 채운 날짜 (KST). 하루에 한 번만 갱신하기 위해 한 줄만 둔다.
CREATE TABLE demo_state (
  id            BOOLEAN PRIMARY KEY DEFAULT true CHECK (id),
  refreshed_on  DATE NOT NULL
);

-- 6. 이벤트 로그 (4단계) -------------------------------------------------
-- 퍼널 분석용 기록. 두 종류가 있다.
--   server: 참여·예치·확정·식사 완료·평가·차단처럼 '성공한 쓰기'. API가 같은 트랜잭션에서 남기므로
--           동작이 실패하면 기록도 남지 않고, 화면에서 이 이름으로 가짜 기록을 보낼 수 없다.
--   client: 앱 열기, 탭 보기, 모집글 상세 보기처럼 서버가 알 수 없는 화면 동작. 정해진 이름만 받는다.
-- 이름·이메일·IP 같은 개인정보는 남기지 않는다. visitor_id는 브라우저가 만든 무작위 UUID다.
CREATE TABLE events (
  id           BIGSERIAL PRIMARY KEY,
  occurred_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
  source       TEXT NOT NULL CHECK (source IN ('server', 'client')),
  name         TEXT NOT NULL CHECK (name ~ '^[a-z_]{3,40}$'),
  visitor_id   UUID,                                   -- 게스트 계정을 만들기 전의 방문자도 구분
  user_id      UUID REFERENCES users(id) ON DELETE SET NULL,
  post_id      BIGINT REFERENCES posts(id) ON DELETE SET NULL,
  props        JSONB NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(props) = 'object' AND length(props::text) <= 500)
);
CREATE INDEX events_name_time ON events (name, occurred_at);
CREATE INDEX events_visitor ON events (visitor_id, occurred_at);

-- 조회용 뷰: 참여 인원은 계산해서 보여준다.
CREATE VIEW post_summary AS
SELECT p.*,
       (SELECT count(*) FROM participants pa WHERE pa.post_id = p.id) AS joined
FROM posts p;

-- 5단계: 맛집 수집 실행 기록 -------------------------------------------------
-- 실패한 실행도 남긴다 (맛집 변경은 롤백되고 이 행만 커밋된다).
CREATE TABLE collection_runs (
  id           BIGSERIAL PRIMARY KEY,
  source       TEXT NOT NULL DEFAULT 'kakao_local',
  started_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
  finished_at  TIMESTAMPTZ,
  status       TEXT NOT NULL CHECK (status IN ('succeeded', 'failed')),
  requests     INTEGER NOT NULL DEFAULT 0,   -- 카카오 API 호출 수
  fetched      INTEGER NOT NULL DEFAULT 0,   -- 받은 장소 수 (중복 제거 후)
  inserted     INTEGER NOT NULL DEFAULT 0,   -- 새 후보 (suggested)
  linked       INTEGER NOT NULL DEFAULT 0,   -- 기존 맛집과 이름으로 연결
  refreshed    INTEGER NOT NULL DEFAULT 0,   -- 이미 연결된 곳 갱신
  skipped      JSONB NOT NULL DEFAULT '{}',  -- 이유별 건너뛴 수 (술집, 분류 밖 등)
  missing      INTEGER NOT NULL DEFAULT 0,   -- 연결된 활성 맛집 중 이번 검색에 없던 곳
  error        TEXT
);

COMMIT;
