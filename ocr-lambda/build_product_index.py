"""공식 허가목록을 다시 읽어 검증을 마친 스냅샷만 원자적으로 교체한다."""

import argparse
import os
import sqlite3
import tempfile
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from backend.mfds import ApiError, MfdsClient
from backend.product_index import SCHEMA_VERSION, SOURCE, permit_candidate, product_row, search_keys


# API 페이지 한도를 전체 검색어에 공통 적용하고 건수 변동·중복·누락을 허용하지 않는다.
def _download(read_page, names, max_pages):
    requests = 0
    for name in names or [None]:
        seen = set()
        expected = None
        page = 0
        while True:
            if requests >= max_pages:
                raise ValueError("MFDS_INDEX_PAGE_LIMIT")
            requests += 1
            page += 1
            rows, total = read_page({"item_name": name} if name else {}, page)
            if total is None or (expected is not None and total != expected):
                raise ValueError("MFDS_INDEX_COUNT_CHANGED")
            expected = total
            for raw in rows:
                item = product_row(raw)
                if item["ITEM_SEQ"] in seen:
                    raise ValueError("MFDS_INDEX_DUPLICATED_PAGE")
                seen.add(item["ITEM_SEQ"])
                if permit_candidate(raw):
                    yield item
            if len(seen) == total:
                break
            if not rows or len(seen) > total:
                raise ValueError("MFDS_INDEX_INCOMPLETE")


# 검색어 간 중복은 허용하되 동일 품목기준코드의 허가명 또는 업체명이 다르면 중단한다.
def _populate(db, rows):
    db.executescript("""
        CREATE TABLE metadata(source TEXT, schema_version INTEGER, built_at TEXT,
                              scope TEXT, product_count INTEGER);
        CREATE TABLE products(code TEXT PRIMARY KEY, name TEXT, maker TEXT) WITHOUT ROWID;
        CREATE TABLE grams(gram TEXT, code TEXT, PRIMARY KEY(gram, code)) WITHOUT ROWID;
    """)
    count = 0
    for item in rows:
        code, name, maker = item["ITEM_SEQ"], item["ITEM_NAME"], item["ENTP_NAME"]
        old = db.execute("SELECT name, maker FROM products WHERE code=?", (code,)).fetchone()
        if old:
            if old != (name, maker):
                raise ValueError("MFDS_INDEX_CONFLICT")
            continue
        db.execute("INSERT INTO products VALUES(?,?,?)", (code, name, maker))
        db.executemany("INSERT INTO grams VALUES(?,?)", ((key, code) for key in search_keys(name)))
        count += 1
    if not count:
        raise ValueError("MFDS_INDEX_EMPTY")
    return count


# 같은 디렉터리에서 임시 파일을 완성한 뒤 교체한다. 실패하면 이전 파일을 보존한다.
def build_index(output, read_page, names=(), max_pages=50):
    output = Path(output)
    if output.suffix not in {".sqlite", ".sqlite3"} or not 1 <= max_pages <= 2000:
        raise ValueError("MFDS_INDEX_CONFIGURATION_INVALID")
    if output.exists():
        with closing(sqlite3.connect(output.resolve().as_uri() + "?mode=ro", uri=True)) as old:
            if old.execute("SELECT source FROM metadata").fetchone() != (SOURCE,):
                raise ValueError("MFDS_INDEX_TARGET_INVALID")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as temp:
        path = Path(temp) / "products.sqlite3"
        with closing(sqlite3.connect(path)) as db, db:
            count = _populate(db, _download(read_page, names, max_pages))
            db.execute(
                "INSERT INTO metadata VALUES(?,?,?,?,?)",
                (
                    SOURCE,
                    SCHEMA_VERSION,
                    datetime.now(timezone.utc).isoformat(),
                    "filtered" if names else "unfiltered",
                    count,
                ),
            )
        path.replace(output)
    return count


# 승인된 공식 API 키만 환경변수에서 받아 페이지당 한 번 조회하고 원문·검색어는 출력하지 않는다.
def main():
    parser = argparse.ArgumentParser(description="식약처 허가목록 검색 인덱스 생성·갱신")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--max-pages", type=int, default=50)
    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument("--all", action="store_true", help="전체 목록의 모든 페이지 조회")
    scope.add_argument("--name", action="append", help="공식 품목명 검색어, 여러 번 지정 가능")
    args = parser.parse_args()
    key = os.environ.get("MFDS_API_KEY", "")
    if not key or any(ch.isspace() for ch in key):
        parser.error("MFDS_API_KEY 환경변수를 확인하세요.")
    names = list(dict.fromkeys(name.strip() for name in args.name or []))
    if any(not 2 <= len(name) <= 64 for name in names):
        parser.error("검색어는 2~64자로 입력하세요.")

    # 실시간 OCR 호출과 독립적인 페이지 예산을 적용하고 기존 응답 검증을 재사용한다.
    def read_page(params, page):
        client = MfdsClient(key, version="08", max_attempts=1)
        return client._page("getDrugPrdtPrmsnInq", params, page)

    try:
        count = build_index(args.output, read_page, names, args.max_pages)
    except (ApiError, OSError, sqlite3.Error, ValueError):
        parser.exit(
            1, "인덱스 갱신 실패. API 권한, 페이지 한도, 데이터 일관성, 경로를 확인하세요.\n"
        )
    print(f"식약처 허가품목 {count}건의 검색 인덱스를 갱신했습니다.")


if __name__ == "__main__":
    main()
