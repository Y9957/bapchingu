"""공개 배포용 요청 제한. RATE_LIMIT=1일 때만 켠다.

- 접속 주소(IP)별 제한과 서버 전체 제한을 함께 둔다. X-Forwarded-For는 보내는 쪽이 꾸밀 수 있어서
  Render 앞단(Cloudflare)이 붙이는 CF-Connecting-IP를 먼저 쓴다. 이 값을 꾸며 보내면 앞단이 403으로 거절한다.
  앞단이 없는 환경에서는 꾸밀 수 있으므로 서버 전체 제한을 함께 둔다.
- 같은 와이파이를 쓰는 학생들은 IP가 같으므로 IP별 제한은 넉넉하게 둔다.
- 기록은 메모리에만 있고 저장하지 않는다. 서버가 다시 시작되면 사라지므로, 정확한 차단이 아니라 폭주를 막는 용도다.
"""
from __future__ import annotations

import time
from collections import deque

from fastapi import Request
from fastapi.responses import JSONResponse

MAX_BODY = 32 * 1024
MAX_KEYS = 5000   # 기억하는 주소 수의 상한 (꾸민 주소로 메모리를 채우지 못하게)

# 이름: (몇 초 동안, IP별 최대, 전체 최대)
RULES = {
    "guest": (3600, 30, 300),
    "event": (60, 120, 1200),
    "write": (60, 60, 600),
}


def rule_for(method: str, path: str) -> str | None:
    if method not in ("POST", "PUT", "PATCH", "DELETE") or not path.startswith("/api/"):
        return None
    return {"/api/guests": "guest", "/api/events": "event"}.get(path.rstrip("/"), "write")


class Limiter:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.hits: dict[tuple[str, str], deque] = {}

    def _recent(self, key, window) -> deque:
        q = self.hits.get(key)
        if q is None:
            q = self.hits[key] = deque()
        edge = self.clock() - window
        while q and q[0] <= edge:
            q.popleft()
        return q

    def allow(self, rule: str, ip: str) -> bool:
        window, per_ip, total = RULES[rule]
        if len(self.hits) > MAX_KEYS:
            self._sweep()
        everyone = self._recent((rule, "*"), window)
        mine = self._recent((rule, ip), window)
        if len(mine) >= per_ip or len(everyone) >= total:
            return False
        now = self.clock()
        mine.append(now)
        everyone.append(now)
        return True

    def _sweep(self) -> None:
        now = self.clock()
        for key in [k for k, q in self.hits.items() if k[1] != "*" and (not q or q[-1] <= now - RULES[k[0]][0])]:
            del self.hits[key]
        # 그래도 많으면 오래 쓰지 않은 주소부터 잊는다 (전체 제한은 계속 남는다)
        extra = len(self.hits) - MAX_KEYS
        if extra > 0:
            old = sorted((k for k in self.hits if k[1] != "*"), key=lambda k: self.hits[k][-1])
            for key in old[:extra]:
                del self.hits[key]


def client_ip(request: Request) -> str:
    edge = request.headers.get("cf-connecting-ip", "").strip()
    forwarded = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
    return (edge or forwarded or (request.client.host if request.client else "unknown"))[:64]


def _refuse(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"detail": {"code": code, "message": message}})


def install(app, limiter: Limiter | None = None) -> None:
    limiter = limiter or Limiter()

    @app.middleware("http")
    async def limit(request: Request, call_next):
        rule = rule_for(request.method, request.url.path)
        if rule:
            # 본문 길이를 모르는 요청은 받지 않는다 (읽어 봐야 크기를 알 수 있어서)
            if "transfer-encoding" in request.headers:
                return _refuse(411, "length_required", "본문 길이가 필요합니다")
            length = request.headers.get("content-length", "0")
            if not length.isdigit() or int(length) > MAX_BODY:
                return _refuse(413, "too_large", "보낸 내용이 너무 커요")
            if not limiter.allow(rule, client_ip(request)):
                return _refuse(429, "rate_limited", "요청이 많아요. 잠시 후 다시 시도해 주세요")
        return await call_next(request)
