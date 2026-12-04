"""밥친구 API (2단계 읽기, 3단계 쓰기, 4단계 이벤트 로깅).

실행:
    uvicorn api.main:app --reload
    -> http://localhost:8000          프론트엔드 (frontend/index.html)
    -> http://localhost:8000/docs     API 문서 (자동 생성)

엔드포인트:
    GET /api/health              DB 연결 확인
    GET /api/posts               모집글 목록 (기본: 앞으로의 약속 중 모집 중·마감)
    GET /api/posts/{post_id}     모집글 하나
    GET /api/restaurants         맛집 목록 (지역·음식·1인 예산 필터)
    POST /api/guests             게스트 계정 만들기 -> 토큰 발급
    POST /api/posts/{post_id}/join  모집글 참여 (Authorization: Bearer <토큰>)
    GET/POST /api/blocks, DELETE /api/blocks/{user_id}  차단 목록·차단·해제
    GET /api/me, GET /api/me/meals                  내 정보, 내가 참여한 지난 약속
    POST /api/posts/{post_id}/deposit               예약금 예치 (기록만, 실제 결제 없음)
    POST /api/posts/{post_id}/confirm               모두 예치하면 약속 확정
    POST /api/posts/{post_id}/complete              식사 완료 확인 (확정된 약속만) -> 예약금 반환
    POST /api/posts/{post_id}/ratings               함께 식사한 사람 평가
    DELETE /api/me                                  내 계정과 기록 삭제
    POST /api/me/verify                             학교 구글 계정 확인
    POST /api/events                                화면 이벤트 기록 (정해진 이름만)

이벤트 로깅 (4단계):
    쓰기 엔드포인트는 성공했을 때 같은 트랜잭션 안에서 server 이벤트를 남긴다 (log_event).
    요청 헤더 X-Visitor-Id(브라우저가 만든 무작위 UUID)가 있으면 함께 기록해 방문자 단위 퍼널을 만든다.
"""
import hashlib
import os
import json
import secrets
from contextlib import asynccontextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal
from uuid import UUID

import psycopg
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from pydantic import AwareDatetime, BaseModel, Field, field_validator

from api import account, limits, school
from scripts.load_seed import KST, refresh_demo
from pipeline.normalize import norm_name  # 맛집 이름 비교 규칙을 수집 파이프라인과 같게 쓴다

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DATABASE_URL = "postgresql://bap:bap@localhost:5432/bapchingu"

PostStatus = Literal["open", "full", "closed", "cancelled"]


# --- 응답 모델 ---------------------------------------------------------------
# 이메일 같은 개인정보 컬럼은 모델에 없으므로 응답에 절대 섞이지 않는다.

class Host(BaseModel):
    id: str
    nickname: str
    school: str | None             # verified가 false면 본인이 고른 값 (인증 아님)
    verified: bool                 # 학교 구글 계정을 확인했는가
    emoji: str | None
    department: str | None
    grade: int | None
    bapkg: int


class RestaurantRef(BaseModel):
    id: int
    name: str


class Post(BaseModel):
    id: int
    title: str
    description: str | None
    place: str | None              # 식당을 골랐으면 식당 이름, 아니면 자유 입력
    restaurant: RestaurantRef | None
    meet_at: datetime              # KST(+09:00) 절대 시각
    capacity: int
    joined: int                    # participants 행 수로 계산한 값
    match_type: Literal["one_to_one", "group"]
    status: PostStatus
    topics: list[str]
    host: Host
    joined_by_me: bool             # 토큰을 보낸 경우에만 true가 될 수 있다


class Restaurant(BaseModel):
    id: int
    source_key: str | None
    name: str
    area: str
    category: str
    menu: str | None
    price_krw: int | None          # 확인 못 한 가격은 null (0이 아님)
    price_verified: bool
    price_per_person: bool         # 1인 한 끼 가격인가 (예산 필터 대상)
    source_url: str | None
    status: str
    votes: int


MAX_SUGGESTIONS_PER_DAY = 5      # 새 맛집 추천 (다른 사람 추천에 +1 한 것도 센다)
MAX_PRICE_REPORTS_PER_DAY = 10   # 가격 제보


class SuggestionIn(BaseModel):
    name: str = Field(min_length=1, max_length=50)
    area: Literal["경성대 주변", "경성대·부경대역"]
    category: Literal["한식", "일식", "중식", "양식", "분식", "고기"]
    menu: str | None = Field(None, max_length=60)           # 대표 메뉴
    price_krw: int | None = Field(None, gt=0, le=200_000)   # 그 메뉴 가격
    price_per_person: bool = False                          # 1인 한 끼 가격인가 (100g·세트 아님)
    reason: str = Field(min_length=1, max_length=180)


class SuggestionOut(BaseModel):
    id: int                          # 맛집(restaurants) id
    name: str
    area: str
    category: str
    menu: str | None                 # 아래 넷은 내가 적은 값
    price_krw: int | None
    price_per_person: bool | None
    reason: str | None
    status: Literal["pending", "approved", "rejected"]
    suggested_at: datetime
    supporters: int                  # 이 식당을 추천한 사람 수 (나 포함)
    first: bool                      # 내가 처음 추천했는가 (아니면 다른 사람 추천에 +1)


class PriceReportIn(BaseModel):
    menu: str = Field(min_length=1, max_length=60)
    price_krw: int = Field(gt=0, le=200_000)
    price_per_person: bool = False
    note: str | None = Field(None, max_length=120)


class PriceReportOut(BaseModel):
    id: int
    restaurant_id: int
    restaurant_name: str
    menu: str | None
    price_krw: int
    price_per_person: bool | None
    note: str | None
    status: Literal["pending", "accepted", "dismissed"]
    created_at: datetime
    reporters: int                   # 이 맛집에 검토 대기 중인 가격 제보를 한 사람 수 (나 포함)


School = Literal["경성대", "부경대"]
MAX_OPEN_POSTS = 3               # 한 사람이 동시에 열어 둘 수 있는 모집글
MAX_FEEDBACK_PER_DAY = 3


class _Text(BaseModel):
    """앞뒤 공백을 뗀 뒤 길이를 검사한다 (공백만 있는 값은 빈 값으로 본다)."""
    model_config = {"str_strip_whitespace": True}


class GuestIn(_Text):
    nickname: str = Field(min_length=1, max_length=20)
    department: str | None = Field(None, max_length=40)
    school: School | None = None


class PostIn(_Text):
    title: str = Field(min_length=2, max_length=60)
    place: str = Field(min_length=1, max_length=45)
    meet_at: AwareDatetime
    capacity: int = Field(ge=2, le=4)
    description: str | None = Field(None, max_length=240)

    @field_validator("meet_at")
    @classmethod
    def _soon(cls, v: datetime) -> datetime:
        now = datetime.now(timezone.utc)
        if v <= now:
            raise ValueError("지난 시각입니다")
        if v > now + timedelta(days=14):
            raise ValueError("14일 안의 약속만 올릴 수 있습니다")
        return v


class FeedbackIn(_Text):
    ease: int = Field(ge=1, le=5)
    intent: Literal["yes", "maybe", "no"]
    good: str | None = Field(None, max_length=500)
    bad: str | None = Field(None, max_length=500)


class GuestOut(BaseModel):
    user_id: str
    nickname: str
    token: str                     # 이때 한 번만 돌려준다. 서버에는 해시만 남는다


class BlockIn(BaseModel):
    user_id: UUID


class BlockedUser(BaseModel):
    user_id: str
    nickname: str
    emoji: str | None
    department: str | None
    grade: int | None
    blocked_at: datetime


Score = Literal["good", "normal", "bad"]
# 프로토타입과 같은 점수: 좋았어요 +3kg, 보통이에요 0kg, 아쉬웠어요 -3kg
SCORE_DELTA = {"good": 3, "normal": 0, "bad": -3}
DELTA_SCORE = {v: k for k, v in SCORE_DELTA.items()}


class Me(BaseModel):
    user_id: str
    nickname: str
    school: str | None
    verified: bool                 # 학교 구글 계정을 확인했는가 (평가할 수 있는가)
    department: str | None
    bapkg: int


class VerifyIn(BaseModel):
    credential: str = Field(min_length=1, max_length=4096)
    switch: bool = False            # 이 구글 계정으로 전에 인증한 사람으로 이 브라우저를 바꾼다


class VerifyConfig(BaseModel):
    google_client_id: str | None    # 비밀 값이 아니다. null이면 인증 기능이 꺼져 있다


class MealMember(BaseModel):
    user_id: str
    nickname: str
    emoji: str | None
    department: str | None
    grade: int | None
    bapkg: int
    my_score: Score | None          # 내가 이 사람에게 준 평가 (아직 안 했으면 null)
    my_rating_status: str | None    # applied / pending_review


DepositStatus = Literal["held", "returned", "forfeited"]


class Meal(BaseModel):
    post: Post
    is_past: bool                   # 약속 시각이 지났는가
    appointment_status: str | None  # null: 아무도 예치 전 / pending_deposit / confirmed / completed
    completed_at: datetime | None
    my_deposit: DepositStatus | None
    deposits_held: int              # 예치 중인 사람 수 (확정하려면 참여 인원과 같아야 한다)
    members: list[MealMember]       # 나를 뺀 같은 약속 참여자


class DepositSummary(BaseModel):
    post_id: int
    appointment_status: str
    my_deposit: DepositStatus | None
    deposits_held: int
    joined: int
    amount: int


class RatingIn(BaseModel):
    ratee_id: UUID
    score: Score


class RatingOut(BaseModel):
    post_id: int
    ratee_id: str
    score: Score
    delta: int
    status: Literal["applied", "pending_review"]
    ratee_bapkg: int                # 반영 후 상대의 밥kg (검토 대기면 그대로)


# 나와 상대(p.host_id) 사이에 어느 방향이든 차단이 있으면 참. 파라미터: [me, me]
# 차단은 양방향으로 숨긴다: 내가 차단한 사람의 글도, 나를 차단한 사람의 글도 보이지 않는다.
BLOCKED_HOST = """EXISTS (SELECT 1 FROM blocks b
    WHERE (b.user_id = %s::uuid AND b.blocked_id = p.host_id)
       OR (b.user_id = p.host_id AND b.blocked_id = %s::uuid))"""


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _error(status_code: int, code: str, message: str) -> HTTPException:
    """프론트엔드가 code로 분기할 수 있게 오류 본문을 {code, message}로 통일한다."""
    return HTTPException(status_code=status_code, detail={"code": code, "message": message})


# --- 이벤트 (4단계) -----------------------------------------------------------

# 서버가 남기는 이벤트: 성공한 쓰기만. 화면은 이 이름으로 보낼 수 없다 (퍼널 위조 방지).
SERVER_EVENTS = {
    "guest_created", "post_joined", "user_blocked", "user_unblocked",
    "deposit_held", "meeting_confirmed", "meal_completed", "rating_submitted",
    "restaurant_suggested", "price_reported", "post_created", "post_cancelled",
    "school_verified",
}
# 화면이 보낼 수 있는 이벤트와, 각 이벤트가 가질 수 있는 속성 키
CLIENT_EVENTS: dict[str, set[str]] = {
    "app_opened": set(),
    "tab_viewed": {"tab"},
    "post_viewed": {"from"},
    "filter_changed": {"filter"},
    "join_failed": {"code"},
}
MAX_CLIENT_BATCH = 20

_visitor: ContextVar[str | None] = ContextVar("visitor_id", default=None)


def _parse_uuid(value: str | None) -> str | None:
    try:
        return str(UUID(value)) if value else None
    except ValueError:
        return None


def log_event(conn: psycopg.Connection, name: str, user_id: str | None = None,
              post_id: int | None = None, props: dict | None = None) -> None:
    """현재 트랜잭션 안에 server 이벤트를 남긴다. 호출한 쪽이 커밋하면 함께 저장되고,
    동작이 실패해 롤백되면 이벤트도 남지 않는다."""
    assert name in SERVER_EVENTS, name
    conn.execute(
        """INSERT INTO events (source, name, visitor_id, user_id, post_id, props)
           VALUES ('server', %s, %s, %s, %s, %s)""",
        [name, _visitor.get(), user_id, post_id, json.dumps(props or {}, ensure_ascii=False)],
    )


class ClientEvent(BaseModel):
    name: str
    post_id: int | None = None
    props: dict[str, str | int | bool] = Field(default_factory=dict)


class ClientEventsIn(BaseModel):
    visitor_id: UUID
    events: list[ClientEvent] = Field(min_length=1, max_length=MAX_CLIENT_BATCH)


# --- DB 연결 -----------------------------------------------------------------

def _configure(conn: psycopg.Connection) -> None:
    conn.execute("SET TIME ZONE 'Asia/Seoul'")
    conn.commit()


def create_app(database_url: str | None = None, demo_refresh: bool | None = None,
               rate_limit: bool | None = None,
               google: school.GoogleVerifier | None = None) -> FastAPI:
    """demo_refresh: 하루에 한 번 데모 모집글을 새로 채운다 (기본: 환경 변수 DEMO_REFRESH=1일 때만)."""
    if demo_refresh is None:
        demo_refresh = os.environ.get("DEMO_REFRESH") == "1"
    if rate_limit is None:
        rate_limit = os.environ.get("RATE_LIMIT") == "1"
    if google is None and os.environ.get("GOOGLE_CLIENT_ID"):
        google = school.GoogleVerifier(os.environ["GOOGLE_CLIENT_ID"].strip())
    demo_day: dict = {"value": None}  # 이 프로세스가 마지막으로 갱신을 확인한 날 (요청마다 DB를 보지 않게)
    url = database_url or os.environ.get("DATABASE_URL", DEFAULT_DATABASE_URL)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # DB가 꺼졌다 켜졌을 때를 실제로 재현해 보고 정한 값들:
        # timeout=5: DB가 없을 때 기본값(30초)까지 붙잡지 않고 5초 안에 503을 돌려준다.
        # check: 꺼내기 전에 연결이 살아 있는지 확인해, DB 재시작으로 끊긴 연결을 버린다.
        # connect_timeout=5: 이게 없으면 DB가 내려간 동안 시작된 연결 시도가 응답 없이 매달려,
        #        DB가 돌아온 뒤에도 약 100초 동안 503이 났다. 넣은 뒤에는 즉시 복구된다.
        pool = ConnectionPool(url, min_size=1, max_size=5, open=False, timeout=5,
                              check=ConnectionPool.check_connection,
                              configure=_configure,
                              kwargs={"row_factory": dict_row, "connect_timeout": 5})
        pool.open(wait=False)
        app.state.pool = pool
        try:
            yield
        finally:
            pool.close()

    app = FastAPI(title="밥친구 API", version="0.4.0", lifespan=lifespan)

    if rate_limit:
        limits.install(app)

    @app.middleware("http")
    async def remember_visitor(request: Request, call_next):
        # 쓰기 엔드포인트가 남기는 이벤트에 방문자 id를 붙이기 위해 요청 범위에 저장한다
        token = _visitor.set(_parse_uuid(request.headers.get("x-visitor-id")))
        try:
            return await call_next(request)
        finally:
            _visitor.reset(token)

    def get_conn(request: Request):
        # 주의: yield 의존성의 정리 코드(여기서는 커밋)는 응답을 보낸 '뒤에' 실행될 수 있다.
        # 그러면 클라이언트가 201을 받고 바로 다음 요청을 보냈을 때 아직 반영되지 않은 상태가 보인다
        # (실제로 게스트 생성 직후 그 토큰이 401을 받았다). 그래서 쓰기 엔드포인트는
        # 응답을 만들기 전에 직접 conn.commit()을 호출한다. tests/test_commit_order.py 참고.
        with request.app.state.pool.connection() as conn:
            yield conn

    def current_user_id(conn: psycopg.Connection, authorization: str | None) -> str | None:
        """Authorization: Bearer <토큰> -> user_id. 헤더가 없으면 None, 잘못된 토큰이면 401."""
        if not authorization:
            return None
        scheme, _, token = authorization.partition(" ")
        if scheme.lower() != "bearer" or not token:
            raise _error(401, "invalid_token", "인증 토큰 형식이 올바르지 않습니다")
        row = conn.execute("SELECT user_id::text AS user_id FROM sessions WHERE token_hash = %s",
                           [_hash_token(token)]).fetchone()
        if row is None:
            raise _error(401, "invalid_token", "알 수 없는 토큰입니다. 게스트 계정을 다시 만들어 주세요")
        return row["user_id"]

    @app.exception_handler(psycopg.OperationalError)
    async def db_unavailable(_: Request, exc: psycopg.OperationalError):
        return JSONResponse(status_code=503, content={"detail": "데이터베이스에 연결할 수 없습니다"})

    # --- 엔드포인트 ----------------------------------------------------------

    @app.get("/api/health")
    def health(request: Request):
        try:
            with request.app.state.pool.connection(timeout=3) as conn:
                conn.execute("SELECT 1")
        except Exception:
            return JSONResponse(status_code=503, content={"status": "error", "db": "unavailable"})
        return {"status": "ok", "db": "ok"}

    @app.get("/api/posts", response_model=list[Post])
    def list_posts(
        conn: psycopg.Connection = Depends(get_conn),
        status: PostStatus | None = Query(None, description="지정하지 않으면 open과 full"),
        upcoming: bool = Query(True, description="true면 지금 이후의 약속만"),
        limit: int = Query(100, ge=1, le=200),
        offset: int = Query(0, ge=0),
        authorization: str | None = Header(None),
    ):
        if demo_refresh:
            today = datetime.now(KST).date()
            if demo_day["value"] != today:
                refresh_demo(conn, today)
                # 이용 기록은 90일만 둔다 (개인정보 최소화, 무료 DB 용량)
                conn.execute("DELETE FROM events WHERE occurred_at < now() - interval '90 days'")
                conn.commit()
                demo_day["value"] = today
        me = _optional_user(conn, authorization)
        where, params = ["NOT " + BLOCKED_HOST], [me, me]
        if status:
            where.append("p.status = %s")
            params.append(status)
        else:
            # 확정된 약속은 모집이 끝나 closed가 되지만, 참여자에게는 내 약속으로 계속 보여야 한다
            where.append("""(p.status IN ('open', 'full') OR (p.status = 'closed' AND EXISTS
                (SELECT 1 FROM participants x WHERE x.post_id = p.id AND x.user_id = %s::uuid)))""")
            params.append(me)
        if upcoming:
            where.append("p.meet_at >= now()")
        sql = POST_SELECT + " WHERE " + " AND ".join(where) + " ORDER BY p.meet_at, p.id LIMIT %s OFFSET %s"
        rows = conn.execute(sql, [me, *params, limit, offset]).fetchall()
        return [_post(r) for r in rows]

    @app.get("/api/posts/{post_id}", response_model=Post)
    def get_post(post_id: int, conn: psycopg.Connection = Depends(get_conn),
                 authorization: str | None = Header(None)):
        me = _optional_user(conn, authorization)
        # 차단 관계인 상대의 글은 '없는 글'과 똑같이 404로 응답한다 (차단 여부를 드러내지 않게)
        row = conn.execute(POST_SELECT + " WHERE p.id = %s AND NOT " + BLOCKED_HOST,
                           [me, post_id, me, me]).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="모집글을 찾을 수 없습니다")
        return _post(row)

    @app.get("/api/restaurants", response_model=list[Restaurant])
    def list_restaurants(
        conn: psycopg.Connection = Depends(get_conn),
        area: str | None = None,
        category: str | None = None,
        max_price: int | None = Query(None, gt=0, description="1인 가격이 확인된 곳 중 이 금액 이하"),
    ):
        where, params = ["r.status = 'active'"], []
        if area:
            where.append("r.area = %s")
            params.append(area)
        if category:
            where.append("r.category = %s")
            params.append(category)
        if max_price is not None:
            # 가격 미확인(NULL)이나 100g·세트 가격은 예산 비교에서 뺀다
            where.append("r.price_verified AND r.price_per_person AND r.price_krw <= %s")
            params.append(max_price)
        sql = f"""
            SELECT r.id, r.source_key, r.name, r.area, r.category, r.menu, r.price_krw,
                   r.price_verified, r.price_per_person, r.source_url, r.status,
                   (SELECT count(*) FROM restaurant_votes v WHERE v.restaurant_id = r.id)::int AS votes
            FROM restaurants r
            WHERE {" AND ".join(where)}
            ORDER BY r.id
        """
        return conn.execute(sql, params).fetchall()

    def _optional_user(conn, authorization):
        # 읽기는 토큰 없이도 된다. 토큰이 만료·삭제됐어도(예: DB 재적재) 목록은 보여준다.
        try:
            return current_user_id(conn, authorization)
        except HTTPException:
            return None

    # --- 사용자 제보: 맛집 추천과 가격 제보 ------------------------------------------
    # 제보는 restaurant_reports에 쌓이고 앱에 바로 반영되지 않는다. 사람이 검토 CSV
    # (python -m pipeline review ...)에서 확인한 값만 맛집 목록·가격(price_krw)이 된다.
    # 같은 식당을 여러 명이 추천하면 거절하지 않고 추천 수를 모은다. 검토는 사람 수가 많은 곳부터 한다.

    TODAY_KST = "date_trunc('day', now() AT TIME ZONE 'Asia/Seoul') AT TIME ZONE 'Asia/Seoul'"
    SUGGESTION_SELECT = """
        SELECT r.id, r.name, r.area, r.category, rr.menu, rr.price_krw, rr.per_person AS price_per_person,
               rr.reason, rr.created_at AS suggested_at,
               CASE r.status WHEN 'suggested' THEN 'pending' WHEN 'active' THEN 'approved' ELSE 'rejected' END AS status,
               (SELECT count(*) FROM restaurant_reports x
                 WHERE x.restaurant_id = r.id AND x.kind = 'suggest')::int AS supporters,
               NOT EXISTS (SELECT 1 FROM restaurant_reports y
                 WHERE y.restaurant_id = r.id AND y.kind = 'suggest' AND y.id < rr.id) AS first
        FROM restaurant_reports rr JOIN restaurants r ON r.id = rr.restaurant_id
        WHERE rr.kind = 'suggest'"""
    PRICE_REPORT_SELECT = """
        SELECT rr.id, rr.restaurant_id, r.name AS restaurant_name, rr.menu, rr.price_krw,
               rr.per_person AS price_per_person, rr.reason AS note, rr.status, rr.created_at,
               (SELECT count(*) FROM restaurant_reports x WHERE x.restaurant_id = rr.restaurant_id
                  AND x.kind = 'price' AND x.status = 'pending')::int AS reporters
        FROM restaurant_reports rr JOIN restaurants r ON r.id = rr.restaurant_id
        WHERE rr.kind = 'price'"""

    def _count_today(conn, me, kind) -> int:
        return conn.execute(
            f"SELECT count(*) AS n FROM restaurant_reports WHERE user_id = %s AND kind = %s AND created_at >= {TODAY_KST}",
            [me, kind]).fetchone()["n"]

    @app.post("/api/restaurants/suggestions", response_model=SuggestionOut, status_code=201,
              responses={200: {"description": "이미 추천된 식당에 추천을 더함"}, 401: {},
                         409: {"description": "exists / already_suggested"}, 429: {"description": "too_many"}})
    def suggest_restaurant(body: SuggestionIn, response: Response, conn: psycopg.Connection = Depends(get_conn),
                           authorization: str | None = Header(None)):
        me = require_user(conn, authorization)
        name = " ".join(body.name.split())
        if body.price_per_person and body.price_krw is None:
            raise _error(422, "price_required", "1인 가격이라고 표시하려면 가격을 입력해 주세요")
        if _count_today(conn, me, "suggest") >= MAX_SUGGESTIONS_PER_DAY:
            raise _error(429, "too_many", f"맛집 추천은 하루 {MAX_SUGGESTIONS_PER_DAY}곳까지 할 수 있어요")
        # 같은 이름을 두 사람이 동시에 처음 추천해도 식당이 두 개 생기지 않게, 추천 생성은 한 번에 하나씩
        conn.execute("SELECT pg_advisory_xact_lock(hashtext('restaurant_suggestion'))")
        # 공백·기호·대소문자만 다른 같은 이름이면 같은 식당으로 본다 (지역과 상관없이)
        key = norm_name(name)
        existing = next((r for r in conn.execute("SELECT id, name, status FROM restaurants")
                         if norm_name(r["name"]) == key), None)
        if existing and existing["status"] == "active":
            raise _error(409, "exists", "이미 맛집 목록에 있는 식당이에요. 가격이 다르면 맛집 카드에서 제보해 주세요")
        if existing and existing["status"] != "suggested":
            raise _error(409, "exists", "검토에서 제외된 식당이에요")
        if existing:
            already = conn.execute(
                "SELECT 1 FROM restaurant_reports WHERE restaurant_id = %s AND user_id = %s AND kind = 'suggest'",
                [existing["id"], me]).fetchone()
            if already:
                raise _error(409, "already_suggested", "이미 추천한 식당이에요")
            rid, joined = existing["id"], True   # 다른 사람(또는 수집)이 먼저 올린 후보에 추천을 더한다
            response.status_code = 200
        else:
            rid, joined = conn.execute(
                """INSERT INTO restaurants (source_key, name, area, category, status, collected_at)
                   VALUES ('user:' || gen_random_uuid(), %s, %s, %s, 'suggested', now()) RETURNING id""",
                [name, body.area, body.category]).fetchone()["id"], False
        report = conn.execute(
            """INSERT INTO restaurant_reports (restaurant_id, user_id, kind, menu, price_krw, per_person, reason)
               VALUES (%s, %s, 'suggest', %s, %s, %s, %s) RETURNING id""",
            [rid, me, (body.menu or "").strip() or None, body.price_krw, body.price_per_person,
             body.reason.strip()]).fetchone()["id"]
        log_event(conn, "restaurant_suggested", me, None,
                  {"category": body.category, "has_price": body.price_krw is not None, "joined": joined})
        result = conn.execute(SUGGESTION_SELECT + " AND rr.id = %s", [report]).fetchone()
        conn.commit()
        return result

    @app.get("/api/me/suggestions", response_model=list[SuggestionOut])
    def my_suggestions(conn: psycopg.Connection = Depends(get_conn), authorization: str | None = Header(None)):
        me = require_user(conn, authorization)
        return conn.execute(SUGGESTION_SELECT + " AND rr.user_id = %s ORDER BY rr.created_at DESC, rr.id DESC",
                            [me]).fetchall()

    @app.post("/api/restaurants/{restaurant_id}/price-reports", response_model=PriceReportOut, status_code=201,
              responses={200: {"description": "검토 대기 중인 내 제보를 고쳐 씀"}, 401: {}, 404: {},
                         429: {"description": "too_many"}})
    def report_price(restaurant_id: int, body: PriceReportIn, response: Response,
                     conn: psycopg.Connection = Depends(get_conn), authorization: str | None = Header(None)):
        """이미 목록에 있는 맛집의 가격이 달라졌다는 제보. 검토 전까지 맛집 가격은 바뀌지 않는다."""
        me = require_user(conn, authorization)
        r = conn.execute("SELECT id FROM restaurants WHERE id = %s AND status = 'active'", [restaurant_id]).fetchone()
        if r is None:
            raise _error(404, "not_found", "맛집을 찾을 수 없어요")
        values = [body.menu.strip(), body.price_krw, body.price_per_person, (body.note or "").strip() or None]
        # 검토 대기 중인 내 제보가 있으면 새로 쌓지 않고 고쳐 쓴다 (한 사람이 같은 곳에 여러 표를 넣지 못하게)
        updated = conn.execute(
            """UPDATE restaurant_reports SET menu = %s, price_krw = %s, per_person = %s, reason = %s
               WHERE restaurant_id = %s AND user_id = %s AND kind = 'price' AND status = 'pending' RETURNING id""",
            [*values, restaurant_id, me]).fetchone()
        if updated:
            report, response.status_code = updated["id"], 200
        else:
            if _count_today(conn, me, "price") >= MAX_PRICE_REPORTS_PER_DAY:
                raise _error(429, "too_many", f"가격 제보는 하루 {MAX_PRICE_REPORTS_PER_DAY}건까지 할 수 있어요")
            report = conn.execute(
                """INSERT INTO restaurant_reports (restaurant_id, user_id, kind, menu, price_krw, per_person, reason)
                   VALUES (%s, %s, 'price', %s, %s, %s, %s) RETURNING id""",
                [restaurant_id, me, *values]).fetchone()["id"]
            log_event(conn, "price_reported", me, None, {"per_person": body.price_per_person})
        result = conn.execute(PRICE_REPORT_SELECT + " AND rr.id = %s", [report]).fetchone()
        conn.commit()
        return result

    @app.get("/api/me/price-reports", response_model=list[PriceReportOut])
    def my_price_reports(conn: psycopg.Connection = Depends(get_conn), authorization: str | None = Header(None)):
        me = require_user(conn, authorization)
        return conn.execute(PRICE_REPORT_SELECT + " AND rr.user_id = %s ORDER BY rr.created_at DESC LIMIT 50",
                            [me]).fetchall()

    # --- 쓰기 (3단계) --------------------------------------------------------

    @app.post("/api/guests", response_model=GuestOut, status_code=201)
    def create_guest(body: GuestIn, conn: psycopg.Connection = Depends(get_conn)):
        """학교 인증 전 단계의 익명 계정. 이메일 등 개인정보는 받지 않는다."""
        token = secrets.token_urlsafe(32)
        user = conn.execute(
            """INSERT INTO users (nickname, emoji, department, school) VALUES (%s, '🙂', %s, %s)
               RETURNING id::text AS id, nickname""",
            [body.nickname, body.department or None, body.school],
        ).fetchone()
        conn.execute("INSERT INTO sessions (token_hash, user_id) VALUES (%s, %s)",
                     [_hash_token(token), user["id"]])
        log_event(conn, "guest_created", user["id"])
        conn.commit()
        return {"user_id": user["id"], "nickname": user["nickname"], "token": token}

    @app.post("/api/posts", response_model=Post, status_code=201,
              responses={401: {}, 409: {"description": "too_many_open"}})
    def create_post(body: PostIn, conn: psycopg.Connection = Depends(get_conn),
                    authorization: str | None = Header(None)):
        """모집글을 올린다. 올린 사람도 참여자 한 명이다."""
        me = require_user(conn, authorization)
        # 사용자 행을 잠가, 같은 사람이 동시에 여러 번 보내도 개수 제한을 넘지 않게 한다
        conn.execute("SELECT 1 FROM users WHERE id = %s FOR UPDATE", [me])
        n = conn.execute("SELECT count(*) AS n FROM posts WHERE host_id = %s AND status IN ('open', 'full') "
                         "AND meet_at > now()", [me]).fetchone()["n"]
        if n >= MAX_OPEN_POSTS:
            raise _error(409, "too_many_open", f"모집 중인 글은 {MAX_OPEN_POSTS}개까지 올릴 수 있어요")
        pid = conn.execute(
            """INSERT INTO posts (host_id, title, description, place_text, meet_at, capacity, match_type)
               VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id""",
            [me, body.title, body.description or None, body.place, body.meet_at, body.capacity,
             "one_to_one" if body.capacity == 2 else "group"]).fetchone()["id"]
        conn.execute("INSERT INTO participants (post_id, user_id) VALUES (%s, %s)", [pid, me])
        log_event(conn, "post_created", me, pid, {"capacity": body.capacity})
        row = conn.execute(POST_SELECT + " WHERE p.id = %s", [me, pid]).fetchone()
        conn.commit()
        return _post(row)

    @app.delete("/api/posts/{post_id}", status_code=204,
                responses={401: {}, 403: {}, 404: {}, 409: {"description": "closed / past"}})
    def cancel_post(post_id: int, conn: psycopg.Connection = Depends(get_conn),
                    authorization: str | None = Header(None)):
        """올린 사람이 모집을 취소한다. 지우지 않고 cancelled로 남기고, 예치 기록은 반환 처리한다.
        확정했거나 시각이 지난 약속은 취소할 수 없다. 이미 취소한 글이면 그대로 204."""
        me = require_user(conn, authorization)
        post = conn.execute("""SELECT host_id::text AS host, status, meet_at <= now() AS is_past
                               FROM posts WHERE id = %s FOR UPDATE""", [post_id]).fetchone()
        if post is None:
            raise _error(404, "not_found", "모집글을 찾을 수 없습니다")
        if post["host"] != me:
            raise _error(403, "not_host", "올린 사람만 취소할 수 있어요")
        if post["status"] == "cancelled":
            return Response(status_code=204)
        if post["status"] == "closed":
            raise _error(409, "closed", "이미 확정한 약속은 취소할 수 없어요")
        if post["is_past"]:
            raise _error(409, "past", "이미 지난 약속입니다")
        conn.execute("UPDATE posts SET status = 'cancelled' WHERE id = %s", [post_id])
        conn.execute("UPDATE appointments SET status = 'cancelled' WHERE post_id = %s", [post_id])
        conn.execute("UPDATE deposits SET status = 'returned', returned_at = now() "
                     "WHERE post_id = %s AND status = 'held'", [post_id])
        log_event(conn, "post_cancelled", me, post_id)
        conn.commit()
        return Response(status_code=204)

    @app.post("/api/posts/{post_id}/join", response_model=Post,
              responses={401: {}, 404: {}, 409: {"description": "full / already_joined / closed / past"}})
    def join_post(post_id: int, conn: psycopg.Connection = Depends(get_conn),
                  authorization: str | None = Header(None)):
        me = current_user_id(conn, authorization)
        if me is None:
            raise _error(401, "login_required", "참여하려면 게스트 계정이 필요합니다")

        # 글을 잠그고 상태를 확인한다. 정원 확인은 participants 트리거가 같은 잠금 아래에서 한다.
        post = conn.execute(
            "SELECT status, meet_at < now() AS is_past FROM posts WHERE id = %s FOR UPDATE", [post_id]
        ).fetchone()
        if post is None:
            raise _error(404, "not_found", "모집글을 찾을 수 없습니다")
        if post["status"] in ("closed", "cancelled"):
            raise _error(409, "closed", "모집이 끝난 글입니다")
        if post["is_past"]:
            raise _error(409, "past", "이미 지난 약속입니다")
        # 이미 참여한 사람(호스트 포함) 중 누구와든 차단 관계면 참여할 수 없다.
        # 누가 누구를 차단했는지는 알려주지 않는다.
        blocked = conn.execute(
            """SELECT EXISTS (
                 SELECT 1 FROM participants pa JOIN blocks b
                   ON (b.user_id = %s::uuid AND b.blocked_id = pa.user_id)
                   OR (b.user_id = pa.user_id AND b.blocked_id = %s::uuid)
                 WHERE pa.post_id = %s) AS blocked""",
            [me, me, post_id],
        ).fetchone()["blocked"]
        if blocked:
            raise _error(403, "not_allowed", "이 모집글에는 참여할 수 없어요")
        try:
            with conn.transaction():  # savepoint: 실패해도 아래에서 오류 응답을 만들 수 있게
                conn.execute("INSERT INTO participants (post_id, user_id) VALUES (%s, %s)", [post_id, me])
        except psycopg.errors.UniqueViolation:
            raise _error(409, "already_joined", "이미 참여한 모집글입니다")
        except psycopg.errors.CheckViolation as e:
            if e.diag.constraint_name == "participants_capacity":
                raise _error(409, "full", "정원이 다 찼습니다")
            raise
        log_event(conn, "post_joined", me, post_id)
        conn.commit()
        row = conn.execute(POST_SELECT + " WHERE p.id = %s", [me, post_id]).fetchone()
        return _post(row)

    def require_user(conn, authorization) -> str:
        me = current_user_id(conn, authorization)
        if me is None:
            raise _error(401, "login_required", "게스트 계정이 필요합니다")
        return me

    @app.get("/api/blocks", response_model=list[BlockedUser])
    def list_blocks(conn: psycopg.Connection = Depends(get_conn), authorization: str | None = Header(None)):
        """내가 차단한 사람 목록 (나를 차단한 사람은 알려주지 않는다)."""
        me = require_user(conn, authorization)
        return conn.execute(
            """SELECT u.id::text AS user_id, u.nickname, u.emoji, u.department, u.grade,
                      b.created_at AS blocked_at
               FROM blocks b JOIN users u ON u.id = b.blocked_id
               WHERE b.user_id = %s ORDER BY b.created_at DESC""",
            [me],
        ).fetchall()

    @app.post("/api/blocks", response_model=BlockedUser, status_code=201,
              responses={200: {"description": "이미 차단한 상대"}, 400: {}, 401: {}, 404: {}})
    def create_block(body: BlockIn, response: Response, conn: psycopg.Connection = Depends(get_conn),
                     authorization: str | None = Header(None)):
        me = require_user(conn, authorization)
        target = str(body.user_id)
        if target == me:
            raise _error(400, "self", "자기 자신은 차단할 수 없습니다")
        try:
            with conn.transaction():
                inserted = conn.execute(
                    """INSERT INTO blocks (user_id, blocked_id) VALUES (%s, %s)
                       ON CONFLICT DO NOTHING RETURNING blocked_id""",
                    [me, target],
                ).fetchone()
        except psycopg.errors.ForeignKeyViolation:
            raise _error(404, "not_found", "사용자를 찾을 수 없습니다")
        if inserted is None:
            response.status_code = 200  # 이미 차단돼 있음 (같은 요청을 다시 보내도 결과가 같다)
        else:
            log_event(conn, "user_blocked", me)  # 누구를 차단했는지는 남기지 않는다
        # 차단하면 '다시 만날 친구' 목록에서도 뺀다
        conn.execute("DELETE FROM saved_friends WHERE user_id = %s AND friend_id = %s", [me, target])
        conn.commit()
        return conn.execute(
            """SELECT u.id::text AS user_id, u.nickname, u.emoji, u.department, u.grade,
                      b.created_at AS blocked_at
               FROM blocks b JOIN users u ON u.id = b.blocked_id
               WHERE b.user_id = %s AND b.blocked_id = %s""",
            [me, target],
        ).fetchone()

    @app.delete("/api/blocks/{user_id}", status_code=204, responses={401: {}})
    def delete_block(user_id: UUID, conn: psycopg.Connection = Depends(get_conn),
                     authorization: str | None = Header(None)):
        """차단 해제. 차단하지 않은 상대여도 204 (같은 요청을 다시 보내도 결과가 같다)."""
        me = require_user(conn, authorization)
        deleted = conn.execute("DELETE FROM blocks WHERE user_id = %s AND blocked_id = %s",
                               [me, str(user_id)]).rowcount
        if deleted:
            log_event(conn, "user_unblocked", me)
        conn.commit()
        return Response(status_code=204)

    # --- 식사 완료와 평가 (3단계) --------------------------------------------
    # 흐름: 참여 -> (약속 전) 참여자 모두 예약금 예치 -> 약속 확정(모집 마감)
    #       -> (약속 후) 식사 완료 확인, 예약금 반환 -> 함께 먹은 사람끼리 평가
    # 예약금은 실제 결제 없이 상태만 기록한다.

    @app.get("/api/me", response_model=Me)
    def get_me(conn: psycopg.Connection = Depends(get_conn), authorization: str | None = Header(None)):
        me = require_user(conn, authorization)
        return conn.execute(
            "SELECT id::text AS user_id, nickname, school, verified_at IS NOT NULL AS verified, department, bapkg "
            "FROM users WHERE id = %s", [me]
        ).fetchone()

    @app.put("/api/me", response_model=Me, responses={401: {}})
    def update_me(body: GuestIn, conn: psycopg.Connection = Depends(get_conn),
                  authorization: str | None = Header(None)):
        """별명·학과·학교를 바꾼다. 이미 올린 글에도 바뀐 값이 보인다."""
        me = require_user(conn, authorization)
        row = conn.execute(
            """UPDATE users SET nickname = %s, department = %s,
                      school = CASE WHEN verified_at IS NULL THEN %s ELSE school END WHERE id = %s
               RETURNING id::text AS user_id, nickname, school, verified_at IS NOT NULL AS verified, department, bapkg""",
            [body.nickname, body.department or None, body.school, me]).fetchone()
        conn.commit()
        return row

    @app.delete("/api/me", status_code=204, responses={401: {}, 409: {"description": "confirmed_meeting / busy"}})
    def delete_me(conn: psycopg.Connection = Depends(get_conn), authorization: str | None = Header(None)):
        """내 계정과 기록을 지운다. 확정한 약속이 남아 있으면 그 약속이 지난 뒤에 지울 수 있다."""
        me = require_user(conn, authorization)
        try:
            account.delete(conn, me)
        except account.ConfirmedMeeting:
            raise _error(409, "confirmed_meeting", "확정한 약속이 남아 있어요. 약속 시각이 지난 뒤에 지울 수 있어요")
        except account.Busy:
            raise _error(409, "busy", "다른 처리와 겹쳤어요. 다시 시도해 주세요")
        conn.commit()
        return Response(status_code=204)

    @app.get("/api/verify/config", response_model=VerifyConfig)
    def verify_config():
        return {"google_client_id": google.client_id if google else None}

    @app.post("/api/me/verify", response_model=Me, responses={
        401: {"description": "invalid_credential"}, 403: {"description": "not_school_account"},
        409: {"description": "account_in_use / already_verified"}, 503: {"description": "not_configured / google_unavailable"}})
    def verify_school(body: VerifyIn, conn: psycopg.Connection = Depends(get_conn),
                      authorization: str | None = Header(None)):
        if google is None:
            raise _error(503, "not_configured", "학교 인증이 아직 준비 중이에요")
        me = require_user(conn, authorization)
        token = authorization.partition(" ")[2]
        try:
            account = google.verify(body.credential, token)
        except school.KeysUnavailable:
            raise _error(503, "google_unavailable", "구글에 연결하지 못했어요. 잠시 후 다시 시도해 주세요")
        except school.NotSchoolAccount:
            raise _error(403, "not_school_account", "경성대(@kyungsung.ac.kr)나 부경대(@pukyong.ac.kr) 구글 계정으로 로그인해 주세요")
        except school.InvalidToken:
            raise _error(401, "invalid_credential", "구글 로그인을 확인하지 못했어요. 다시 시도해 주세요")
        mine = conn.execute("SELECT verified_hash FROM users WHERE id = %s FOR UPDATE", [me]).fetchone()["verified_hash"]
        if mine is not None and mine != account.account_hash:
            raise _error(409, "already_verified", "이미 다른 학교 계정으로 인증했어요")
        user = me
        if mine is None:
            try:
                with conn.transaction():
                    conn.execute("UPDATE users SET verified_at = now(), verified_hash = %s, school = %s WHERE id = %s",
                                 [account.account_hash, account.school, me])
                log_event(conn, "school_verified", me)
            except psycopg.errors.UniqueViolation:
                if not body.switch:
                    raise _error(409, "account_in_use", "이 학교 계정으로 이미 인증한 사람이 있어요")
                user = conn.execute("SELECT id::text AS id FROM users WHERE verified_hash = %s",
                                    [account.account_hash]).fetchone()["id"]
                conn.execute("UPDATE sessions SET user_id = %s WHERE token_hash = %s", [user, _hash_token(token)])
        row = conn.execute(
            "SELECT id::text AS user_id, nickname, school, verified_at IS NOT NULL AS verified, department, bapkg "
            "FROM users WHERE id = %s", [user]).fetchone()
        conn.commit()
        return row

    @app.post("/api/feedback", status_code=201, responses={401: {}, 429: {"description": "too_many"}})
    def send_feedback(body: FeedbackIn, conn: psycopg.Connection = Depends(get_conn),
                      authorization: str | None = Header(None)):
        me = require_user(conn, authorization)
        conn.execute("SELECT 1 FROM users WHERE id = %s FOR UPDATE", [me])
        n = conn.execute("SELECT count(*) AS n FROM feedback WHERE user_id = %s AND created_at >= "
                         "date_trunc('day', now() AT TIME ZONE 'Asia/Seoul') AT TIME ZONE 'Asia/Seoul'",
                         [me]).fetchone()["n"]
        if n >= MAX_FEEDBACK_PER_DAY:
            raise _error(429, "too_many", f"의견은 하루 {MAX_FEEDBACK_PER_DAY}번까지 보낼 수 있어요")
        conn.execute("INSERT INTO feedback (user_id, app_version, ease, intent, good, bad) VALUES (%s, %s, %s, %s, %s, %s)",
                     [me, app.version, body.ease, body.intent, body.good or None, body.bad or None])
        conn.commit()
        return {"saved": True}

    @app.get("/api/me/meals", response_model=list[Meal])
    def my_meals(conn: psycopg.Connection = Depends(get_conn), authorization: str | None = Header(None)):
        """내가 참여한 약속: 앞으로의 약속 전부 + 지난 약속 최근 20개.
        예약금·확정·식사 완료 상태와, 함께 먹은 사람별 내 평가를 함께 준다."""
        me = require_user(conn, authorization)
        mine = """ AND p.status <> 'cancelled'
                AND EXISTS (SELECT 1 FROM participants x WHERE x.post_id = p.id AND x.user_id = %s)"""
        posts = conn.execute(
            POST_SELECT + " WHERE p.meet_at >= now()" + mine + " ORDER BY p.meet_at", [me, me]
        ).fetchall() + conn.execute(
            POST_SELECT + " WHERE p.meet_at < now()" + mine + " ORDER BY p.meet_at DESC LIMIT 20", [me, me]
        ).fetchall()
        if not posts:
            return []
        ids = [p["id"] for p in posts]
        appts = {r["post_id"]: r for r in conn.execute(
            "SELECT post_id, status, completed_at FROM appointments WHERE post_id = ANY(%s)", [ids]
        ).fetchall()}
        deposits = {r["post_id"]: r for r in conn.execute(
            """SELECT post_id, count(*) FILTER (WHERE status = 'held') AS held,
                      max(status) FILTER (WHERE user_id = %s) AS mine
               FROM deposits WHERE post_id = ANY(%s) GROUP BY post_id""", [me, ids]
        ).fetchall()}
        now = datetime.now(timezone.utc)
        members: dict[int, list] = {i: [] for i in ids}
        for r in conn.execute(
            """SELECT pa.post_id, u.id::text AS user_id, u.nickname, u.emoji, u.department, u.grade, u.bapkg,
                      rt.delta, rt.status AS rating_status
               FROM participants pa
               JOIN users u ON u.id = pa.user_id
               LEFT JOIN ratings rt ON rt.post_id = pa.post_id AND rt.rater_id = %s AND rt.ratee_id = pa.user_id
               WHERE pa.post_id = ANY(%s) AND pa.user_id <> %s
               ORDER BY pa.joined_at""",
            [me, ids, me],
        ).fetchall():
            members[r["post_id"]].append({
                **{k: r[k] for k in ("user_id", "nickname", "emoji", "department", "grade", "bapkg")},
                "my_score": DELTA_SCORE[r["delta"]] if r["delta"] is not None else None,
                "my_rating_status": r["rating_status"],
            })
        return [{
            "post": _post(p),
            "is_past": p["meet_at"] < now,
            "appointment_status": appts.get(p["id"], {}).get("status"),
            "completed_at": appts.get(p["id"], {}).get("completed_at"),
            "my_deposit": deposits.get(p["id"], {}).get("mine"),
            "deposits_held": deposits.get(p["id"], {}).get("held", 0),
            "members": members[p["id"]],
        } for p in posts]

    def _lock_post_as_participant(conn, post_id: int, me: str) -> dict:
        post = conn.execute(
            """SELECT p.status, p.meet_at > now() AS is_future,
                      (SELECT count(*) FROM participants x WHERE x.post_id = p.id) AS joined,
                      EXISTS (SELECT 1 FROM participants x WHERE x.post_id = p.id AND x.user_id = %s) AS is_member
               FROM posts p WHERE p.id = %s FOR UPDATE""",
            [me, post_id],
        ).fetchone()
        if post is None:
            raise _error(404, "not_found", "모집글을 찾을 수 없습니다")
        if not post["is_member"]:
            raise _error(403, "not_participant", "이 약속의 참여자만 할 수 있어요")
        return post

    def _deposit_summary(conn, post_id: int, me: str) -> dict:
        return conn.execute(
            """SELECT a.post_id, a.status AS appointment_status, a.deposit_amount AS amount,
                      (SELECT status FROM deposits d WHERE d.post_id = a.post_id AND d.user_id = %s) AS my_deposit,
                      (SELECT count(*) FROM deposits d WHERE d.post_id = a.post_id AND d.status = 'held')::int
                        AS deposits_held,
                      (SELECT count(*) FROM participants x WHERE x.post_id = a.post_id)::int AS joined
               FROM appointments a WHERE a.post_id = %s""",
            [me, post_id],
        ).fetchone()

    @app.post("/api/posts/{post_id}/deposit", response_model=DepositSummary, status_code=201,
              responses={200: {"description": "이미 예치함"}, 401: {}, 403: {}, 404: {},
                         409: {"description": "past / closed"}})
    def hold_deposit(post_id: int, response: Response, conn: psycopg.Connection = Depends(get_conn),
                     authorization: str | None = Header(None)):
        """예약금 예치 기록. 약속 시각 전에, 참여자만. 실제 결제는 하지 않는다."""
        me = require_user(conn, authorization)
        post = _lock_post_as_participant(conn, post_id, me)
        if post["status"] == "cancelled":
            raise _error(409, "closed", "취소된 약속입니다")
        if not post["is_future"]:
            raise _error(409, "past", "약속 시간이 지나 예치할 수 없어요")
        conn.execute("INSERT INTO appointments (post_id) VALUES (%s) ON CONFLICT (post_id) DO NOTHING", [post_id])
        appt = conn.execute("SELECT status, deposit_amount FROM appointments WHERE post_id = %s",
                            [post_id]).fetchone()
        if appt["status"] not in ("pending_deposit", "confirmed"):
            raise _error(409, "closed", "이미 종료된 약속입니다")
        inserted = conn.execute(
            """INSERT INTO deposits (post_id, user_id, amount) VALUES (%s, %s, %s)
               ON CONFLICT (post_id, user_id) DO NOTHING RETURNING status""",
            [post_id, me, appt["deposit_amount"]],
        ).fetchone()
        if inserted is None:
            response.status_code = 200  # 이미 예치함 (같은 요청을 다시 보내도 결과가 같다)
        else:
            log_event(conn, "deposit_held", me, post_id, {"amount": appt["deposit_amount"]})
        summary = _deposit_summary(conn, post_id, me)
        conn.commit()
        return summary

    @app.post("/api/posts/{post_id}/confirm", response_model=DepositSummary,
              responses={401: {}, 403: {}, 404: {},
                         409: {"description": "past / closed / alone / waiting_deposits"}})
    def confirm_meeting(post_id: int, conn: psycopg.Connection = Depends(get_conn),
                        authorization: str | None = Header(None)):
        """약속 확정. 참여자 모두가 예치해야 한다. 확정하면 모집이 끝나(closed) 새 참여를 받지 않는다.

        모집글 행을 잠근 상태에서 '참여 인원 = 예치 인원'을 확인한다. 참여 트리거도 같은 행을 잠그므로,
        확인과 확정 사이에 누군가 새로 참여해 예치하지 않은 사람이 생기는 일은 없다.
        """
        me = require_user(conn, authorization)
        post = _lock_post_as_participant(conn, post_id, me)
        if post["status"] == "cancelled":
            raise _error(409, "closed", "취소된 약속입니다")
        appt = conn.execute("SELECT status FROM appointments WHERE post_id = %s", [post_id]).fetchone()
        if appt and appt["status"] == "confirmed":
            return _deposit_summary(conn, post_id, me)  # 이미 확정됨
        if appt and appt["status"] != "pending_deposit":
            raise _error(409, "closed", "이미 종료된 약속입니다")
        if not post["is_future"]:
            raise _error(409, "past", "약속 시간이 지나 확정할 수 없어요")
        if post["joined"] < 2:
            raise _error(409, "alone", "함께할 참여자가 아직 없어요")
        held = conn.execute(
            "SELECT count(*) AS n FROM deposits WHERE post_id = %s AND status = 'held'", [post_id]
        ).fetchone()["n"]
        if held < post["joined"]:
            raise _error(409, "waiting_deposits",
                         f"{post['joined'] - held}명이 아직 예약금을 예치하지 않았어요")
        conn.execute("UPDATE appointments SET status = 'confirmed', confirmed_at = now() WHERE post_id = %s",
                     [post_id])
        conn.execute("UPDATE posts SET status = 'closed' WHERE id = %s", [post_id])
        log_event(conn, "meeting_confirmed", me, post_id, {"joined": post["joined"]})
        summary = _deposit_summary(conn, post_id, me)
        conn.commit()
        return summary

    @app.post("/api/posts/{post_id}/complete",
              responses={401: {}, 403: {}, 404: {},
                         409: {"description": "not_yet / not_confirmed / alone / closed"}})
    def complete_meal(post_id: int, conn: psycopg.Connection = Depends(get_conn),
                      authorization: str | None = Header(None)):
        """식사 완료 확인. 확정된 약속만, 약속 시각 이후에, 참여자 중 한 명이 확인하면 completed가 되고
        예치된 예약금이 모두 반환된다. 다시 보내도 결과가 같다."""
        me = require_user(conn, authorization)
        post = _lock_post_as_participant(conn, post_id, me)
        if post["status"] == "cancelled":
            raise _error(409, "closed", "취소된 약속입니다")
        if post["is_future"]:
            raise _error(409, "not_yet", "약속 시간이 지난 뒤에 식사 완료를 확인할 수 있어요")
        if post["joined"] < 2:
            raise _error(409, "alone", "함께 식사한 참여자가 없어요")
        appt = conn.execute("SELECT status FROM appointments WHERE post_id = %s", [post_id]).fetchone()
        if appt is None or appt["status"] == "pending_deposit":
            raise _error(409, "not_confirmed", "예약금 예치와 약속 확정을 마친 약속만 식사 완료를 확인할 수 있어요")
        if appt["status"] not in ("confirmed", "completed"):  # no_show, cancelled
            raise _error(409, "closed", "이미 종료된 약속입니다")
        row = conn.execute(
            """UPDATE appointments SET status = 'completed', completed_at = COALESCE(completed_at, now())
               WHERE post_id = %s RETURNING status, completed_at""",
            [post_id],
        ).fetchone()
        conn.execute(
            "UPDATE deposits SET status = 'returned', returned_at = now() WHERE post_id = %s AND status = 'held'",
            [post_id],
        )
        if appt["status"] == "confirmed":  # 처음 완료할 때만 (다시 눌러도 한 번)
            log_event(conn, "meal_completed", me, post_id)
        conn.commit()
        return {"post_id": post_id, "status": row["status"], "completed_at": row["completed_at"]}

    @app.post("/api/posts/{post_id}/ratings", response_model=RatingOut, status_code=201,
              responses={400: {}, 401: {}, 403: {}, 404: {},
                         409: {"description": "not_completed / already_rated"}})
    def rate(post_id: int, body: RatingIn, conn: psycopg.Connection = Depends(get_conn),
             authorization: str | None = Header(None)):
        """같은 약속의 다른 참여자를 평가한다. (약속, 평가자, 대상)마다 한 번만 (ratings 기본키).

        낮은 평가(bad)는 바로 반영하지 않고 검토 대기로 둔다. 사용자 테스트에서 '단지 안 맞았을 뿐인
        상대를 낮게 평가하기 부담스럽다'는 의견이 있어, 한 번의 낮은 평가로 점수가 깎이지 않게 했다.
        """
        me = require_user(conn, authorization)
        ratee = str(body.ratee_id)
        if ratee == me:
            raise _error(400, "self", "자기 자신은 평가할 수 없습니다")
        _lock_post_as_participant(conn, post_id, me)
        # 게스트 계정은 몇 개든 만들 수 있어서, 인증하지 않은 사람이 평가하면 여러 계정으로
        # 남의 점수를 깎거나 내 점수를 올릴 수 있다. 인증한 사람만 평가한다.
        if not conn.execute("SELECT verified_at IS NOT NULL AS ok FROM users WHERE id = %s", [me]).fetchone()["ok"]:
            raise _error(403, "verify_required", "학교 인증을 한 사람만 평가할 수 있어요")
        is_member = conn.execute(
            "SELECT EXISTS (SELECT 1 FROM participants WHERE post_id = %s AND user_id = %s) AS ok",
            [post_id, ratee],
        ).fetchone()["ok"]
        if not is_member:
            raise _error(400, "invalid_ratee", "이 약속에 함께한 사람만 평가할 수 있어요")
        appt = conn.execute("SELECT status FROM appointments WHERE post_id = %s", [post_id]).fetchone()
        if appt is None or appt["status"] != "completed":
            raise _error(409, "not_completed", "식사 완료를 확인한 뒤에 평가할 수 있어요")

        delta = SCORE_DELTA[body.score]
        status = "pending_review" if delta < 0 else "applied"
        try:
            with conn.transaction():
                conn.execute(
                    """INSERT INTO ratings (post_id, rater_id, ratee_id, delta, status)
                       VALUES (%s, %s, %s, %s, %s)""",
                    [post_id, me, ratee, delta, status],
                )
        except psycopg.errors.UniqueViolation:
            raise _error(409, "already_rated", "이 약속에서 이미 평가한 사람이에요")
        if status == "applied" and delta != 0:
            bapkg = conn.execute(
                "UPDATE users SET bapkg = LEAST(100, GREATEST(0, bapkg + %s)) WHERE id = %s RETURNING bapkg",
                [delta, ratee],
            ).fetchone()["bapkg"]
        else:
            bapkg = conn.execute("SELECT bapkg FROM users WHERE id = %s", [ratee]).fetchone()["bapkg"]
        log_event(conn, "rating_submitted", me, post_id, {"score": body.score, "status": status})
        conn.commit()
        return {"post_id": post_id, "ratee_id": ratee, "score": body.score, "delta": delta,
                "status": status, "ratee_bapkg": bapkg}

    # --- 화면 이벤트 (4단계) ----------------------------------------------------

    @app.post("/api/events", status_code=202, responses={401: {}, 422: {}})
    def collect_events(body: ClientEventsIn, conn: psycopg.Connection = Depends(get_conn),
                       authorization: str | None = Header(None)):
        """화면 이벤트를 한 번에 최대 20개 받는다. 정해진 이름과 속성 키만 받고, 나머지는 422.
        게스트 토큰이 있으면 user_id도 붙인다 (없어도 기록한다: 계정을 만들기 전 방문도 퍼널의 일부다)."""
        rows: list[list[Any]] = []
        for e in body.events:
            if e.name not in CLIENT_EVENTS:
                raise _error(422, "unknown_event", f"받을 수 없는 이벤트 이름입니다: {e.name}")
            extra = set(e.props) - CLIENT_EVENTS[e.name]
            if extra:
                raise _error(422, "unknown_prop", f"{e.name}에 받을 수 없는 속성입니다: {sorted(extra)}")
            props = {k: (v[:40] if isinstance(v, str) else v) for k, v in e.props.items()}
            rows.append([e.name, str(body.visitor_id), e.post_id, json.dumps(props, ensure_ascii=False)])
        me = _optional_user(conn, authorization)
        with conn.cursor() as cur:
            cur.executemany(
                """INSERT INTO events (source, name, visitor_id, user_id, post_id, props)
                   SELECT 'client', %s, %s, %s, p.id, %s
                   FROM (SELECT %s::bigint AS id) q LEFT JOIN posts p ON p.id = q.id""",
                [[name, visitor, me, props, post_id] for name, visitor, post_id, props in rows],
            )
        conn.commit()
        return {"accepted": len(rows)}

    # 프론트엔드는 API와 같은 출처에서 제공한다 (CORS 설정 불필요).
    # API 라우트를 먼저 등록해야 /api/* 가 정적 파일에 가려지지 않는다.
    app.mount("/", StaticFiles(directory=ROOT / "frontend", html=True), name="frontend")
    return app


POST_SELECT = """
    SELECT p.id, p.title, p.description, p.place_text, p.meet_at, p.capacity, p.joined,
           p.match_type, p.status, p.topics,
           r.id AS restaurant_id, r.name AS restaurant_name,
           u.id::text AS host_id, u.nickname, u.school, u.verified_at IS NOT NULL AS verified, u.emoji, u.department, u.grade, u.bapkg,
           EXISTS (SELECT 1 FROM participants me
                   WHERE me.post_id = p.id AND me.user_id = %s::uuid) AS joined_by_me
    FROM post_summary p
    JOIN users u ON u.id = p.host_id
    LEFT JOIN restaurants r ON r.id = p.restaurant_id
"""


def _post(r: dict) -> dict:
    restaurant = {"id": r["restaurant_id"], "name": r["restaurant_name"]} if r["restaurant_id"] else None
    return {
        "id": r["id"],
        "title": r["title"],
        "description": r["description"],
        "place": r["restaurant_name"] or r["place_text"],
        "restaurant": restaurant,
        "meet_at": r["meet_at"],
        "capacity": r["capacity"],
        "joined": r["joined"],
        "match_type": r["match_type"],
        "status": r["status"],
        "topics": r["topics"],
        "host": {
            "id": r["host_id"], "nickname": r["nickname"], "school": r["school"], "verified": r["verified"], "emoji": r["emoji"],
            "department": r["department"], "grade": r["grade"], "bapkg": r["bapkg"],
        },
        "joined_by_me": r["joined_by_me"],
    }


app = create_app()
