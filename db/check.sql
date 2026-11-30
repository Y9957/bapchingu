-- 적재 후 확인용 쿼리. psql -f db/check.sql 로 실행한다.

-- 1) 건수
SELECT 'posts' AS t, count(*) FROM posts
UNION ALL SELECT 'participants', count(*) FROM participants
UNION ALL SELECT 'restaurants', count(*) FROM restaurants
UNION ALL SELECT 'users', count(*) FROM users;

-- 2) 참여 인원이 정원을 넘는 글은 없어야 한다 (0행이 정상)
SELECT id, title, capacity, joined FROM post_summary WHERE joined > capacity;

-- 3) 맛집 데이터 품질
SELECT area,
       count(*)                                   AS 식당수,
       count(*) FILTER (WHERE price_krw IS NULL)  AS 가격미확인,
       round(avg(price_krw))                      AS 평균가격
FROM restaurants GROUP BY area ORDER BY area;

-- 4) 공강 매칭: '새내기 복학생'의 공강과 시작 시간이 겹치는 앞으로의 모집글
WITH me AS (SELECT id FROM users WHERE nickname = '새내기 복학생' AND is_demo LIMIT 1)
SELECT p.id, p.title,
       to_char(p.meet_at AT TIME ZONE 'Asia/Seoul', 'MM-DD Dy HH24:MI') AS 약속,
       p.joined || '/' || p.capacity AS 인원,
       EXISTS (
         SELECT 1 FROM free_slots f, me
         WHERE f.user_id = me.id
           AND f.weekday = EXTRACT(ISODOW FROM p.meet_at AT TIME ZONE 'Asia/Seoul')
           AND f.hour    = EXTRACT(HOUR   FROM p.meet_at AT TIME ZONE 'Asia/Seoul')
       ) AS 공강일치
FROM post_summary p
WHERE p.status = 'open' AND p.meet_at > now()
ORDER BY 공강일치 DESC, p.meet_at
LIMIT 15;
