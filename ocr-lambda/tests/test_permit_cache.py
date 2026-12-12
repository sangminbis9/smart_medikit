import hashlib
import json
import zlib
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from boto3.dynamodb.types import TypeSerializer

from backend.mfds import ApiError
from backend.package_estimate import candidate_detail
from backend.permit_cache import snapshot_check
from backend.recognition import RecognitionError

ROW = {"ITEM_SEQ": "200000001", "ITEM_NAME": "가상정500mg", "ENTP_NAME": "가상제약"}


# 운영 저장기와 같은 구조의 합성 자료를 만들고 조회 결과를 키별로 분리한다.
def setup_snapshot(detail=ROW):
    code = ROW["ITEM_SEQ"]
    payload = json.dumps({
        "source": "MFDS_PERMIT_DETAIL", "product_code": code, "permit_detail": detail,
    }).encode()
    digest = hashlib.sha256(payload).hexdigest()
    prefix = "MFDS#" + digest + "#"
    now = datetime.now(timezone.utc).isoformat()
    meta = {
        "medicine_id": "MFDS#" + code, "product_code": code,
        "name": ROW["ITEM_NAME"], "manufacturer": ROW["ENTP_NAME"],
        "ingredients": [], "ingredients_status": "SUCCEEDED", "ingredients_error_code": None,
        "ingredients_missing_fields": [], "product_info": {}, "product_info_status": "SUCCEEDED",
        "product_info_error_code": None, "product_info_missing_fields": [],
        "enrichment_status": "SUCCEEDED", "product_info_last_success_at": now,
        "ingredients_last_success_at": now, "official_data_ref": {
            "sha256": digest, "sort_key_prefix": prefix, "encoding": "zlib-json",
            "part_count": 2, "uncompressed_bytes": len(payload),
        },
    }
    data = zlib.compress(payload)
    records = {"META": meta, prefix + "0000": {"data": data[:7]}, prefix + "0001": {"data": data[7:]}}

    # 자료 원문이나 식별자를 외부에 보내지 않고 저수준 DynamoDB 응답을 재현한다.
    def read(TableName, Key, ConsistentRead):
        assert TableName == "test" and ConsistentRead
        assert Key["pk"]["S"] == "MEDICINE#" + code
        item = records.get(Key["sk"]["S"], {})
        return {"Item": {k: TypeSerializer().serialize(v) for k, v in item.items()}}

    store = SimpleNamespace(client=SimpleNamespace(get_item=Mock(side_effect=read)), table_name="test")
    api = SimpleNamespace(permit_store=store, details=Mock(side_effect=ApiError("API_TIMEOUT", True)))
    return SimpleNamespace(api=api, search_cache={"query": [ROW]}), meta


# 캐시 활용 시 제품을 다시 쓰지 않고 동일 버전 조건만 추가한다.
def test_fallback_without_refresh(caplog):
    matcher, meta = setup_snapshot()
    detail, fields = candidate_detail(matcher, ROW)
    assert detail == ROW and fields["detail_source"] == "RECENT_MFDS_SNAPSHOT"
    assert "cache=HIT" in caplog.text and ROW["ITEM_SEQ"] not in caplog.text
    medicine = dict(fields, product_code=ROW["ITEM_SEQ"], identity_certainty="CANDIDATE")
    check = snapshot_check("test", medicine)
    assert set(check) == {"Update"}
    update = check["Update"]
    assert update["UpdateExpression"] == "SET product_code = :code"
    assert update["ConditionExpression"] == (
        "product_code = :code AND official_data_ref = :ref AND product_info_last_success_at = :time "
        "AND enrichment_status = :ok"
    )
    values = update["ExpressionAttributeValues"]
    assert values[":code"]["S"] == ROW["ITEM_SEQ"]
    assert values[":ref"] == TypeSerializer().serialize(meta["official_data_ref"])
    assert values[":time"]["S"] == meta["product_info_last_success_at"]
    with pytest.raises(ValueError):
        snapshot_check("test", dict(medicine, identity_certainty="VERIFIED"))


# 자료가 오래됐거나 검색 근거와 다르면 원래의 일시 오류를 유지한다.
@pytest.mark.parametrize("case", ["stale", "size", "maker", "partial", "index", "revoked", "code"])
def test_invalid_snapshot_keeps_timeout(case):
    detail = dict(ROW)
    if case == "revoked":
        detail["CANCEL_NAME"] = "취하"
    if case == "code":
        detail["ITEM_SEQ"] = "200000002"
    matcher, meta = setup_snapshot(detail)
    if case == "stale":
        meta["product_info_last_success_at"] = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
    if case == "size":
        meta["official_data_ref"]["uncompressed_bytes"] -= 1
    if case == "maker":
        meta["manufacturer"] = "다른제약"
    if case == "partial":
        meta["enrichment_status"] = "INCOMPLETE"
    if case == "index":
        matcher.search_cache.clear()
    with pytest.raises(RecognitionError, match="API_TIMEOUT") as exc:
        candidate_detail(matcher, ROW)
    assert exc.value.retryable


# 공식 조회의 명시적인 불일치 응답을 과거 자료로 덮지 않는다.
def test_permanent_error_skips_snapshot():
    matcher, _ = setup_snapshot()
    matcher.api.details.side_effect = ApiError("API_PRODUCT_CODE_MISMATCH")
    with pytest.raises(ApiError):
        candidate_detail(matcher, ROW)
    matcher.api.permit_store.client.get_item.assert_not_called()
