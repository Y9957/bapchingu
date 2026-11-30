// frontend/tracker.js 단위 테스트. 실행: node --test "tests/frontend/*.test.mjs"
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';

const require = createRequire(import.meta.url);
const { createTracker } = require('../../frontend/tracker.js');

function fakeTimers() {
  const timers = [];
  return {
    setTimer: (fn) => { timers.push(fn); return timers.length; },
    clearTimer: () => {},
    fire: () => timers.splice(0).forEach((fn) => fn()),
    count: () => timers.length,
  };
}

test('이벤트를 모았다가 타이머가 끝나면 한 번에 보낸다', async () => {
  const sent = [];
  const t = fakeTimers();
  const tr = createTracker({ send: async (b) => sent.push(b), visitorId: 'v1', ...t });
  tr.track('app_opened');
  tr.track('tab_viewed', { props: { tab: 'find' } });
  tr.track('post_viewed', { postId: 7, props: { from: 'find' } });
  assert.equal(sent.length, 0);
  assert.equal(t.count(), 1); // 타이머는 하나만
  t.fire();
  await new Promise((r) => setImmediate(r));
  assert.deepEqual(sent, [{ visitor_id: 'v1', events: [
    { name: 'app_opened' },
    { name: 'tab_viewed', props: { tab: 'find' } },
    { name: 'post_viewed', post_id: 7, props: { from: 'find' } },
  ] }]);
});

test('이 기기에서 만든 글(음수 id)은 post_id를 보내지 않는다', async () => {
  const sent = [];
  const tr = createTracker({ send: async (b) => sent.push(b), visitorId: 'v', ...fakeTimers() });
  tr.track('post_viewed', { postId: -1 });
  await tr.flush();
  assert.deepEqual(sent[0].events, [{ name: 'post_viewed' }]);
});

test('최대 개수가 차면 바로 보내고, 묶음은 20개를 넘지 않는다', async () => {
  const sent = [];
  const tr = createTracker({ send: async (b) => sent.push(b), visitorId: 'v', maxBatch: 20, ...fakeTimers() });
  for (let i = 0; i < 25; i++) tr.track('app_opened');
  await tr.flush();
  assert.deepEqual(sent.map((b) => b.events.length), [20, 5]);
  assert.equal(tr.pending(), 0);
});

test('전송이 실패해도 예외가 밖으로 나가지 않는다', async () => {
  const tr = createTracker({ send: async () => { throw new Error('network'); }, visitorId: 'v', ...fakeTimers() });
  tr.track('app_opened');
  await assert.doesNotReject(tr.flush());
  assert.equal(tr.pending(), 0);
});

test('enabled=false (Do Not Track)면 아무것도 모으지 않는다', async () => {
  const sent = [];
  const tr = createTracker({ send: async (b) => sent.push(b), visitorId: 'v', enabled: false, ...fakeTimers() });
  tr.track('app_opened');
  await tr.flush();
  assert.equal(sent.length, 0);
});
