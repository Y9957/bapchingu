"""README 화면 캡처: 실행 중인 앱(http://localhost:8000)을 Playwright로 조작해 docs/images/에 저장한다.

    pip install playwright pillow && playwright install chromium
    uvicorn api.main:app --port 8000          # 다른 창에서
    python scripts/demo/screenshots.py

앱을 실제로 조작한다 (게스트 생성, 모집글 참여, 예약금 예치, 가격 제보). 개발용 DB에서만 돌리고,
끝나면 python scripts/load_seed.py 등으로 데이터를 정리한다.
"""
import io
import os
from pathlib import Path

from PIL import Image
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "docs" / "images"
BASE = os.environ.get("BASE_URL", "http://localhost:8000")


def save(page, name: str) -> None:
    page.evaluate("document.querySelectorAll('.toast').forEach(t => t.remove())")
    png = page.screenshot()
    img = Image.open(io.BytesIO(png)).convert("RGB")
    img.save(OUT / f"{name}.jpg", quality=85, optimize=True)
    print(f"saved docs/images/{name}.jpg {img.size}")


def wait(page, ms=600):
    page.wait_for_timeout(ms)


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": 390, "height": 844}, device_scale_factor=2, locale="ko-KR")
        page.on("dialog", lambda d: d.accept())
        page.goto(BASE)
        page.wait_for_function("typeof api !== 'undefined' && api.status === 'ok'")
        page.fill("input[name=name]", "국밥좋아")
        page.select_option("select[name=school]", "경성대")
        page.click("text=시작하기")
        page.evaluate("navTo('find')")
        wait(page)
        save(page, "find")

        # 아직 자리가 있고 다른 참여자가 모두 예치해 둔 모집글에 참여 -> 예치 -> 채팅방의 약속 상태
        pid = page.evaluate("""async () => {
            const p = data.posts.find(x => isOpen(x) && !x.mine && x.joined >= 2 && x.joined < x.max);
            await joinPost(p.id); await holdDeposit(p.id); return p.id }""")
        wait(page, 800)
        page.evaluate(f"closeModal && closeModal(); openRoom({pid})")
        wait(page)
        save(page, "meeting")

        page.evaluate("room = null; navTo('restaurants')")
        wait(page)
        # 필터 아래 맛집 카드('가격이 달라요' 버튼)가 보이게
        page.evaluate("document.querySelector('.restaurant-card').scrollIntoView({block: 'start'}); scrollBy(0, -110)")
        wait(page, 300)
        save(page, "restaurants")

        page.evaluate("openPriceReport(restaurantList[0].dbId)")
        wait(page)
        page.fill("input[name=price]", "11000")
        save(page, "price-report")
        browser.close()


if __name__ == "__main__":
    main()
