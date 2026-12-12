"""식별과 이동 결과를 합쳐 재고·반출 확인·알림을 원자적으로 기록한다."""

import hashlib
import math
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from activity_api import ACTIVITY_TABLE, INVENTORY_TABLE, identifier, timestamp


# 겹치는 보관 포장 위에 상대 크기 기준 높이를 더하되 실측 높이로 표시하지 않는다.
def stack_geometry(movement, packages, previous):
    geometry = movement.get('geometry')
    bounds = movement.get('candidate', {}).get('box')
    if not isinstance(geometry, dict) or not bounds or len(bounds) != 4:
        return movement
    bounds = [float(v) for v in bounds]
    dimensions = geometry.get('dimensions', {})
    width, height = float(dimensions.get('width', 305)), float(dimensions.get('height', 190))
    level = 0.0
    for package in packages:
        old = package.get('visual_box')
        if package == previous or package.get('state') != 'STORED' or not old or len(old) != 4:
            continue
        old = [float(v) for v in old]
        overlap_width = max(0, min(bounds[2], old[2]) - max(bounds[0], old[0]))
        overlap_height = max(0, min(bounds[3], old[3]) - max(bounds[1], old[1]))
        smaller_area = min((bounds[2] - bounds[0]) * (bounds[3] - bounds[1]),
                           (old[2] - old[0]) * (old[3] - old[1]))
        # 근소한 경계 겹침은 적층 증거로 사용하지 않는다.
        if smaller_area > 0 and overlap_width * overlap_height / smaller_area >= .25:
            ratio = {'SMALL': .23, 'MEDIUM': .3, 'LARGE': .4}.get(package.get('size_class'), .3)
            floor = float((package.get('position') or {}).get('z_estimated', 0))
            level = max(level, floor + min(height * .24, width * ratio * .23))
    position = {**geometry.get('position', {}), 'z_estimated': Decimal(str(round(min(level, height * .7), 2)))}
    if level:
        position['certainty'] = 'UNCERTAIN'
    return {**movement, 'geometry': {**geometry, 'position': position}}


# 서로 다른 순서로 도착한 결과라도 같은 세션의 식별·이동만 결합한다.
def transition(package, recognition, movement, now=None):
    if recognition.get("session_id") != movement.get("session_id"):
        raise ValueError("SESSION_MISMATCH")
    code = recognition.get("product_code")
    if not isinstance(code, str) or len(code) != 9 or not code.isdigit():
        return None
    candidate = movement.get("movement", {}).get("candidate")
    if not candidate or candidate.get("direction") not in ("IN", "OUT"):
        return None
    event_id = identifier(movement["event_id"])
    box = identifier(movement["box_id"])
    sequence = movement["sequence"]
    if isinstance(sequence, Decimal) and sequence == sequence.to_integral_value():
        sequence = int(sequence)
    if type(sequence) is not int or sequence < 1:
        raise ValueError("INVALID_SEQUENCE")
    occurred = movement["captured_at"]
    timestamp(occurred)
    if package and (package.get("box_id") != box or package.get("last_sequence", 0) >= sequence):
        return None
    direction = candidate["direction"]
    if direction == "OUT" and (not package or package.get("state") != "STORED"):
        return None
    # 다른 보관함으로 보존한 과거 포장과 새 등록의 키가 충돌하지 않게 한다.
    package_id = package["package_id"] if package else f"{box[:60]}-{code}-{hashlib.sha256(event_id.encode()).hexdigest()[:12]}"
    identifier(package_id)
    updated = dict(package or {"pk": f"PACKAGE#{package_id}", "sk": "META", "package_id": package_id,
                              "box_id": box, "kind": "OTC", "product_codes": [code],
                              "name": recognition["name"], "first_registration_pending": True, "first_stored_at": occurred,
                              "inventory": {"stock_enabled": recognition.get("form") in ("TABLET", "CAPSULE"),
                                            "initial_qty": None, "estimated_qty": None}})
    # 후보 자동 선택과 검증된 식별은 포장 단위로 구분한다.
    if recognition.get("identity_certainty") == "CANDIDATE":
        updated["identity_certainty"] = "CANDIDATE"
    # 새 포장의 대조 결과를 저장하고, 재반입에서는 비어 있던 규격만 보완한다.
    if (direction == "IN" and "mfds_pack_quantity" in recognition
            and (package is None or (package.get("mfds_pack_quantity") is None
                                     and recognition["mfds_pack_quantity"] is not None))):
        updated["mfds_pack_quantity"] = recognition["mfds_pack_quantity"]
    updated.update(state="STORED" if direction == "IN" else "OUT", last_sequence=sequence,
                   movement_certainty="ESTIMATED", last_event_id=event_id)
    if direction == "IN" and package:
        # 재반입한 포장은 과거 위치와 적층 높이를 물려받지 않는다.
        for field in ("position", "size_class", "visual_box", "photo_sequence"):
            updated.pop(field, None)
    geometry = movement.get('movement', {}).get('geometry')
    if direction == 'IN' and isinstance(geometry, dict):
        position = geometry.get('position') or {}
        coordinates = [position.get(key) for key in ('x', 'y', 'z_estimated')]
        if (all(isinstance(v, (int, float, Decimal)) and not isinstance(v, bool)
                and math.isfinite(float(v)) and 0 <= v <= 10000 for v in coordinates)
                and position.get('certainty') in ('ESTIMATED', 'UNCERTAIN')
                and geometry.get('size_class') in ('SMALL', 'MEDIUM', 'LARGE')):
            updated['position'] = {key: Decimal(str(position[key])) for key in ('x', 'y', 'z_estimated')}
            updated['position']['certainty'] = position['certainty']
            updated['size_class'] = geometry['size_class']
            updated['visual_box'] = [Decimal(str(v)) for v in candidate.get('box', [])]
    notification = None
    activity = None
    if direction == "OUT":
        updated.update(active_out_event_id=event_id, out_at=occurred)
        # 포장을 폐기하더라도 복용 이력을 당시 식약처 품목코드와 연결한다.
        activity = {"pk": f"BOX#{box}", "sk": f"OUT#{event_id}", "eventType": "OUT", "eventId": event_id,
                    "packageId": package_id, "medicineName": updated["name"], "occurredAt": occurred, "productCode": code,
                    "movementCertainty": "ESTIMATED", "status": "PENDING", "quantity": None, "recordedAt": None,
                    "unit": recognition.get("form") if recognition.get("form") in ("TABLET", "CAPSULE") else "OTHER",
                    "disposalDueAt": (timestamp(occurred) + timedelta(hours=24)).isoformat()}
        notification = {"kind": "OUT_CONFIRMATION", "event_id": event_id, "medicine_name": updated["name"]}
    else:
        updated.pop("active_out_event_id", None)
        updated.pop("out_at", None)
        updated.pop("disposal_certainty", None)
        if package is None:
            notification = {"kind": "INITIAL_REGISTRATION", "package_id": package_id}
    if notification:
        notification.update(pk=f"BOX#{box}", sk=f"NOTICE#{event_id}", notification_id=event_id,
                            occurred_at=occurred, delivery_status="PENDING")
    return updated, activity, notification


# 재반입이나 이후 반출의 식별자가 달라지면 이전 폐기 예약을 무효화한다.
def disposal_due(package, event, now):
    return (package.get("state") == "OUT"
            and package.get("active_out_event_id") == event.get("eventId")
            and package.get("out_at") == event.get("occurredAt")
            and now >= timestamp(event["occurredAt"]) + timedelta(hours=24))


# 포장 변경과 이력·알림을 한 번의 조건부 트랜잭션에 포함한다.
def persist_transition(store, previous, result, capture=None):
    updated, activity, notification = result
    put = {"TableName": INVENTORY_TABLE, "Item": store.encode(updated)}
    if previous is None:
        put["ConditionExpression"] = "attribute_not_exists(pk)"
    else:
        put.update(ConditionExpression="#box = :box AND #seq = :seq",
                   ExpressionAttributeNames={"#box": "box_id", "#seq": "last_sequence"},
                   ExpressionAttributeValues=store.encode({":box": previous["box_id"], ":seq": previous.get("last_sequence", 0)}))
        if "last_sequence" not in previous:
            put["ConditionExpression"] = "#box = :box AND attribute_not_exists(#seq)"
            del put["ExpressionAttributeValues"][":seq"]
        # 복용 확인·정보 수정·폐기가 동시에 일어나면 이전 상태로 덮어쓰지 않는다.
        for index, field in enumerate(('inventory', 'expiry', 'first_registration_pending', 'state')):
            name, value = f'#guard{index}', f':guard{index}'
            put['ExpressionAttributeNames'][name] = field
            if field in previous:
                put['ConditionExpression'] += f' AND {name}={value}'
                put['ExpressionAttributeValues'].update(store.encode({value: previous[field]}))
            else:
                put['ConditionExpression'] += f' AND attribute_not_exists({name})'
    writes = [{"Put": put}]
    for item in (activity, notification):
        if item:
            writes.append({"Put": {"TableName": ACTIVITY_TABLE, "Item": store.encode(item),
                                    "ConditionExpression": "attribute_not_exists(pk)"}})
    if capture:
        writes.append({'Update': capture})
    store.client.transact_write_items(TransactItems=writes)


# 24시간 경과를 실제 폐기 확인과 구분해 조건부로 저장한다.
def expire_outbound(store, box, now=None):
    now = now or datetime.now(timezone.utc)
    for event in store.events(box):
        try:
            package = store.package(box, event["packageId"])
            if not disposal_due(package, event, now):
                continue
            store.inventory.update_item(Key={"pk": package["pk"], "sk": "META"},
                UpdateExpression="SET #state=:disposed, disposal_certainty=:estimated",
                ConditionExpression="#state=:out AND active_out_event_id=:id AND out_at=:at",
                ExpressionAttributeNames={"#state": "state"},
                ExpressionAttributeValues={":disposed": "DISPOSED", ":estimated": "ESTIMATED", ":out": "OUT",
                                           ":id": event["eventId"], ":at": event["occurredAt"]})
        except Exception:
            # 누락·이동된 포장이나 한 항목의 오류가 다른 반출과 알림을 막지 않는다.
            print('OUTBOUND_MAINTENANCE_ITEM_SKIPPED')
