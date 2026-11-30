-- 퍼널: 최근 30일 동안 각 단계에 도달한 방문자 수.
-- 실행: docker compose exec -T db psql -U bap -d bapchingu -f /db/funnel.sql
--
-- 방문자 = events.visitor_id (브라우저가 만든 무작위 UUID). 없으면 user_id로 대신한다.
-- 단계별 '도달 인원'을 센다. 앞 단계를 거쳤는지는 따지지 않는다
-- (예: QR로 바로 들어와 참여한 사람도 3단계에 센다).
-- 약속 확정과 식사 완료는 참여자 중 한 명만 누르므로, '내가 참여한 약속이 확정/완료됐는가'로 센다.

WITH ev AS (
  SELECT coalesce(visitor_id::text, 'user:' || user_id::text) AS who, name, post_id
  FROM events
  WHERE occurred_at >= now() - interval '30 days'
),
joined AS (SELECT DISTINCT who, post_id FROM ev WHERE name = 'post_joined'),
confirmed_posts AS (SELECT DISTINCT post_id FROM ev WHERE name = 'meeting_confirmed'),
completed_posts AS (SELECT DISTINCT post_id FROM ev WHERE name = 'meal_completed'),
steps AS (
            SELECT 1 AS step, '앱 열기' AS label,     count(DISTINCT who) AS visitors FROM ev WHERE name = 'app_opened'
  UNION ALL SELECT 2, '모집글 상세 보기',              count(DISTINCT who) FROM ev WHERE name = 'post_viewed'
  UNION ALL SELECT 3, '참여',                          count(DISTINCT who) FROM joined
  UNION ALL SELECT 4, '예약금 예치',                   count(DISTINCT who) FROM ev WHERE name = 'deposit_held'
  UNION ALL SELECT 5, '약속 확정',                     count(DISTINCT j.who) FROM joined j JOIN confirmed_posts USING (post_id)
  UNION ALL SELECT 6, '식사 완료',                     count(DISTINCT j.who) FROM joined j JOIN completed_posts USING (post_id)
  UNION ALL SELECT 7, '평가',                          count(DISTINCT who) FROM ev WHERE name = 'rating_submitted'
)
SELECT step AS 단계, label AS 이름, visitors AS 방문자,
       round(100.0 * visitors / nullif(first_value(visitors) OVER (ORDER BY step), 0), 1) AS 전체대비_pct,
       round(100.0 * visitors / nullif(lag(visitors) OVER (ORDER BY step), 0), 1)        AS 이전단계대비_pct
FROM steps
ORDER BY step;
