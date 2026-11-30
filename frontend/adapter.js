/*
 * API 응답(DB 모양)을 기존 화면 코드가 쓰는 객체 모양(v4.4 프로토타입)으로 바꾼다.
 *
 * 화면 코드(index.html)는 { who, dept, date: '오늘', time: '12:30', max, ... } 모양을 쓰고,
 * API는 { host: {...}, meet_at: '2026-12-01T12:30:00+09:00', capacity, ... } 를 준다.
 * 이 변환을 순수 함수로 따로 둬서 화면 없이 Node 테스트(tests/frontend)로 검증한다.
 *
 * 날짜·요일·시간 계산은 브라우저 시간대와 무관하게 항상 한국 시간(KST, UTC+9) 기준이다.
 */
(function (root, factory) {
  if (typeof module === 'object' && module.exports) module.exports = factory();
  else root.BapAdapter = factory();
})(typeof self !== 'undefined' ? self : this, function () {
  'use strict';

  const KST_OFFSET_MS = 9 * 60 * 60 * 1000;
  const DAY_NAMES = ['월', '화', '수', '목', '금', '토', '일']; // ISO 요일 1~7
  const FOOD_EMOJI = { 한식: '🍚', 일식: '🍱', 중식: '🥟', 양식: '🍝', 고기: '🥩', 분식: '🍙' };
  const RESTAURANT_DESC = '실제 식당명 기반 · 방문 전 위치와 영업정보 확인';
  const pad = (n) => String(n).padStart(2, '0');

  /** 시각(ISO 문자열 또는 Date)을 KST 기준 날짜·요일·시·분으로 나눈다. */
  function kstParts(value) {
    const ms = new Date(value).getTime();
    if (Number.isNaN(ms)) throw new Error('잘못된 시각: ' + value);
    const d = new Date(ms + KST_OFFSET_MS); // UTC 메서드로 읽으면 KST 값이 나온다
    return {
      year: d.getUTCFullYear(),
      month: d.getUTCMonth() + 1,
      day: d.getUTCDate(),
      isoWeekday: ((d.getUTCDay() + 6) % 7) + 1,
      hour: d.getUTCHours(),
      minute: d.getUTCMinutes(),
      dayNumber: Math.floor((ms + KST_OFFSET_MS) / 86400000), // KST 기준 날짜 번호 (날짜 차이 계산용)
    };
  }

  /** '오늘' / '내일' / '12/4(목)' */
  function dayLabel(meetAt, now) {
    const m = kstParts(meetAt);
    const diff = m.dayNumber - kstParts(now).dayNumber;
    if (diff === 0) return '오늘';
    if (diff === 1) return '내일';
    return `${m.month}/${m.day}(${DAY_NAMES[m.isoWeekday - 1]})`;
  }

  /** 공강 슬롯 키. 시간표(data.schedule)와 같은 형식: '화-13' */
  function slotOf(meetAt) {
    const m = kstParts(meetAt);
    return DAY_NAMES[m.isoWeekday - 1] + '-' + m.hour;
  }

  /** 화면에서 새로 만든 모집글('오늘'/'내일' + '12:30')의 절대 시각 (KST, ISO 문자열) */
  function meetAtFromForm(label, hhmm, now) {
    const n = kstParts(now);
    const [h, min] = String(hhmm).split(':').map(Number);
    const plus = label === '내일' ? 1 : 0;
    // KST 자정 기준으로 계산한 뒤 UTC로 되돌린다
    const utcMs = Date.UTC(n.year, n.month - 1, n.day + plus, h, min) - KST_OFFSET_MS;
    const k = kstParts(utcMs);
    return `${k.year}-${pad(k.month)}-${pad(k.day)}T${pad(k.hour)}:${pad(k.minute)}:00+09:00`;
  }

  function deptLabel(host) {
    const dept = host.department || '학과 비공개';
    return host.grade ? `${dept} · ${host.grade}학년` : dept;
  }

  /** API 모집글 -> 화면용 모집글 */
  function toAppPost(p, now) {
    const m = kstParts(p.meet_at);
    return {
      id: p.id,
      who: p.host.nickname,
      emoji: p.host.emoji || '🙂',
      dept: deptLabel(p.host),
      title: p.title,
      date: dayLabel(p.meet_at, now),
      time: `${pad(m.hour)}:${pad(m.minute)}`,
      meetAt: p.meet_at,
      place: p.place || '장소 미정',
      kind: m.hour >= 16 ? '저녁' : '점심',
      max: p.capacity,
      joined: p.joined,
      topics: p.topics || [],
      desc: p.description || '',
      demoRiceBase: p.host.bapkg,
      status: p.status,
      joinedByMe: !!p.joined_by_me,
      hostId: p.host.id, // 차단은 이 id로 한다
      mine: false,
    };
  }

  /** API 맛집 -> 화면용 맛집. id는 원본 키(real-1)를 써서 이 기기의 투표 기록과 이어지게 한다. */
  function toAppRestaurant(r) {
    return {
      id: r.source_key || 'db-' + r.id,
      dbId: r.id,
      name: r.name,
      area: r.area,
      food: r.category,
      price: r.price_krw,
      menu: r.menu,
      desc: RESTAURANT_DESC,
      votes: r.votes,
      emoji: FOOD_EMOJI[r.category] || '🍽️',
      source: r.source_url || '',
      priceVerified: r.price_verified && r.price_krw != null,
      budgetEligible: r.price_per_person,
    };
  }

  /**
   * API 모집글과 이 기기에서 만든 모집글(mine)을 합친다.
   * 참여 인원은 서버 값 그대로 쓴다 (3단계부터 참여가 서버에 저장된다).
   */
  function mergePosts(apiPosts, localPosts, now) {
    const mine = (localPosts || []).filter((p) => p.mine).map((p) => ({
      ...p,
      date: p.meetAt ? dayLabel(p.meetAt, now) : p.date,
    }));
    return [...mine, ...apiPosts.map((raw) => toAppPost(raw, now))];
  }

  /** GET /api/me/meals 항목 -> 화면용 내 약속 (모집글 모양 + 예약금·확정·식사 완료 상태 + 함께 먹은 사람) */
  function toAppMeal(m, now) {
    return {
      ...toAppPost(m.post, now),
      past: m.is_past !== false,
      meal: {
        status: m.appointment_status || null, // null / pending_deposit / confirmed / completed
        confirmed: m.appointment_status === 'confirmed' || m.appointment_status === 'completed',
        completed: m.appointment_status === 'completed',
        myDeposit: m.my_deposit || null,
        depositsHeld: m.deposits_held || 0,
        members: (m.members || []).map((u) => ({
          userId: u.user_id,
          nickname: u.nickname,
          emoji: u.emoji || '🙂',
          dept: deptLabel(u),
          bapkg: u.bapkg,
          myScore: u.my_score,
          myRatingStatus: u.my_rating_status,
        })),
      },
    };
  }

  /** 지금 참여할 수 있는 글인가. 확정돼 모집이 끝난(closed) 글은 자리가 남아도 참여할 수 없다. */
  function isOpen(p) {
    return p.joined < p.max && (!p.status || p.status === 'open');
  }

  /** 내가 참여한 글 id 목록 = 서버가 joined_by_me로 알려준 글 */
  function matchesFrom(apiPosts) {
    return apiPosts.filter((p) => p.joined_by_me).map((p) => p.id);
  }

  return { kstParts, dayLabel, slotOf, meetAtFromForm, toAppPost, toAppRestaurant, mergePosts, matchesFrom, toAppMeal, isOpen };
});
