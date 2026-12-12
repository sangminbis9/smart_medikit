"""공식 상세 조회가 지연될 때 최근 성공한 동일 품목의 허가 자료를 검증한다."""

import hashlib
import json
import re
import zlib
from datetime import datetime, timedelta, timezone


# 동일 품목의 메타데이터와 원본 조각만 강한 일관성으로 읽는다.
def read_item(store, code, key):
    from boto3.dynamodb.types import TypeDeserializer

    raw = store.client.get_item(
        TableName=store.table_name,
        Key={"pk": {"S": "MEDICINE#" + code}, "sk": {"S": key}},
        ConsistentRead=True,
    ).get("Item", {})
    decoder = TypeDeserializer()
    return {k: decoder.deserialize(v) for k, v in raw.items()}


# 분할 저장된 허가 원본은 크기·해시·품목코드를 모두 확인한 뒤 사용한다.
def read_permit(store, code, ref):
    digest = ref["sha256"]
    prefix = "MFDS#" + digest + "#"
    count, size = int(ref["part_count"]), int(ref["uncompressed_bytes"])
    if (
        not re.fullmatch("[0-9a-f]{64}", digest)
        or ref["sort_key_prefix"] != prefix
        or ref["encoding"] != "zlib-json"
        or not 1 <= count <= 8
        or not 0 < size <= 4_000_000
    ):
        return None
    chunks = [read_item(store, code, prefix + f"{n:04d}")["data"] for n in range(count)]
    stream = zlib.decompressobj()
    data = stream.decompress(b"".join(bytes(part) for part in chunks), size + 1)
    if (
        not stream.eof or stream.unused_data or len(data) != size
        or hashlib.sha256(data).hexdigest() != digest
    ):
        return None
    snapshot = json.loads(data)
    if snapshot["product_code"] != code or snapshot["source"] != "MFDS_PERMIT_DETAIL":
        return None
    return snapshot["permit_detail"]


# 새 사진의 식별 근거와 과거 제품 정보를 분리하고 최초 성공 시각을 유지한다.
def recent_permit(store, row):
    code = row["ITEM_SEQ"]
    meta = read_item(store, code, "META")
    if not meta:
        return None, None, "MISS"
    try:
        if (
            meta["product_code"] != code or meta["medicine_id"] != "MFDS#" + code
            or meta["name"] != row["ITEM_NAME"] or not row["ENTP_NAME"]
            or meta["manufacturer"] != row["ENTP_NAME"]
            or any(meta[k] != "SUCCEEDED" for k in (
                "ingredients_status", "product_info_status", "enrichment_status"
            ))
        ):
            return None, None, "MISMATCH"
        now = datetime.now(timezone.utc)
        for field in ("ingredients_last_success_at", "product_info_last_success_at"):
            if not timedelta(0) <= now - datetime.fromisoformat(meta[field]) <= timedelta(days=1):
                return None, None, "STALE"
        detail = read_permit(store, code, meta["official_data_ref"])
        if not isinstance(detail, dict):
            return None, None, "INVALID"
        fields = {key: meta[key] for key in (
            "ingredients", "ingredients_status", "ingredients_error_code",
            "ingredients_missing_fields", "product_info", "product_info_status",
            "product_info_error_code", "product_info_missing_fields", "enrichment_status",
            "official_data_ref", "product_info_last_success_at",
        )}
        fields["detail_source"] = "RECENT_MFDS_SNAPSHOT"
        return detail, fields, "HIT"
    except (KeyError, TypeError, ValueError, OverflowError, zlib.error):
        return None, None, "INVALID"


# 인식 저장 순간에도 같은 허가 자료인지 확인하고 제품 갱신 시각은 연장하지 않는다.
def snapshot_check(table, medicine):
    from boto3.dynamodb.types import TypeSerializer

    if medicine.get("identity_certainty") != "CANDIDATE":
        raise ValueError("CACHED_IDENTITY_MUST_BE_CANDIDATE")
    # 기존 품목 저장과 같은 조건부 Update로 버전을 검사한다. 일치한 코드만 그대로 유지한다.
    return {"Update": {
        "TableName": table,
        "Key": {"pk": {"S": "MEDICINE#" + medicine["product_code"]}, "sk": {"S": "META"}},
        "UpdateExpression": "SET product_code = :code",
        "ConditionExpression": (
            "product_code = :code AND official_data_ref = :ref AND product_info_last_success_at = :time "
            "AND enrichment_status = :ok"
        ),
        "ExpressionAttributeValues": {
            ":code": {"S": medicine["product_code"]},
            ":ref": TypeSerializer().serialize(medicine["official_data_ref"]),
            ":time": {"S": medicine["product_info_last_success_at"]},
            ":ok": {"S": "SUCCEEDED"},
        },
    }}
