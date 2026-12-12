"""순서·지연·복구·배포 호환과 수량 연결의 회귀를 검사한다."""

import hashlib
import importlib
import io
import sys
import zipfile
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import Mock, patch

import deploy_pipeline_fixes as deploy
import pytest
from activity_api import ApiError, confirm_initial
from capture_events import apply_late_position, list_reviews, reconcile, resolve_review
from deploy_pipeline_fixes import patch_ocr
from inventory_events import transition
from read_api import read_inventory


# 동일 세션의 세 단계와 완료 인식을 가진 합성 저장소를 준비한다.
def store_fixture():
    store = Mock()
    store.encode.side_effect = dict
    store.records.return_value = []
    record = {
        "sequence": 2,
        "received_at": datetime.now(UTC).isoformat(),
        "SESSION_CLOSED": {
            "package_capture_ok": True,
            "interior_capture_ok": True,
            "session_id": "s2",
            "event_id": "e2",
            "sequence": 2,
            "box_id": "test",
            "occurred_at": "2026-11-11T00:00:00Z",
        },
        "MOVEMENT_REQUESTED": {
            "session_id": "s2",
            "event_id": "e2",
            "sequence": Decimal(2),
            "box_id": "test",
            "captured_at": "2026-11-11T00:00:01Z",
            "movement": {"candidate": {"direction": "IN"}},
        },
    }
    store.activity.get_item.return_value = {"Item": record}
    medicine = {"product_code": "000000001", "name": "합성 시험정", "form": "TABLET"}
    store.inventory.get_item.return_value = {
        "Item": {"processing_status": "COMPLETED", "medicines": [medicine]}
    }
    store.inventory.scan.return_value = {"Items": []}
    return store, record, medicine


# 배포 OCR의 참조 코드 형식도 제품 캐시와 결합해 포장을 생성한다.
def test_product_code_only_recognition():
    store, _, medicine = store_fixture()
    store.inventory.get_item.side_effect = [
        {"Item": {"processing_status": "COMPLETED", "product_codes": ["000000001"]}},
        {"Item": medicine},
    ]
    assert reconcile(store, "test", "e2") == "COMPLETED"
    writes = store.client.transact_write_items.call_args.kwargs["TransactItems"]
    assert writes[0]["Put"]["Item"]["product_codes"] == ["000000001"]
    assert writes[-1]["Update"]["Key"]["sk"] == "CAPTURE#e2"


# 늦게 끝난 선행 촬영을 건너뛰지 않되 확인 대기는 다른 촬영을 막지 않는다.
def test_earlier_capture_holds_until_review():
    store, _, _ = store_fixture()
    earlier = {"sequence": 1, "processing_status": "PROCESSING"}
    store.records.return_value = [earlier]
    assert reconcile(store, "test", "e2") == "PROCESSING"
    store.client.transact_write_items.assert_not_called()
    earlier["processing_status"] = "REVIEW_REQUIRED"
    assert reconcile(store, "test", "e2") == "COMPLETED"


# 오프라인 촬영 날짜가 오래돼도 방금 도착한 단계는 기다린다.
def test_timeout_uses_receipt_not_capture_time():
    store, record, _ = store_fixture()
    record.pop("MOVEMENT_REQUESTED")
    record["SESSION_CLOSED"]["occurred_at"] = "2020-01-01T00:00:00Z"
    assert reconcile(store, "test", "e2") == "PROCESSING"
    record["received_at"] = (datetime.now(UTC) - timedelta(minutes=16)).isoformat()
    assert reconcile(store, "test", "e2") == "REVIEW_REQUIRED"
    assert (
        store.activity.update_item.call_args.kwargs["ExpressionAttributeValues"][":reason"]
        == "STAGE_TIMEOUT"
    )


# 위 포장 반출로 아래 후보가 보인 경우 인식 제품의 보관 상태를 결합한다.
def test_occlusion_resolves_to_existing_package_out():
    store, record, medicine = store_fixture()
    record["MOVEMENT_REQUESTED"]["movement"]["candidate"]["direction"] = "STATE"
    first = {
        **record["MOVEMENT_REQUESTED"],
        "sequence": 1,
        "event_id": "e1",
        "movement": {"candidate": {"direction": "IN"}},
    }
    package = transition(None, dict(medicine, session_id="s2"), first)[0]
    store.inventory.scan.return_value = {"Items": [package]}
    assert reconcile(store, "test", "e2") == "COMPLETED"
    writes = store.client.transact_write_items.call_args.kwargs["TransactItems"]
    assert writes[0]["Put"]["Item"]["state"] == "OUT"
    assert writes[1]["Put"]["Item"]["status"] == "PENDING"
    assert writes[1]["Put"]["Item"]["productCode"] == medicine["product_code"]


# 확인된 닫힘과 일치하는 포장 OCR을 가진 새 촬영으로 바꾼다.
def inventory_state_fixture():
    store, record, medicine = store_fixture()
    record["SESSION_CLOSED"].update(
        movement_policy="INVENTORY_STATE",
        closed_at="2026-11-11T00:00:05Z",
        package_image_key="ocr-input/s2/package.jpg",
    )
    raw = store.inventory.get_item.return_value["Item"]
    raw["source"] = {"key": "ocr-input/s2/package.jpg", "session_id": "s2"}
    return store, record, medicine, raw


# 늦은 단독 후보는 같은 반입에만 적용하고 중복 포장이면 적용하지 않는다.
def test_late_single_position_requires_current_unique_package():
    store, record, _, _ = inventory_state_fixture()
    record['processing_status'] = 'COMPLETED'
    record['MOVEMENT_REQUESTED']['movement'] = {
        'reason': 'NO_SINGLE_CHANGE',
        'single_visible': {'candidate': {'box': [.1, .1, .4, .4]},
                           'geometry': {'position': {'x': 40, 'y': 50, 'z_estimated': 0,
                                                     'certainty': 'ESTIMATED'},
                                        'size_class': 'SMALL'}},
    }
    package = {'pk': 'PACKAGE#p1', 'package_id': 'p1', 'state': 'STORED',
               'last_event_id': 'e2', 'last_sequence': 2}
    store.inventory.scan.return_value = {'Items': [package]}
    apply_late_position(store, 'test', 'e2', record)
    call = store.inventory.update_item.call_args.kwargs
    assert call['ExpressionAttributeValues'][':pos']['certainty'] == 'UNCERTAIN'
    assert call['ExpressionAttributeValues'][':seq'] == 2
    store.inventory.update_item.reset_mock()
    store.inventory.scan.return_value = {'Items': [package, {'state': 'STORED'}]}
    apply_late_position(store, 'test', 'e2', record)
    store.inventory.update_item.assert_not_called()


# 내부 검출의 반출 판단과 관계없이 직접 일치한 포장의 위치를 저장한다.
@pytest.mark.parametrize('arrived_late', [False, True])
def test_package_match_survives_conflicting_movement(arrived_late):
    store, record, _, _ = inventory_state_fixture()
    record['MOVEMENT_REQUESTED']['movement'] = {
        'candidate': {'direction': 'OUT', 'box': [.09, .11, .9, .91]},
        'package_match': {'candidate': {'box': [.31, .28, .59, .55]},
                          'geometry': {'position': {'x': 137.25, 'y': 68.48, 'z_estimated': 0,
                                                    'certainty': 'UNCERTAIN'},
                                       'size_class': 'SMALL'}},
    }
    if arrived_late:
        record['processing_status'] = 'COMPLETED'
        package = {'pk': 'PACKAGE#p1', 'state': 'STORED', 'last_event_id': 'e2', 'last_sequence': 2}
        store.inventory.scan.return_value = {'Items': [package, {'state': 'STORED'}]}
        assert reconcile(store, 'test', 'e2') == 'COMPLETED'
        call = store.inventory.update_item.call_args.kwargs
        assert call['ExpressionAttributeValues'][':bounds'][0] == Decimal('.31')
        store.inventory.update_item.reset_mock()
        package['last_event_id'] = 'e3'
        assert reconcile(store, 'test', 'e2') == 'COMPLETED'
        store.inventory.update_item.assert_not_called()
        store.client.transact_write_items.assert_not_called()
    else:
        assert reconcile(store, 'test', 'e2') == 'COMPLETED'
        writes = store.client.transact_write_items.call_args.kwargs['TransactItems']
        package = writes[0]['Put']['Item']
        assert package['state'] == 'STORED'
        assert package['position']['x'] == Decimal('137.25')
        assert package['visual_box'][0] == Decimal('.31')


# 사진 위치는 같은 반입에 한 번만 반영하고 이후 반출이나 사용자 확인을 덮어쓰지 않는다.
def test_late_photo_only_updates_matching_stock():
    store, record, _, _ = inventory_state_fixture()
    record["processing_status"] = "COMPLETED"
    record["photo_placement"] = {
        "candidate": {"box": [.1, .2, .5, .4]}, "color": "#186818",
        "geometry": {"position": dict(x=90, y=50, z_estimated=0, certainty="ESTIMATED"),
                     "size_class": "MEDIUM"},
    }
    package = dict(pk="PACKAGE#p", state="STORED", last_event_id="e2", last_sequence=2,
                   position={"certainty": "UNCERTAIN"})
    store.inventory.scan.return_value = {"Items": [package]}
    assert reconcile(store, "test", "e2") == "COMPLETED"
    assert store.inventory.update_item.call_args.kwargs["ExpressionAttributeValues"][":color"] == "#186818"
    store.inventory.update_item.reset_mock()
    for change in (dict(state="OUT"), dict(last_event_id="e3"), dict(photo_sequence=2),
                   dict(position={"certainty": "OBSERVED"}), dict(last_sequence=3)):
        store.inventory.scan.return_value = {"Items": [{**package, **change}]}
        apply_late_position(store, "test", "e2", record)
    store.inventory.update_item.assert_not_called()
    store.client.transact_write_items.assert_not_called()


# 재반입 때는 이번 사진이 없으면 과거 좌표를 제거하고 수량을 유지한다.
def test_return_without_geometry_clears_old_bounds():
    _, record, medicine, _ = inventory_state_fixture()
    previous = dict(package_id="p", state="OUT", box_id="test", last_sequence=1, photo_sequence=1,
                    position={"x": 20}, visual_box=[.1, .1, .3, .4], size_class="SMALL", inventory={"estimated_qty": 3})
    package = transition(previous, dict(medicine, session_id="s2"), record["MOVEMENT_REQUESTED"])[0]
    assert not {"position", "visual_box", "size_class", "photo_sequence"}.intersection(package)
    assert package["inventory"]["estimated_qty"] == 3


# 같은 이름의 다른 품목이나 폐기 이력은 신규 반입을 막지 않는다.
def test_inventory_state_adds_new_product_without_movement():
    store, record, medicine, _ = inventory_state_fixture()
    record.pop("MOVEMENT_REQUESTED")
    store.inventory.scan.return_value = {"Items": [
        {"name": medicine["name"], "product_codes": ["000000002"], "state": "STORED"},
        {"product_codes": [medicine["product_code"]], "state": "DISPOSED",
         "package_id": "retired", "last_sequence": 1, "inventory": {"estimated_qty": 0}},
    ]}
    assert reconcile(store, "test", "e2") == "COMPLETED"
    writes = store.client.transact_write_items.call_args.kwargs["TransactItems"]
    package = writes[0]["Put"]["Item"]
    assert package["state"] == "STORED" and package["package_id"] != "retired"
    assert package["inventory"]["estimated_qty"] is None
    assert writes[1]["Put"]["Item"]["kind"] == "INITIAL_REGISTRATION"


# 내부 후보가 반입이어도 보관 중인 품목은 반출하고 중복 응답은 전환하지 않는다.
def test_inventory_state_out_and_redelivery():
    store, record, medicine, _ = inventory_state_fixture()
    first = {**record["MOVEMENT_REQUESTED"], "sequence": 1, "event_id": "e1"}
    package = transition(None, dict(medicine, session_id="s2"), first)[0]
    package["inventory"]["estimated_qty"] = 8
    store.inventory.scan.return_value = {"Items": [package]}
    assert reconcile(store, "test", "e2") == "COMPLETED"
    writes = store.client.transact_write_items.call_args.kwargs["TransactItems"]
    assert writes[0]["Put"]["Item"]["state"] == "OUT"
    assert writes[0]["Put"]["Item"]["inventory"]["estimated_qty"] == 8
    assert writes[1]["Put"]["Item"]["status"] == "PENDING"
    assert writes[1]["Put"]["Item"]["occurredAt"] == record["SESSION_CLOSED"]["closed_at"]
    assert writes[2]["Put"]["Item"]["kind"] == "OUT_CONFIRMATION"
    assert writes[-1]["Update"]["ExpressionAttributeValues"][":review"] == "REVIEW_REQUIRED"
    record.update(processing_status="COMPLETED")
    assert reconcile(store, "test", "e2") == "COMPLETED"
    assert store.client.transact_write_items.call_count == 1


# 반출 중인 포장은 기존 수량과 만료일을 보존하고 같은 포장으로 되돌린다.
@pytest.mark.parametrize("cached", [False, True])
def test_inventory_state_return_preserves_stock(cached):
    store, record, medicine, raw = inventory_state_fixture()
    if cached:
        raw["medicines"] = [
            dict(medicine, identity_certainty="CANDIDATE", detail_source="RECENT_MFDS_SNAPSHOT")
        ]
    record["MOVEMENT_REQUESTED"]["movement"] = {"candidate": None, "reason": "NO_SINGLE_CHANGE"}
    package = {
        "pk": "PACKAGE#p1", "sk": "META", "package_id": "p1", "name": medicine["name"],
        "product_codes": [medicine["product_code"]], "state": "OUT", "box_id": "test",
        "last_sequence": 1, "active_out_event_id": "e1", "inventory": {"estimated_qty": 8},
        "expiry": {"actual_expiry": "2027-01-01", "verified": True},
    }
    store.inventory.scan.return_value = {"Items": [package]}
    assert reconcile(store, "test", "e2") == "COMPLETED"
    writes = store.client.transact_write_items.call_args.kwargs["TransactItems"]
    updated = writes[0]["Put"]["Item"]
    assert updated["state"] == "STORED" and updated["package_id"] == "p1"
    assert updated["inventory"] == package["inventory"] and updated["expiry"] == package["expiry"]
    if cached:
        assert updated["identity_certainty"] == "CANDIDATE"
    assert "active_out_event_id" not in updated and len(writes) == 2
    assert "state" in writes[0]["Put"]["ExpressionAttributeNames"].values()


# OCR 지연과 사진 불일치를 구분하고 확인 대기를 뒤늦게 자동 전환하지 않는다.
def test_inventory_state_waits_for_ocr_and_keeps_review():
    store, record, _, raw = inventory_state_fixture()
    closed = record.pop("SESSION_CLOSED")
    assert reconcile(store, "test", "e2") == "PROCESSING"
    record["SESSION_CLOSED"] = closed
    result = store.inventory.get_item.return_value
    store.inventory.get_item.return_value = {}
    assert reconcile(store, "test", "e2") == "PROCESSING"
    store.inventory.get_item.return_value = result
    raw["source"]["session_id"] = "other-session"
    assert reconcile(store, "test", "e2") == "REVIEW_REQUIRED"
    assert store.activity.update_item.call_args.kwargs["ExpressionAttributeValues"][":reason"] == "RECOGNITION_UNCERTAIN"
    raw["source"]["session_id"] = "s2"
    record["processing_status"] = "REVIEW_REQUIRED"
    assert reconcile(store, "test", "e2") == "REVIEW_REQUIRED"
    store.client.transact_write_items.assert_not_called()


# 같은 품목의 활성 포장이 둘이면 어느 포장도 자동 반출하지 않는다.
def test_inventory_state_multiple_active_packages_require_review():
    store, _, medicine, _ = inventory_state_fixture()
    stored = {"name": medicine["name"], "product_codes": [medicine["product_code"]], "state": "STORED"}
    store.inventory.scan.return_value = {"Items": [dict(stored, package_id="a"), dict(stored, package_id="b")]}
    assert reconcile(store, "test", "e2") == "REVIEW_REQUIRED"
    assert store.activity.update_item.call_args.kwargs["ExpressionAttributeValues"][":reason"] == "MULTIPLE_PACKAGES"
    store.client.transact_write_items.assert_not_called()


# 종료 사진이 없는 실패도 변경 없음으로 닫고 동일 응답을 재요청할 수 있다.
def test_review_none_is_idempotent():
    store, record, _ = store_fixture()
    record.pop("SESSION_CLOSED")
    record["processing_status"] = "REVIEW_REQUIRED"
    body = {"direction": "NONE", "productCode": None}
    assert resolve_review(store, "test", "e2", body)["processing_status"] == "COMPLETED"
    record.update(processing_status="COMPLETED", user_decision=body)
    assert resolve_review(store, "test", "e2", body)["processing_status"] == "COMPLETED"
    assert store.client.transact_write_items.call_count == 1
    with pytest.raises(ApiError):
        resolve_review(store, "test", "e2", {"direction": "OUT", "productCode": "000000001"})


# 확인된 포장 수량 또는 사용자 입력을 비어 있는 전체·잔여 수량에 보완한다.
def test_initial_quantity_backfill():
    store = Mock()
    store.package.return_value = {
        "first_registration_pending": False,
        "kind": "OTC",
        "product_codes": ["198700405"],
        "mfds_pack_quantity": Decimal(3),
        "inventory": {"stock_enabled": True, "estimated_qty": None, "initial_qty": None},
    }
    store.inventory.get_item.return_value = {"Item": {"form": "TABLET", "mfds_pack_sizes": [Decimal(3), Decimal(10)]}}
    confirm_initial(
        store, {"box": "test"}, "p1", {"condition": "NEW", "actualExpiry": None, "remainingQty": None}
    )
    values = store.initial.call_args.args[2]
    assert values[":inventory"]["initial_qty"] == values[":inventory"]["estimated_qty"] == 3
    assert values[":old_inventory"]["estimated_qty"] is None
    confirm_initial(store, {"box": "test"}, "p1", {"condition": "NEW", "actualExpiry": None, "remainingQty": 10})
    values = store.initial.call_args.args[2]
    assert values[":inventory"]["initial_qty"] == values[":inventory"]["estimated_qty"] == 10
    store.package.return_value["inventory"]["estimated_qty"] = 3
    with pytest.raises(ApiError, match="INVALID_INITIAL"):
        confirm_initial(store, {"box": "test"}, "p1", {"condition": "NEW", "actualExpiry": None, "remainingQty": 10})


# 새 약의 수량은 0이나 수량을 관리하지 않는 제형으로 저장하지 않는다.
def test_new_quantity_rejects_invalid_values():
    store = Mock()
    store.package.return_value = {"first_registration_pending": True, "kind": "OTC",
                                  "inventory": {"stock_enabled": True, "estimated_qty": None, "initial_qty": None}}
    for count in (0, -1):
        with pytest.raises(ApiError):
            confirm_initial(store, {"box": "test"}, "p1", {"condition": "NEW", "actualExpiry": None, "remainingQty": count})
    store.initial.assert_not_called()


# 허가 규격이 여러 개면 빈 수량을 유지하고, 단일 규격의 기존 포장만 채운다.
@pytest.mark.parametrize('sizes,selection,expected', [([3, 10], {}, None), ([3], {}, 3), ([3], {"mfds_pack_quantity": None}, None)])
def test_new_pack_size_requires_unambiguous_evidence(sizes, selection, expected):
    store, _, _, _ = inventory_state_fixture()
    store.package.return_value = {"kind": "OTC", "first_registration_pending": True,
                                  "product_codes": ["198700405"], **selection,
                                  "inventory": {"stock_enabled": True, "initial_qty": None, "estimated_qty": None}}
    store.inventory.get_item.return_value = {"Item": {"form": "TABLET", "mfds_pack_sizes": sizes}}
    confirm_initial(store, {"box": "test"}, "p1", {"condition": "NEW", "actualExpiry": None, "remainingQty": None})
    values = store.initial.call_args.args[2]
    assert (values.get(":inventory") or {}).get("estimated_qty") == expected


# 인식 이력이 앞 페이지를 채워도 세 번째 페이지의 제품과 포장을 끝까지 찾는다.
def test_inventory_reads_beyond_two_pages():
    table = Mock()
    table.scan.side_effect = [
        {"Items": [], "LastEvaluatedKey": {"pk": "a"}},
        {"Items": [], "LastEvaluatedKey": {"pk": "b"}},
        {"Items": []},
    ]
    assert read_inventory(table, "test")["inventory_status"] == "CONFIRMED"
    assert table.scan.call_count == 3


# 모르는 운영 OCR 버전은 자동 치환하지 않는다.
def test_ocr_patch_rejects_unknown_version():
    with pytest.raises(ValueError, match="UNREVIEWED_OCR_VERSION"):
        patch_ocr("unknown source")


# 사진·원문을 제외한 촬영 확인 항목만 웹에 노출한다.
def test_review_view_has_no_photo():
    store, record, _ = store_fixture()
    record.update(sk="CAPTURE#e2", processing_status="REVIEW_REQUIRED", secret_photo="never-return")
    store.records.return_value = [record]
    assert set(list_reviews(store, "test")[0]) == {"eventId", "occurredAt", "reason"}


# 같은 세션의 추정 품목만 웹에 전달하며 원래 재고에는 반영하지 않는다.
def test_review_view_matches_estimate_to_closed_session():
    store, record, _ = store_fixture()
    closed = {"package_image_key": "ocr-input/session/package.jpg", "session_id": "session"}
    record.update(sk="CAPTURE#e2", SESSION_CLOSED=closed, processing_status="REVIEW_REQUIRED")
    store.records.return_value = [record]
    raw = {
        "processing_status": "REVIEW_REQUIRED",
        "source": {"key": closed["package_image_key"], "session_id": "session"},
        "estimated_product": {"status": "ESTIMATED", "product_code": "200000001", "name": "일반약"},
    }
    store.inventory.get_item.return_value = {"Item": raw}
    result = list_reviews(store, "test")[0]["estimatedProduct"]
    assert (result["status"], result["productCode"]) == ("ESTIMATED", "200000001")
    raw["source"]["session_id"] = "other"
    assert "estimatedProduct" not in list_reviews(store, "test")[0]
    store.client.transact_write_items.assert_not_called()


# 실제 저장할 3D 좌표가 mm와 Decimal 계약을 따르는지 검사한다.
def test_geometry_reaches_inventory():
    _store, record, medicine = store_fixture()
    movement = record["MOVEMENT_REQUESTED"]
    movement["movement"].update(
        geometry={
            "position": {"x": 152.5, "y": 82.5, "z_estimated": 0, "certainty": "UNCERTAIN"},
            "size_class": "MEDIUM",
        }
    )
    movement["movement"]["candidate"]["box"] = [0.4, 0.4, 0.6, 0.6]
    package = transition(None, dict(medicine, session_id="s2"), movement)[0]
    assert package["position"]["x"] == Decimal("152.5")
    assert package["position"]["certainty"] == "UNCERTAIN"
    assert package["size_class"] == "MEDIUM"


# Pi 전용 matcher 의존성도 실제 배포 대상 모듈 목록에 포함한다.
def test_package_search_module_is_in_deployment_bundle():
    from deploy_pipeline_fixes import PACKAGE_OCR_MODULES

    assert 'package_matching' in PACKAGE_OCR_MODULES


# 운영 판독기의 최초 실패 뒤에만 조기 대조를 붙이고 재판독과 저장기는 유지한다.
def test_variant_patch_scope(monkeypatch):
    reader = """# 첫 판독 실패 후 기존 재판독을 수행한다.
def match(review, lines, context):
    for index in range(4):
        try:
            return review.checked(lines)
        except Exception as caught:
            if not caught:
                raise
            else:
                error = caught
            # 기존 검증을 통과하지 못한 첫 화면
            review.retry()
"""
    image = "reader = dict(\n                enable_mkldnn=False,\n)"
    original = deploy.replace_files(_empty_zip(), {
        "backend/verified_package.py": reader,
        "backend/image_ocr.py": image,
        "backend/storage.py": b"original",
    })
    with pytest.raises(ValueError, match="UNREVIEWED_OCR_VERSION"):
        deploy.prepare_variant_zip(original)
    monkeypatch.setattr(deploy, "VARIANT_BASE_ZIP_HASH", hashlib.sha256(original).hexdigest())
    with zipfile.ZipFile(io.BytesIO(deploy.prepare_variant_zip(original))) as archive:
        source = archive.read("backend/verified_package.py").decode()
        assert source.index("review.checked") < source.index("early=True") < source.index("review.retry")
        assert 'index == 0 and review.policy == "off"' in source
        assert b"cpu_threads=1" in archive.read("backend/image_ocr.py")
        assert archive.read("backend/storage.py") == b"original"


# 검토한 버전에서만 제목 대조 모듈을 바꾸고 기존 판독기와 저장기를 보존한다.
def test_stacked_zip_only_updates_estimator(monkeypatch):
    original = deploy.replace_files(_empty_zip(), {
        "backend/package_estimate.py": b"old",
        "backend/verified_package.py": b"reader",
        "backend/storage.py": b"storage",
    })
    with pytest.raises(ValueError, match="UNREVIEWED_OCR_VERSION"):
        deploy.prepare_stacked_zip(original)
    monkeypatch.setattr(deploy, "STACKED_BASE_ZIP_HASH", hashlib.sha256(original).hexdigest())
    with zipfile.ZipFile(io.BytesIO(deploy.prepare_stacked_zip(original))) as archive:
        assert b"stacked_evidence" in archive.read("backend/package_estimate.py")
        assert archive.read("backend/verified_package.py") == b"reader"
        assert archive.read("backend/storage.py") == b"storage"


# 검토한 운영 ZIP만 수정하고 저장 예외의 민감한 응답을 노출하지 않는다.
def test_snapshot_zip_preserves_reader_and_logs_only_error_code(monkeypatch, capsys, tmp_path):
    handler = '''# 합성 저장 실패를 재현한다.
def handle(stage, exc, event_id):
    for event in [event_id]:
        try:
            raise exc
        except Exception as exc:
            if isinstance(exc, ValueError):
                raise
            else:
                code, retryable = stage.upper() + "_SYSTEM_ERROR", True
    return code, retryable
'''
    payload = io.BytesIO()
    with zipfile.ZipFile(payload, "w") as archive:
        archive.writestr("backend/lambda_function.py", handler)
        archive.writestr("backend/permit_cache.py", b"old")
        archive.writestr("backend/verified_package.py", b"reader")
    original = payload.getvalue()
    with pytest.raises(ValueError, match="UNREVIEWED_OCR_VERSION"):
        deploy.prepare_snapshot_zip(original)
    monkeypatch.setattr(deploy, "SNAPSHOT_BASE_ZIP_HASH", hashlib.sha256(original).hexdigest())
    patched = deploy.prepare_snapshot_zip(original)
    with zipfile.ZipFile(io.BytesIO(patched)) as archive:
        assert archive.read("backend/verified_package.py") == b"reader"
        assert b"UpdateExpression" in archive.read("backend/permit_cache.py")
        (tmp_path / "snapshot_handler.py").write_bytes(archive.read("backend/lambda_function.py"))
    monkeypatch.syspath_prepend(str(tmp_path))
    exc = RuntimeError("private")
    exc.response = {"Error": {"Code": "AccessDeniedException", "Message": "private"}}
    with patch.dict(sys.modules):
        module = importlib.import_module("snapshot_handler")
        module.event_reference = Mock(return_value="masked")
        assert module.handle("storage", exc, "private") == ("STORAGE_SYSTEM_ERROR", True)
    assert capsys.readouterr().out.strip() == (
        "ocr_storage event_ref=masked type=RuntimeError reason=AccessDeniedException"
    )


# 실제 배포 소스 없이 기존 치환 대상의 들여쓰기와 함수 호출 형태만 재현한다.
@pytest.fixture
def reviewed_ocr_zip(monkeypatch):
    entry = """from backend.storage import DynamoStore
from backend.recognition import identify
PaddleReader = object
_reader = PaddleReader()

# 기존 이벤트 처리 모양을 재현한다.
def process(records):
    for record in records:
        try:
            previous = store.failure_snapshot(event_id)
            result = identify(ocr(data), api, min_score)
            store.save_result(event_id, result, checked_at, previous)
        except ValueError:
            raise
""".encode()
    recognition = """# 기존 품목 조회 위치를 재현한다.
def identify(cells, api, min_score=0.9):
    for cell in cells:
        item = {}
        if cell:
            item, p = resolve_product(cell, api, min_score, search_results)
            return item
""".encode()
    # 시험 동안만 합성 파일의 해시를 검토된 버전으로 간주한다.
    monkeypatch.setattr(deploy, "OCR_HASH", hashlib.sha256(entry).hexdigest())
    monkeypatch.setattr(deploy, "OCR_RECOGNITION_HASH", hashlib.sha256(recognition).hexdigest())
    return deploy.replace_files(
        _empty_zip(),
        {
            "backend/__init__.py": b"",
            "backend/lambda_function.py": entry,
            "backend/recognition.py": recognition,
            "backend/storage.py": b"DynamoStore = object\n",
            "other.bin": b"\x00\xff\x80",
        },
    )


# 디스크나 AWS 접근 없이 시험 ZIP의 시작 바이트열을 만든다.
def _empty_zip():
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w"):
        pass
    return stream.getvalue()


# 원래 ZIP에 없는 소스 경로를 참조하지 않고도 Pi 전용 모듈과 기존 진입점이 연결된다.
def test_ocr_zip_imports_and_keeps_original_storage(reviewed_ocr_zip, tmp_path, monkeypatch):
    replacements = deploy.prepare_ocr_files(reviewed_ocr_zip, include_package=True)
    legacy = deploy.replace_files(reviewed_ocr_zip, {"medikit_package_ocr/bedrock_vision.py": b""})
    payload = deploy.prepare_ocr_zip(legacy, include_package=True)
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        assert archive.testzip() is None
        assert len(archive.namelist()) == len(set(archive.namelist()))
        assert "medikit_package_ocr/bedrock_vision.py" not in archive.namelist()
        assert "medikit_package_ocr/gemini_vision.py" in archive.namelist()
        assert archive.read("backend/storage.py") == b"DynamoStore = object\n"
        assert archive.read("other.bin") == b"\x00\xff\x80"
    # 이미 패치한 ZIP을 다시 준비해도 중복 분기·모듈이 생기지 않는다.
    assert deploy.prepare_ocr_files(payload, include_package=True) == replacements
    path = tmp_path / "synthetic-ocr.zip"
    path.write_bytes(payload)
    monkeypatch.syspath_prepend(str(path))
    # 다른 테스트가 미리 불러온 모듈로 배포 구성 누락을 가리지 않는다.
    with patch.dict(sys.modules):
        for name in tuple(sys.modules):
            if name.partition(".")[0] in {"backend", "medikit_package_ocr"}:
                del sys.modules[name]
        entry = importlib.import_module("backend.lambda_function")
        assert entry._package_reader.legacy_reader is entry._reader
        for module in deploy.PACKAGE_OCR_MODULES:
            loaded = importlib.import_module(f"medikit_package_ocr.{module}")
            assert loaded.__file__.startswith(str(path))
        item = entry.identify([{"lines": []}], None, verified_product={"ITEM_SEQ": "900000001"})
        assert item == {"recognition_status": "SUCCEEDED", "product_code": "900000001"}


# 운영판의 독립 교정 규칙을 합성 값으로 표시하고 테스트에서만 이 ZIP을 승인한다.
@pytest.fixture
def dedicated_ocr_zip(reviewed_ocr_zip, monkeypatch):
    # 외부 저장기 없이도 새 판독기의 상대 import를 실제 공통 모듈로 점검한다.
    shared = {
        f"backend/{name}.py": (deploy.ROOT / "ocr-lambda/backend" / f"{name}.py").read_bytes()
        for name in ("recognition", "image_ocr", "mfds", "package_evidence", "package_matching")
    }
    payload = deploy.replace_files(
        reviewed_ocr_zip,
        {
            **shared,
            "backend/verified_package.py": """from .hybrid_matching import review_package
from .recognition import RecognitionError

class Reader:
    # 합성 네 프레임에서 첫 판독과 추가 판독의 영역을 순서대로 모은다.
    def match_package(self, image, min_score):
        box = (0, 0, 200, 100)
        readings = []
        for index, scale in enumerate((1, 2, 3, 4)):
            fresh = self._predict(image, box, package=True, scale_factor=scale, refined=index == 3)
            readings.append(fresh)
        return readings

    # 선행 판독에 실패한 포장의 합성 복구 경로를 실행한다.
    def recover(self, review, data, lines, error, context):
        return review.recover_verified(data, lines, error, context)
""".encode(),
            "backend/hybrid_matching.py": (
                b"from .bedrock_vision import review_package, vision_policy\r\n"
                b"dedicated_correction = True\r\n"
            ),
            "backend/bedrock_vision.py": b"",
        },
    )
    monkeypatch.setattr(deploy, "VERIFIED_OCR_ZIP_HASH", hashlib.sha256(payload).hexdigest())
    return payload


# 검토한 운영판은 기존 소스를 보존하며 새 모듈로 연결되고 일반 배포에서는 그대로 유지된다.
def test_dedicated_ocr_switches_only_vision(dedicated_ocr_zip, tmp_path, monkeypatch):
    assert deploy.prepare_ocr_zip(dedicated_ocr_zip, include_package=False) == dedicated_ocr_zip
    payload = deploy.prepare_ocr_zip(dedicated_ocr_zip, include_package=True)
    with (
        zipfile.ZipFile(io.BytesIO(dedicated_ocr_zip)) as before,
        zipfile.ZipFile(io.BytesIO(payload)) as after,
    ):
        assert after.testzip() is None
        assert set(before.namelist()) - set(after.namelist()) == {"backend/bedrock_vision.py"}
        assert set(after.namelist()) - set(before.namelist()) == {"backend/gemini_vision.py"}
        for name in set(after.namelist()).intersection(before.namelist()):
            expected = before.read(name)
            if name == "backend/hybrid_matching.py":
                expected = expected.replace(b".bedrock_vision", b".gemini_vision")
            if name == "backend/verified_package.py":
                expected = deploy._patch_verified_package(expected)
            assert after.read(name) == expected
    path = tmp_path / "dedicated-ocr.zip"
    path.write_bytes(payload)
    monkeypatch.syspath_prepend(str(path))
    with patch.dict(sys.modules):
        for name in tuple(sys.modules):
            if name.partition(".")[0] == "backend":
                del sys.modules[name]
        loaded = importlib.import_module("backend.verified_package")
        assert loaded.review_package.__module__ == "backend.gemini_vision"
        vision = importlib.import_module("backend.gemini_vision")
        assert vision.__file__.startswith(str(path))
        reader = loaded.Reader()
        image = object()
        reader._predict = Mock(side_effect=[["first"], ["second"], ["third"], ["fourth"]])
        with patch.object(vision, "supplement_title_regions", return_value=["first", "title"]) as fill:
            readings = reader.match_package(image, 0.93)
            fill.assert_called_once_with(reader, image, ["first"], 0.93)
            assert readings == [["first", "title"], ["second"], ["third"], ["fourth"]]
            assert reader._predict.call_count == 4
        with patch.object(vision, "review_unresolved", wraps=vision.review_unresolved) as compare:
            review = Mock(policy="always", metrics={}, ranked=[])
            args = (b"synthetic", [], None, object())
            assert reader.recover(review, *args) is review.recover_verified.return_value
            compare.assert_not_called()
            review.recover_verified.side_effect = RuntimeError()
            with pytest.raises(RuntimeError):
                reader.recover(review, *args)
            compare.assert_not_called()
            blocked = loaded.RecognitionError("matching", "TOO_MANY_SEARCH_QUERIES")
            review.recover_verified.side_effect = blocked
            review.review.side_effect = TimeoutError()
            with pytest.raises(loaded.RecognitionError) as caught:
                reader.recover(review, *args)
            assert caught.value is blocked
            compare.assert_called_once_with(review, args[0], args[3], blocked)
            review.review.assert_called_once_with(args[0], args[3], review.ranked)
            assert review.recover_verified.call_count == 3
            # 기존 경로가 호출을 시도한 뒤 보류한 경우에는 재전송하지 않는다.
            review.metrics["vision"] = {"calls": 1}
            with pytest.raises(loaded.RecognitionError) as repeated:
                reader.recover(review, *args)
            assert repeated.value is blocked and review.review.call_count == 1


# 비교 기능을 추가하기 전의 Gemini 연결과 복구 진입점을 합성한 ZIP만 승인한다.
@pytest.fixture
def gemini_ocr_zip(dedicated_ocr_zip, monkeypatch):
    with zipfile.ZipFile(io.BytesIO(dedicated_ocr_zip)) as archive:
        matcher = archive.read("backend/hybrid_matching.py")
    payload = deploy.replace_files(
        dedicated_ocr_zip,
        {
            "backend/hybrid_matching.py": matcher.replace(b".bedrock_vision", b".gemini_vision"),
            "backend/gemini_vision.py": (deploy.ROOT / "ocr-lambda/backend/gemini_vision.py").read_bytes(),
        },
        remove=("backend/bedrock_vision.py",),
    )
    monkeypatch.setattr(deploy, "GEMINI_OCR_ZIP_HASH", hashlib.sha256(payload).hexdigest())
    return payload


# 판독기와 포장 보완 진입점만 갱신하며 일반 배포에서는 교체하지 않는다.
def test_gemini_ocr_updates_reader_and_unresolved_review(gemini_ocr_zip, monkeypatch, tmp_path):
    assert deploy.prepare_ocr_files(gemini_ocr_zip, include_package=True) == {}
    assert deploy.prepare_ocr_zip(gemini_ocr_zip, include_package=True) == gemini_ocr_zip
    name = "backend/gemini_vision.py"
    source = tmp_path / "ocr-lambda" / name
    source.parent.mkdir(parents=True)
    source.write_bytes((deploy.ROOT / "ocr-lambda" / name).read_bytes() + b"\nrevision = 2\n")
    monkeypatch.setattr(deploy, "ROOT", tmp_path)
    assert deploy.prepare_ocr_zip(gemini_ocr_zip, include_package=False) == gemini_ocr_zip
    payload = deploy.prepare_ocr_zip(gemini_ocr_zip, include_package=True)
    with (
        zipfile.ZipFile(io.BytesIO(gemini_ocr_zip)) as before,
        zipfile.ZipFile(io.BytesIO(payload)) as after,
    ):
        assert after.testzip() is None
        assert set(after.namelist()) == set(before.namelist())
        entry = "backend/verified_package.py"
        assert {p for p in after.namelist() if before.read(p) != after.read(p)} == {name, entry}
        assert after.read(entry) == deploy._patch_verified_package(before.read(entry))
        assert after.read(name) == source.read_bytes()
    # 배포 결과물도 다음 갱신 시점에는 별도의 검토가 필요하다.
    with pytest.raises(ValueError, match="UNREVIEWED_OCR_VERSION"):
        deploy.prepare_ocr_zip(payload, include_package=True)


# 재검토를 위해 해시를 바꿔도 예상한 판독·보류 위치가 없거나 여러 개면 중단한다.
@pytest.mark.parametrize(
    "target",
    [
        b"        return review.recover_verified(data, lines, error, context)\n",
        b"            fresh = self._predict(image, box, package=True, scale_factor=scale, refined=index == 3)\n",
    ],
)
@pytest.mark.parametrize("copies", [0, 2])
def test_gemini_ocr_rejects_changed_recovery_site(gemini_ocr_zip, monkeypatch, copies, target):
    entry = "backend/verified_package.py"
    with zipfile.ZipFile(io.BytesIO(gemini_ocr_zip)) as archive:
        original = archive.read(entry)
    changed = deploy.replace_files(gemini_ocr_zip, {entry: original.replace(target, target * copies)})
    monkeypatch.setattr(deploy, "GEMINI_OCR_ZIP_HASH", hashlib.sha256(changed).hexdigest())
    with pytest.raises(ValueError, match="UNREVIEWED_OCR_VERSION"):
        deploy.prepare_ocr_zip(changed, include_package=True)


# 보완 함수 중 하나라도 누락한 판독기와 새 진입점이 함께 배포되지 않도록 한다.
@pytest.mark.parametrize("helper", [b"review_unresolved", b"supplement_title_regions"])
def test_gemini_ocr_requires_review_helper(gemini_ocr_zip, monkeypatch, tmp_path, helper):
    source = tmp_path / "ocr-lambda/backend/gemini_vision.py"
    source.parent.mkdir(parents=True)
    current = (deploy.ROOT / "ocr-lambda/backend/gemini_vision.py").read_bytes()
    source.write_bytes(current.replace(b"def " + helper + b"(", b"def renamed("))
    monkeypatch.setattr(deploy, "ROOT", tmp_path)
    with pytest.raises(ValueError, match="MISSING_GEMINI_REVIEW"):
        deploy.prepare_ocr_zip(gemini_ocr_zip, include_package=True)


# 판독기만 같은 미승인 ZIP도 거부하고, 재검토 시 잘못된 연결과 이전 공급자 잔존을 검사한다.
@pytest.mark.parametrize("member", ["backend/hybrid_matching.py", "backend/bedrock_vision.py"])
def test_gemini_ocr_rejects_drift_or_mixed_modules(gemini_ocr_zip, monkeypatch, member):
    changed = deploy.replace_files(gemini_ocr_zip, {member: b""})
    with pytest.raises(ValueError, match="UNREVIEWED_OCR_VERSION"):
        deploy.prepare_ocr_zip(changed, include_package=True)
    monkeypatch.setattr(deploy, "GEMINI_OCR_ZIP_HASH", hashlib.sha256(changed).hexdigest())
    with pytest.raises(ValueError, match="UNREVIEWED_OCR_VERSION"):
        deploy.prepare_ocr_zip(changed, include_package=True)


# 저장기만 달라져도 승인되지 않은 운영 ZIP에는 구형 패치와 새 판독기를 모두 적용하지 않는다.
@pytest.mark.parametrize("include_package", [True, False])
def test_dedicated_ocr_rejects_drift(dedicated_ocr_zip, include_package):
    changed = deploy.replace_files(dedicated_ocr_zip, {"backend/storage.py": b"changed = True\n"})
    with pytest.raises(ValueError, match="UNREVIEWED_OCR_VERSION"):
        deploy.prepare_ocr_zip(changed, include_package)


# 해시를 갱신할 때도 예상한 의존성 한 줄이 없으면 패키지 생성을 멈춘다.
def test_dedicated_ocr_rejects_changed_import(dedicated_ocr_zip, monkeypatch):
    changed = deploy.replace_files(dedicated_ocr_zip, {"backend/hybrid_matching.py": b""})
    monkeypatch.setattr(deploy, "VERIFIED_OCR_ZIP_HASH", hashlib.sha256(changed).hexdigest())
    with pytest.raises(ValueError, match="UNREVIEWED_OCR_VERSION"):
        deploy.prepare_ocr_zip(changed, include_package=True)


# 호환 어댑터만 준비하면 기존 품목 조회 모듈과 본문은 교체하지 않는다.
def test_ocr_zip_without_package_keeps_legacy_matcher(reviewed_ocr_zip):
    replacements = deploy.prepare_ocr_files(reviewed_ocr_zip, include_package=False)
    assert set(replacements) == {"backend/lambda_function.py", "backend/pi_contract.py"}
    assert b"bind_pi_event(head, bucket, key, event_id)" in replacements["backend/lambda_function.py"]
    assert b"result = identify(ocr(data), api, min_score)" in replacements["backend/lambda_function.py"]


# 진입점이나 허가정보 모듈이 검토한 버전과 다르면 파일 치환을 차단한다.
@pytest.mark.parametrize(
    "member,code",
    [
        ("backend/lambda_function.py", "UNREVIEWED_OCR_VERSION"),
        ("backend/recognition.py", "UNREVIEWED_OCR_RECOGNITION_VERSION"),
    ],
)
def test_ocr_zip_rejects_changed_source(reviewed_ocr_zip, member, code):
    changed = deploy.replace_files(reviewed_ocr_zip, {member: b"unreviewed = True\n"})
    with pytest.raises(ValueError, match=code):
        deploy.prepare_ocr_files(changed, include_package=True)


# 이전 패치의 표식만 있고 검증·중복 확인이 사라진 ZIP도 재배포 대상으로 인정하지 않는다.
@pytest.mark.parametrize(
    "member,marker",
    [
        ("backend/lambda_function.py", b"pi_completed(store, event_id, pi_source)"),
        ("backend/recognition.py", b"if verified_product is None:"),
    ],
)
def test_ocr_zip_rejects_partial_patch(reviewed_ocr_zip, member, marker):
    files = deploy.prepare_ocr_files(reviewed_ocr_zip, include_package=True)
    assert files[member].count(marker) == 1
    files[member] = files[member].replace(marker, b"if False:" if b"if " in marker else b"False")
    changed = deploy.replace_files(reviewed_ocr_zip, files)
    with pytest.raises(ValueError, match="UNREVIEWED_OCR"):
        deploy.prepare_ocr_files(changed, include_package=True)


# 같은 경로에 내용이 다른 파일을 넣어 검토 대상을 바꾸는 ZIP은 거부한다.
def test_ocr_zip_rejects_duplicate_members(reviewed_ocr_zip):
    payload = io.BytesIO(reviewed_ocr_zip)
    with zipfile.ZipFile(payload, "a") as archive, pytest.warns(UserWarning, match="Duplicate name"):
        archive.writestr("backend/storage.py", b"unreviewed = True\n")
    with pytest.raises(ValueError, match="DUPLICATE_OCR_ZIP_MEMBER"):
        deploy.prepare_ocr_files(payload.getvalue(), include_package=True)
