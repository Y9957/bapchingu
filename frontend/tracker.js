/*
 * 화면 이벤트 수집기 (4단계). POST /api/events 로 모아서 보낸다.
 *
 * - 이벤트를 큐에 쌓았다가 flushDelayMs 뒤 또는 maxBatch개가 차면 한 번에 보낸다.
 * - 보내기에 실패해도 앱 동작에는 영향을 주지 않는다 (해당 묶음은 버린다).
 * - enabled=false면 아무것도 모으지 않는다 (브라우저의 Do Not Track 설정을 따른다).
 * 화면 코드와 분리한 순수 모듈이라 Node로 테스트한다 (tests/frontend/tracker.test.mjs).
 */
(function (root, factory) {
  if (typeof module === 'object' && module.exports) module.exports = factory();
  else root.BapTracker = factory();
})(typeof self !== 'undefined' ? self : this, function () {
  'use strict';

  function createTracker(options) {
    const {
      send,                      // async (body) => void : 실제 전송 함수
      visitorId,
      enabled = true,
      flushDelayMs = 2000,
      maxBatch = 20,             // 서버가 한 번에 받는 최대 개수와 같다
      setTimer = setTimeout,
      clearTimer = clearTimeout,
    } = options;
    let queue = [];
    let timer = null;

    function track(name, opts = {}) {
      if (!enabled) return;
      const event = { name };
      if (Number.isInteger(opts.postId) && opts.postId > 0) event.post_id = opts.postId;
      if (opts.props && Object.keys(opts.props).length) event.props = opts.props;
      queue.push(event);
      if (queue.length >= maxBatch) flush();
      else if (timer === null) timer = setTimer(flush, flushDelayMs);
    }

    async function flush() {
      if (timer !== null) {
        clearTimer(timer);
        timer = null;
      }
      while (queue.length) {
        const batch = queue.splice(0, maxBatch);
        try {
          await send({ visitor_id: visitorId, events: batch });
        } catch (e) {
          // 기록 실패는 사용자에게 보이지 않게 넘긴다
        }
      }
    }

    return { track, flush, pending: () => queue.length };
  }

  return { createTracker };
});
