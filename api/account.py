"""내 계정과 기록 삭제. 호출한 쪽이 커밋한다. 중간에 실패하면 아무것도 지워지지 않는다.

- 확정 전인 내 글은 취소하고, 참여만 한 확정 전 약속에서는 빠진다 (자리가 다시 열린다).
- 다른 사람과 함께한 약속과 평가는 상대의 기록이기도 해서 남기되, 나는 '탈퇴한 사용자'로 바꾸고 내가 쓴 글은 지운다.
- 확정한 약속이 아직 남아 있으면 상대가 곤란해지므로 약속 시각이 지난 뒤에 지운다 (글은 최대 14일 뒤까지만 올릴 수 있다).
"""
from __future__ import annotations

import psycopg

DELETED_NAME = "탈퇴한 사용자"


class ConfirmedMeeting(Exception):
    pass


class Busy(Exception):
    pass


MY_POSTS = """SELECT p.id, p.host_id = %(me)s::uuid AS hosting, p.status, p.meet_at > now() AS upcoming
              FROM posts p WHERE p.host_id = %(me)s::uuid
                 OR EXISTS (SELECT 1 FROM participants pa WHERE pa.post_id = p.id AND pa.user_id = %(me)s::uuid)
              ORDER BY p.id"""


def delete(conn: psycopg.Connection, me: str) -> None:
    q = {"me": me}
    # 잠금 순서는 글 -> 사람. 평가와 참여도 이 순서라 서로 기다리다 멈추지 않는다.
    locked = {r["id"] for r in conn.execute(MY_POSTS + " FOR UPDATE OF p", q)}
    conn.execute("SELECT 1 FROM users WHERE id = %(me)s FOR UPDATE", q)
    posts = conn.execute(MY_POSTS, q).fetchall()
    if not {p["id"] for p in posts} <= locked:
        raise Busy   # 잠그는 사이에 새 약속이 생겼다
    if any(p["status"] == "closed" and p["upcoming"] for p in posts):
        raise ConfirmedMeeting

    for p in posts:
        if not p["upcoming"] or p["status"] == "cancelled":
            continue
        one = {"post": p["id"], **q}
        if p["hosting"]:
            conn.execute("UPDATE posts SET status = 'cancelled' WHERE id = %(post)s", one)
            conn.execute("UPDATE appointments SET status = 'cancelled' WHERE post_id = %(post)s", one)
            conn.execute("UPDATE deposits SET status = 'returned', returned_at = now() "
                         "WHERE post_id = %(post)s AND status = 'held'", one)
        else:
            conn.execute("DELETE FROM participants WHERE post_id = %(post)s AND user_id = %(me)s", one)
            conn.execute("UPDATE posts SET status = 'open' WHERE id = %(post)s AND status = 'full'", one)

    # 나 말고 참여한 사람이 없는 내 글은 통째로, 있으면 내가 쓴 글만 지운다
    conn.execute("""DELETE FROM posts p WHERE p.host_id = %(me)s AND NOT EXISTS (
                      SELECT 1 FROM participants pa WHERE pa.post_id = p.id AND pa.user_id <> %(me)s)""", q)
    conn.execute("""UPDATE posts SET title = '삭제된 글', description = NULL, place_text = NULL, topics = '{}'
                    WHERE host_id = %(me)s""", q)

    # 이용 기록: 내 계정으로 남은 것과, 같은 방문자 번호로 남은 것
    conn.execute("""DELETE FROM events WHERE user_id = %(me)s OR visitor_id IN (
                      SELECT visitor_id FROM events WHERE user_id = %(me)s AND visitor_id IS NOT NULL)""", q)
    # 나만 추천했고 아직 검토하지 않은 맛집 후보도 지운다
    conn.execute("""DELETE FROM restaurants r WHERE r.status = 'suggested' AND r.source_key LIKE 'user:%%'
                      AND EXISTS (SELECT 1 FROM restaurant_reports x WHERE x.restaurant_id = r.id AND x.user_id = %(me)s)
                      AND NOT EXISTS (SELECT 1 FROM restaurant_reports x
                                      WHERE x.restaurant_id = r.id AND x.user_id IS DISTINCT FROM %(me)s::uuid)
                      AND NOT EXISTS (SELECT 1 FROM posts p WHERE p.restaurant_id = r.id)""", q)
    for table, column in (("restaurant_reports", "user_id"), ("feedback", "user_id"), ("messages", "sender_id"),
                          ("reports", "reporter_id"), ("free_slots", "user_id"), ("restaurant_votes", "user_id")):
        conn.execute(f"DELETE FROM {table} WHERE {column} = %(me)s", q)
    conn.execute("DELETE FROM blocks WHERE %(me)s::uuid IN (user_id, blocked_id)", q)
    conn.execute("DELETE FROM saved_friends WHERE %(me)s::uuid IN (user_id, friend_id)", q)
    conn.execute("DELETE FROM sessions WHERE user_id = %(me)s", q)

    gone = conn.execute("""DELETE FROM users WHERE id = %(me)s
                             AND NOT EXISTS (SELECT 1 FROM posts WHERE host_id = %(me)s)
                             AND NOT EXISTS (SELECT 1 FROM participants WHERE user_id = %(me)s)
                             AND NOT EXISTS (SELECT 1 FROM ratings WHERE %(me)s::uuid IN (rater_id, ratee_id))
                             AND NOT EXISTS (SELECT 1 FROM reports WHERE target_id = %(me)s)""", q).rowcount
    if not gone:
        conn.execute("""UPDATE users SET nickname = %(name)s, email = NULL, school = NULL, emoji = NULL, department = NULL,
                          grade = NULL, bapkg = 50, verified_at = NULL, verified_hash = NULL WHERE id = %(me)s""",
                     {**q, "name": DELETED_NAME})
