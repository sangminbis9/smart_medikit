"""합성 내부 사진으로 위치 복원과 재고 전이의 분리를 검사한다."""

import hashlib
import io
from unittest.mock import Mock

import pytest
from PIL import Image, ImageDraw

from capture_events import record_photo_placement
from interior_layout import SIZE, placement, read_frame
from read_api import package_view


# 벽에 붙은 세로 포장과 배경을 합성한다.
def frame():
    image = Image.new("RGB", SIZE, "white")
    ImageDraw.Draw(image).rectangle((0, 30, 24, 95), "darkorange")
    return image


# 내부 사진의 실제 바이트와 전송 메타데이터를 함께 만든다.
def fixture():
    buf = io.BytesIO()
    frame().save(buf, "JPEG")
    data = buf.getvalue()
    meta = {"event-id": "e2", "session-id": "s2", "sha256": hashlib.sha256(data).hexdigest()}
    s3 = Mock()
    s3.get_object.return_value = {"Body": io.BytesIO(data), "Metadata": meta}
    stage = dict(event_id="e2", session_id="s2", box_id="box", sequence=2,
                 package_capture_ok=False, interior_capture_ok=True, interior_image_key="p/s2/interior.jpg")
    return stage, s3, meta


# 같은 사진은 변화로 오인하지 않고 왼쪽 벽 근처의 상자를 찾는다.
def test_wall_and_no_change():
    assert placement(frame(), frame()) is None
    result = placement(frame(), Image.new("RGB", SIZE, "white"))
    assert result["geometry"]["position"]["x"] < 30
    assert result["candidate"]["box"][0] < .03


# 카메라가 조금 밀렸을 때 기존 포장의 잔상 대신 새 포장을 찾는다.
def test_camera_drift():
    before = frame()
    after = Image.new("RGB", SIZE, "white")
    after.paste(before, (3, -2))
    ImageDraw.Draw(after).rectangle((120, 20, 180, 56), "blue")
    assert placement(after, before)["geometry"]["position"]["x"] > 200


# 단계별 전송에서는 포장 플래그가 꺼져 있어도 내부 사진을 처리한다.
def test_stage_photo_without_package_flag():
    stage, s3, _ = fixture()
    store = Mock()
    store.records.return_value = []
    store.activity.get_item.return_value = {}
    record_photo_placement(store, s3, "bucket", "p/", stage)
    photo = store.activity.update_item.call_args.kwargs["ExpressionAttributeValues"][":photo"]
    assert photo["geometry"]["position"]["certainty"] == "UNCERTAIN"
    store.activity.get_item.return_value = {"Item": {"photo_placement": photo}}
    record_photo_placement(store, s3, "bucket", "p/", stage)
    s3.get_object.assert_called_once()
    store.inventory.update_item.assert_not_called()


# 세션 연결이 끊기거나 내용이 바뀐 사진으로 위치를 계산하지 않는다.
@pytest.mark.parametrize("field", ["event-id", "session-id", "sha256"])
def test_source_guard(field):
    stage, s3, meta = fixture()
    meta[field] = "different"
    with pytest.raises(ValueError, match="INTERIOR_SOURCE_MISMATCH"):
        read_frame(s3, "bucket", "p/", stage)


# 정규화된 실제 외곽만 전달하고 잘못된 외곽은 위치만 사용한다.
def test_read_ratios():
    item = dict(pk="PACKAGE#p", sk="META", package_id="p", box_id="box", kind="OTC",
                state="STORED", position=placement(frame())["geometry"]["position"],
                visual_box=[0, .2, .1, .8])
    result = package_view(item, {}, "box")
    assert result["position"]["width_fraction"] == .1
    assert result["position"]["depth_fraction"] == pytest.approx(.6)
    item["visual_box"] = [.8, .2, .1, .8]
    assert "width_fraction" not in package_view(item, {}, "box")["position"]
