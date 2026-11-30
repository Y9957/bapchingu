"""맛집 수집 파이프라인 (5단계).

사용법:
    # 카카오 로컬 API로 범위 안의 음식점을 모아 검토 대기 후보로 넣는다
    KAKAO_REST_API_KEY=... python -m pipeline collect
    python -m pipeline collect --dry-run        # DB에 반영하지 않고 결과만 본다

    # 사람이 검토: CSV로 뽑아서 action·가격을 채운 뒤 반영
    python -m pipeline review export review.csv
    python -m pipeline review apply review.csv

    # 이미 있는 맛집의 가격 제보 검토
    python -m pipeline review price-export prices.csv
    python -m pipeline review price-apply prices.csv

환경 변수: DATABASE_URL (기본: docker compose의 개발 DB), KAKAO_REST_API_KEY (collect만)
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

import psycopg

from . import review, store
from .kakao import KakaoClient, KakaoError

DEFAULT_DATABASE_URL = "postgresql://bap:bap@localhost:5432/bapchingu"


def main(argv: list[str] | None = None) -> int:
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass
    ap = argparse.ArgumentParser(prog="python -m pipeline", description="밥친구 맛집 수집 파이프라인")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("collect", help="카카오 로컬 API로 수집")
    c.add_argument("--dry-run", action="store_true", help="DB에 반영하지 않는다")
    r = sub.add_parser("review", help="사람 검토")
    rs = r.add_subparsers(dest="review_cmd", required=True)
    rs.add_parser("export").add_argument("path", type=Path)
    rs.add_parser("apply").add_argument("path", type=Path)
    rs.add_parser("price-export").add_argument("path", type=Path)
    rs.add_parser("price-apply").add_argument("path", type=Path)
    args = ap.parse_args(argv)

    url = os.environ.get("DATABASE_URL", DEFAULT_DATABASE_URL)
    with psycopg.connect(url) as conn:
        if args.cmd == "collect":
            key = os.environ.get("KAKAO_REST_API_KEY", "")
            if not key:
                print("KAKAO_REST_API_KEY가 없습니다. README의 '5단계' 절을 보세요.", file=sys.stderr)
                return 2
            client = KakaoClient(key)
            try:
                rep = store.run_collection(conn, client, dry_run=args.dry_run)
            except KakaoError as e:
                print(f"수집 실패: {e}", file=sys.stderr)
                return 1
            finally:
                client.close()
            print(("[dry-run, 반영 안 함]\n" if args.dry_run else "") + rep.summary())
        elif args.review_cmd == "export":
            n = review.export_csv(conn, args.path)
            print(f"검토 대기 {n}곳 -> {args.path}")
        elif args.review_cmd == "price-export":
            n = review.price_export_csv(conn, args.path)
            print(f"가격 제보가 있는 맛집 {n}곳 -> {args.path}")
        else:
            apply = review.apply_rows if args.review_cmd == "apply" else review.price_apply_rows
            try:
                counts = apply(conn, review.read_csv(args.path))
            except review.ReviewError as e:
                conn.rollback()
                print("반영하지 않았습니다. 고칠 곳:\n" + "\n".join(f"  - {x}" for x in e.errors), file=sys.stderr)
                return 1
            conn.commit()
            if args.review_cmd == "apply":
                print(f"승인 {counts['approve']}곳, 제외 {counts['reject']}곳, 병합 {counts['merge']}곳")
            else:
                print(f"가격 반영 {counts['accept']}곳, 반영 안 함 {counts['dismiss']}곳")
    return 0


if __name__ == "__main__":
    sys.exit(main())
