"""밥친구 읽기 API (2단계).

실행:
    uvicorn api.main:app --reload
    -> http://localhost:8000          프론트엔드 (frontend/index.html)
    -> http://localhost:8000/docs     API 문서 (자동 생성)

엔드포인트:
    GET /api/health              DB 연결 확인
    GET /api/posts               모집글 목록 (기본: 앞으로의 약속 중 모집 중·마감)
    GET /api/posts/{post_id}     모집글 하나
    GET /api/restaurants         맛집 목록 (지역·음식·1인 예산 필터)

쓰기(참여, 예약금, 평가)는 3단계 범위라 아직 없다.
"""
import os
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Literal

import psycopg
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from pydantic import BaseModel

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

    app = FastAPI(title="밥친구 API", version="0.2.0", lifespan=lifespan)

    def get_conn(request: Request):
        with request.app.state.pool.connection() as conn:
            yield conn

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
    ):
        where, params = [], []
        if status:
            where.append("p.status = %s")
            params.append(status)
        else:
            where.append("p.status IN ('open', 'full')")
        if upcoming:
            where.append("p.meet_at >= now()")
        sql = POST_SELECT + " WHERE " + " AND ".join(where) + " ORDER BY p.meet_at, p.id LIMIT %s OFFSET %s"
        rows = conn.execute(sql, [*params, limit, offset]).fetchall()
        return [_post(r) for r in rows]

    @app.get("/api/posts/{post_id}", response_model=Post)
    def get_post(post_id: int, conn: psycopg.Connection = Depends(get_conn)):
        row = conn.execute(POST_SELECT + " WHERE p.id = %s", [post_id]).fetchone()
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

    # 프론트엔드는 API와 같은 출처에서 제공한다 (CORS 설정 불필요).
    # API 라우트를 먼저 등록해야 /api/* 가 정적 파일에 가려지지 않는다.
    app.mount("/", StaticFiles(directory=ROOT / "frontend", html=True), name="frontend")
    return app


POST_SELECT = """
    SELECT p.id, p.title, p.description, p.place_text, p.meet_at, p.capacity, p.joined,
           p.match_type, p.status, p.topics,
           r.id AS restaurant_id, r.name AS restaurant_name,
           u.id::text AS host_id, u.nickname, u.emoji, u.department, u.grade, u.bapkg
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
    }


app = create_app()
