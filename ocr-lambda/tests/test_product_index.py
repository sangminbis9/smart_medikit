"""합성 허가목록으로 검색과 갱신 실패를 검증한다. 실제 품목의 정답 라벨이 아니다."""

import sqlite3
from contextlib import closing
from unittest.mock import Mock

import pytest
from backend.mfds import ApiError
from backend.product_index import (
    SOURCE,
    ProductIndex,
    get_index,
    partial_queries,
    rank_products,
    score,
)
from build_product_index import build_index, main


# 검증되지 않은 코드·업체는 합성 테스트에서만 사용한다.
def sample(name, number, maker="가상제약", **other):
    return {
        "ITEM_SEQ": f"9{number:08d}",
        "ITEM_NAME": name,
        "ENTP_NAME": maker,
        **other,
    }


# 실제 공식 API 호출을 대체해 두 페이지와 추가 검색어 간 중복을 만든다.
def snapshot(path):
    first = sample("디아로펜정", 1, CANCEL_NAME="정상", CANCEL_DATE=None)
    second = sample("가상하늘크림", 2)
    page = Mock(side_effect=[([first], 2), ([second], 2), ([first], 1)])
    count = build_index(path, page, names=["가상", "디아로"])
    assert count == 2
    assert [c.args for c in page.call_args_list] == [
        ({"item_name": "가상"}, 1),
        ({"item_name": "가상"}, 2),
        ({"item_name": "디아로"}, 1),
    ]


# 초성·중성 차이, 여러 줄과 부분 문자열을 실제 파일에서 찾는다.
def test_search_uses_only_indexed_rows(tmp_path, monkeypatch):
    path = tmp_path / "허가 제품.sqlite3"
    snapshot(path)
    monkeypatch.setenv("OCR_MFDS_INDEX_PATH", str(path))
    index = get_index()
    assert 0 < index.score("디아로펀", "디아로펜정") < 1
    assert index.search("디아로펀") == [sample("디아로펜정", 1)]
    assert index.search("디야로펀") == [sample("디아로펜정", 1)]
    assert index.search("디아\n로펜") == [sample("디아로펜정", 1)]
    assert index.search("가상하") == [sample("가상하늘크림", 2)]
    assert index.search("의약품이아님") == []
    assert index.search("정") == []
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT source,scope,product_count FROM metadata").fetchone() == (
            SOURCE,
            "filtered",
            2,
        )


# 승인한 영문 별칭과 관측한 함량·제형·업체만 순위에 사용하고 다른 후보도 남긴다.
def test_rank_keeps_alternatives_and_does_not_use_pack_as_dose():
    rows = [
        sample("타이레놀정250밀리그람", 1),
        sample("타이레놀캡슐500밀리그램", 2),
        sample("타이레놀정500mg", 3),
        sample("타이레놀정500밀리그람(합성)", 4, "가상공장"),
    ]
    assert score("Tylenol", rows[0]["ITEM_NAME"]) == 1
    assert rank_products("타이레놀 10정", rows) == rows
    assert rank_products("Tylenol 정 500mg", rows, 1) == [rows[2]]
    ranked = rank_products("타이레놀정500mg", rows, manufacturer="(주)가상공장")
    assert ranked[0] == rows[3]
    assert len(ranked) == 4
    assert rank_products("가상", [sample("가상크림", 1), sample("가상겔", 1)]) == []
    assert rank_products("가상", [sample("가상크림", 1) | {"ITEM_SEQ": "123"}]) == []


# 취하·의약외품은 허가목록과 온라인 검색의 후보에서 모두 제외한다.
def test_ineligible_rows_count_for_paging_only(tmp_path):
    rows = [
        sample("가상크림", 1, CANCEL_NAME="취하"),
        sample("가상연고", 2, CANCEL_DATE="20260101"),
        sample("가상겔", 3, CANCEL_YN="Y"),
        sample("가상제품", 4, ETC_OTC_CODE="의약외품"),
        sample("가상정", 5),
    ]
    path = tmp_path / "data.sqlite3"
    assert build_index(path, Mock(return_value=(rows, len(rows)))) == 1
    assert ProductIndex(path).search("가상") == [rows[-1]]
    assert rank_products("가상", rows) == [rows[-1]]


# 관측하지 않은 철자나 한 글자짜리 광범위 검색어를 생성하지 않는다.
def test_partial_search_queries():
    assert partial_queries("디아로펀정") == ["디아로", "아로펀", "디아", "로펀"]
    assert partial_queries("500mg") == []
    assert partial_queries("10정") == []
    assert partial_queries("새빛") == []
    assert partial_queries("휴대폰:010-XXXX-XXXX") == []


# 실패 중인 파일로 기존 인덱스를 덮어쓰거나 한도를 넘겨 재요청하지 않는다.
@pytest.mark.parametrize("failure", ["limit", "count", "duplicate", "code", "api"])
def test_incomplete_update_keeps_previous_index(tmp_path, failure):
    path = tmp_path / "data.sqlite3"
    snapshot(path)
    old = path.read_bytes()
    row = sample("테스트정", 7)
    second = {
        "count": ([sample("테스트캡슐", 8)], 3),
        "duplicate": ([row], 2),
        "code": ([row | {"ITEM_SEQ": "0000"}], 2),
        "api": ApiError("API_TIMEOUT"),
    }
    page = Mock(side_effect=[([row], 2), second.get(failure)])
    with pytest.raises((ValueError, ApiError)):
        build_index(path, page, max_pages=1 if failure == "limit" else 2)
    assert page.call_count == (1 if failure == "limit" else 2)
    assert path.read_bytes() == old


# 오래된 출처·잘못된 경로·시각을 재사용하지 않으며 빈 파일도 생성하지 않는다.
def test_invalid_source_or_expired_index_falls_back(tmp_path, monkeypatch):
    path = tmp_path / "index.sqlite3"
    monkeypatch.setenv("OCR_MFDS_INDEX_PATH", str(path))
    assert get_index().search("디아로펀") == [] and not path.exists()
    snapshot(path)
    monkeypatch.setenv("OCR_MFDS_INDEX_MAX_DAYS", "invalid")
    assert get_index().search("디아로펀") == []
    monkeypatch.delenv("OCR_MFDS_INDEX_MAX_DAYS")
    for clause in (
        "source='OTHER'",
        "schema_version=99",
        "built_at='1990-01-01T00:00:00Z'",
        "built_at='2999-01-01T00:00:00Z'",
    ):
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("UPDATE metadata SET " + clause)
        assert get_index().search("디아로펀") == []
        path.unlink()
        snapshot(path)


# 명령행 전체 갱신은 필터 없는 공식 목록만 읽고 응답과 API 키를 출력하지 않는다.
def test_cli_uses_only_official_list(tmp_path, monkeypatch, capsys):
    path = tmp_path / "index.sqlite3"
    monkeypatch.setenv("MFDS_API_KEY", "fake-api-key")
    monkeypatch.setattr("sys.argv", ["builder", "--all", "--output", str(path)])
    page = Mock(return_value=([sample("가상연고", 9)], 1))
    monkeypatch.setattr("build_product_index.MfdsClient._page", page)
    main()
    page.assert_called_once_with("getDrugPrdtPrmsnInq", {}, 1)
    assert ProductIndex(path).search("가상") == [sample("가상연고", 9)]
    output = capsys.readouterr().out
    assert "가상연고" not in output and "fake-api-key" not in output
