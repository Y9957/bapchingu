// frontend/adapter.js 단위 테스트. 실행: node --test "tests/frontend/*.test.mjs"
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';

const require = createRequire(import.meta.url);
const A = require('../../frontend/adapter.js');

// 2026-11-30(월) 14:00 KST
const NOW = new Date('2026-11-30T05:00:00Z');

const apiPost = (over = {}) => ({
  id: 7,
  title: '오늘 12시 분식 같이 먹을 사람!',
  description: '새로운 친구와 편하게 식사하고 싶어요.',
  place: '학교 앞 분식집',
  restaurant: null,
  meet_at: '2026-12-01T13:30:00+09:00',
  capacity: 4,
  joined: 3,
  match_type: 'group',
  status: 'open',
  topics: ['분식', '새 친구'],
  host: { id: 'u1', nickname: '현우', emoji: '👨🏻', department: '사회복지학과', grade: 3, bapkg: 75 },
  ...over,
});

test('kstParts는 브라우저 시간대와 무관하게 KST로 계산한다', () => {
  // UTC 15:30 = KST 다음날 00:30
  const p = A.kstParts('2026-11-30T15:30:00Z');
  assert.deepEqual([p.month, p.day, p.hour, p.minute, p.isoWeekday], [12, 1, 0, 30, 2]);
});

test('dayLabel: 오늘 / 내일 / 그 이후 날짜', () => {
  assert.equal(A.dayLabel('2026-11-30T18:00:00+09:00', NOW), '오늘');
  assert.equal(A.dayLabel('2026-12-01T12:00:00+09:00', NOW), '내일');
  assert.equal(A.dayLabel('2026-12-03T12:00:00+09:00', NOW), '12/3(목)');
});

test('dayLabel: KST 자정 경계 (UTC로는 같은 날이어도 KST로는 다음 날)', () => {
  const lateNight = new Date('2026-11-30T14:59:00Z'); // KST 11-30 23:59
  assert.equal(A.dayLabel('2026-11-30T15:01:00Z', lateNight), '내일'); // KST 12-01 00:01
});

test('slotOf는 시간표와 같은 형식(요일-시)을 만든다', () => {
  assert.equal(A.slotOf('2026-12-01T13:30:00+09:00'), '화-13');
  assert.equal(A.slotOf('2026-11-30T12:00:00+09:00'), '월-12');
});

test('toAppPost: 화면이 쓰는 필드로 변환', () => {
  const p = A.toAppPost(apiPost(), NOW);
  assert.equal(p.id, 7);
  assert.equal(p.who, '현우');
  assert.equal(p.dept, '사회복지학과 · 3학년');
  assert.equal(p.date, '내일');
  assert.equal(p.time, '13:30');
  assert.equal(p.kind, '점심');
  assert.equal(p.max, 4);
  assert.equal(p.joined, 3);
  assert.equal(p.demoRiceBase, 75);
  assert.equal(p.hostId, 'u1');
  assert.equal(p.mine, false);
  assert.equal(p.desc, '새로운 친구와 편하게 식사하고 싶어요.');
});

test('toAppPost: 16시 이후는 저녁, 빈 값은 기본값', () => {
  const p = A.toAppPost(apiPost({
    meet_at: '2026-11-30T18:00:00+09:00', place: null, description: null,
    host: { id: 'u2', nickname: '새', emoji: null, department: null, grade: null, bapkg: 50 },
  }), NOW);
  assert.equal(p.kind, '저녁');
  assert.equal(p.place, '장소 미정');
  assert.equal(p.desc, '');
  assert.equal(p.emoji, '🙂');
  assert.equal(p.dept, '학과 비공개');
});

test('toAppRestaurant: 원본 키를 id로 쓰고, 1인 가격 여부를 예산 필터 값으로 넘긴다', () => {
  const r = A.toAppRestaurant({
    id: 41, source_key: 'real-41', name: '삼겹살집', area: '경성대 주변', category: '고기',
    menu: '육즙가득 삼겹살 100g', price_krw: 10000, price_verified: true, price_per_person: false,
    source_url: 'https://example.com', status: 'active', votes: 0,
  });
  assert.equal(r.id, 'real-41');
  assert.equal(r.dbId, 41);
  assert.equal(r.food, '고기');
  assert.equal(r.emoji, '🥩');
  assert.equal(r.priceVerified, true);
  assert.equal(r.budgetEligible, false);
});

test('toAppRestaurant: 가격 미확인은 priceVerified=false', () => {
  const r = A.toAppRestaurant({
    id: 2, source_key: null, name: '알천', area: '경성대·부경대역', category: '한식', menu: null,
    price_krw: null, price_verified: false, price_per_person: false, source_url: null, status: 'active', votes: 0,
  });
  assert.equal(r.id, 'db-2');
  assert.equal(r.priceVerified, false);
  assert.equal(r.source, '');
});

test('meetAtFromForm: 오늘/내일 + 시각 -> KST ISO', () => {
  assert.equal(A.meetAtFromForm('오늘', '12:30', NOW), '2026-11-30T12:30:00+09:00');
  assert.equal(A.meetAtFromForm('내일', '18:00', NOW), '2026-12-01T18:00:00+09:00');
  const lastDay = new Date('2026-12-31T05:00:00Z'); // 연말 경계
  assert.equal(A.meetAtFromForm('내일', '12:00', lastDay), '2027-01-01T12:00:00+09:00');
});

test('mergePosts: 내가 만든 글을 앞에 두고, 인원은 서버 값을 그대로 쓴다', () => {
  const mine = { id: -1, mine: true, date: '오늘', meetAt: '2026-12-01T12:00:00+09:00', joined: 1, max: 2 };
  const stale = { id: 999, mine: false }; // 예전에 받은 서버 글은 버린다
  const posts = A.mergePosts(
    [apiPost({ id: 7, joined: 3, capacity: 4, joined_by_me: true }), apiPost({ id: 8, joined: 4, capacity: 4 })],
    [mine, stale], NOW,
  );
  assert.deepEqual(posts.map((p) => p.id), [-1, 7, 8]);
  assert.equal(posts[0].date, '내일'); // 저장된 '오늘'이 아니라 meetAt 기준으로 다시 계산
  assert.equal(posts[1].joined, 3);    // 화면에서 임의로 +1 하지 않는다
  assert.equal(posts[1].joinedByMe, true);
  assert.equal(posts[2].joinedByMe, false);
});

test('matchesFrom: 서버가 joined_by_me로 알려준 글만 내 매칭', () => {
  const ids = A.matchesFrom([
    apiPost({ id: 7, joined_by_me: true }), apiPost({ id: 8, joined_by_me: false }), apiPost({ id: 9 }),
  ]);
  assert.deepEqual(ids, [7]);
});

test('toAppMeal: 지난 약속 = 모집글 모양 + 식사 완료 여부 + 함께 먹은 사람', () => {
  const m = A.toAppMeal({
    post: apiPost({ id: 5, meet_at: '2026-11-29T12:00:00+09:00', joined_by_me: true }),
    appointment_status: 'completed',
    completed_at: '2026-11-29T13:30:00+09:00',
    members: [
      { user_id: 'h', nickname: '현우', emoji: null, department: '사회복지학과', grade: 3, bapkg: 75,
        my_score: 'bad', my_rating_status: 'pending_review' },
      { user_id: 'g', nickname: '가은', emoji: '🧑🏻', department: null, grade: null, bapkg: 50,
        my_score: null, my_rating_status: null },
    ],
  }, NOW);
  assert.equal(m.id, 5);
  assert.equal(m.past, true);
  assert.equal(m.date, '11/29(일)');
  assert.equal(m.meal.completed, true);
  assert.deepEqual(m.meal.members.map((u) => [u.userId, u.emoji, u.dept, u.myScore, u.myRatingStatus]), [
    ['h', '🙂', '사회복지학과 · 3학년', 'bad', 'pending_review'],
    ['g', '🧑🏻', '학과 비공개', null, null],
  ]);
  assert.equal(A.toAppMeal({ post: apiPost(), appointment_status: null, members: [] }, NOW).meal.completed, false);
});

test('toAppMeal: 앞으로의 약속은 예약금·확정 상태를 담는다', () => {
  const m = A.toAppMeal({
    post: apiPost({ id: 6, status: 'open' }), is_past: false,
    appointment_status: 'pending_deposit', completed_at: null, my_deposit: 'held', deposits_held: 1, members: [],
  }, NOW);
  assert.equal(m.past, false);
  assert.deepEqual([m.meal.status, m.meal.confirmed, m.meal.completed, m.meal.myDeposit, m.meal.depositsHeld],
    ['pending_deposit', false, false, 'held', 1]);
  const c = A.toAppMeal({ post: apiPost(), is_past: false, appointment_status: 'confirmed', members: [] }, NOW);
  assert.equal(c.meal.confirmed, true);
  assert.equal(c.meal.myDeposit, null);
});

test('isOpen: 자리가 있고 모집 중일 때만 참여 가능 (확정된 글은 자리가 남아도 불가)', () => {
  assert.equal(A.isOpen({ joined: 2, max: 4, status: 'open' }), true);
  assert.equal(A.isOpen({ joined: 4, max: 4, status: 'full' }), false);
  assert.equal(A.isOpen({ joined: 2, max: 4, status: 'closed' }), false);
  assert.equal(A.isOpen({ joined: 1, max: 2, mine: true }), true); // 이 기기에서 만든 글은 status가 없다
});
