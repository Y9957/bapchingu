"""밥친구 API (2단계 읽기 + 3단계 참여).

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

평가·예약금 쓰기 API는 아직 없다 (README의 3단계 순서 참고).
"""
import hashlib
import os
import secrets
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Literal
from uuid import UUID

import psycopg
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from pydantic import BaseModel, Field

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DATABASE_URL = "postgresql://bap:bap@localhost:5432/bapchingu"

PostStatus = Literal["open", "full", "closed", "cancelled"]


# --- 응답 모델 ---------------------------------------------------------------
# 이메일 같은 개인정보 컬럼은 모델에 없으므로 응답에 절대 섞이지 않는다.

class Host(BaseModel):
    id: str
    nickname: str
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


class GuestIn(BaseModel):
    nickname: str = Field(min_length=1, max_length=20)
    department: str | None = Field(None, max_length=40)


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


# --- DB 연결 -----------------------------------------------------------------

def _configure(conn: psycopg.Connection) -> None:
    conn.execute("SET TIME ZONE 'Asia/Seoul'")
    conn.commit()


def create_app(database_url: str | None = None) -> FastAPI:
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

    app = FastAPI(title="밥친구 API", version="0.3.0", lifespan=lifespan)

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
        me = _optional_user(conn, authorization)
        where, params = ["NOT " + BLOCKED_HOST], [me, me]
        if status:
            where.append("p.status = %s")
            params.append(status)
        else:
            where.append("p.status IN ('open', 'full')")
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

    # --- 쓰기 (3단계) --------------------------------------------------------

    @app.post("/api/guests", response_model=GuestOut, status_code=201)
    def create_guest(body: GuestIn, conn: psycopg.Connection = Depends(get_conn)):
        """학교 인증 전 단계의 익명 계정. 이메일 등 개인정보는 받지 않는다."""
        token = secrets.token_urlsafe(32)
        user = conn.execute(
            """INSERT INTO users (nickname, emoji, department) VALUES (%s, '🙂', %s)
               RETURNING id::text AS id, nickname""",
            [body.nickname.strip(), (body.department or "").strip() or None],
        ).fetchone()
        conn.execute("INSERT INTO sessions (token_hash, user_id) VALUES (%s, %s)",
                     [_hash_token(token), user["id"]])
        conn.commit()
        return {"user_id": user["id"], "nickname": user["nickname"], "token": token}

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
        conn.execute("DELETE FROM blocks WHERE user_id = %s AND blocked_id = %s", [me, str(user_id)])
        conn.commit()
        return Response(status_code=204)

    # 프론트엔드는 API와 같은 출처에서 제공한다 (CORS 설정 불필요).
    # API 라우트를 먼저 등록해야 /api/* 가 정적 파일에 가려지지 않는다.
    app.mount("/", StaticFiles(directory=ROOT / "frontend", html=True), name="frontend")
    return app


POST_SELECT = """
    SELECT p.id, p.title, p.description, p.place_text, p.meet_at, p.capacity, p.joined,
           p.match_type, p.status, p.topics,
           r.id AS restaurant_id, r.name AS restaurant_name,
           u.id::text AS host_id, u.nickname, u.emoji, u.department, u.grade, u.bapkg,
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
            "id": r["host_id"], "nickname": r["nickname"], "emoji": r["emoji"],
            "department": r["department"], "grade": r["grade"], "bapkg": r["bapkg"],
        },
        "joined_by_me": r["joined_by_me"],
    }


app = create_app()
