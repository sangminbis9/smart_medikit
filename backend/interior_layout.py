"""닫힌 보관함 사진에서 새로 놓인 포장의 위치와 외곽을 찾는다."""

from collections import Counter
from decimal import Decimal
import hashlib
import io
import re

from PIL import Image, ImageChops, ImageFilter, ImageStat

SIZE = (192, 108)


# 사진의 방향을 유지하고 카메라 해상도 차이를 줄인다.
def thumbnail(content):
    with Image.open(io.BytesIO(content)) as image:
        if image.format != "JPEG" or image.width * image.height > 24000000:
            raise ValueError("INVALID_INTERIOR")
        image.draft("RGB", SIZE)
        return image.convert("RGB").resize(SIZE, Image.Resampling.BOX)


# 단계와 세션이 모두 일치하는 원본만 사용한다. 원본과 픽셀은 저장하지 않는다.
def read_frame(s3, bucket, prefix, stage):
    session = stage["session_id"]
    key = f"{prefix}{session}/interior.jpg"
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", session) or stage.get("interior_image_key") != key:
        raise ValueError("INTERIOR_KEY_MISMATCH")
    response = s3.get_object(Bucket=bucket, Key=key)
    meta = response.get("Metadata", {})
    with response["Body"] as body:
        data = body.read(12 * 1024 * 1024 + 1)
    if (len(data) > 12 * 1024 * 1024 or meta.get("event-id") != stage["event_id"]
            or meta.get("session-id") != session or hashlib.sha256(data).hexdigest() != meta.get("sha256")):
        raise ValueError("INTERIOR_SOURCE_MISMATCH")
    return thumbnail(data)


# 뚜껑이 조금 다르게 닫혀도 기존 포장 윤곽의 잔상이 적은 평행 이동을 찾는다.
def align(before, after):
    reference = after.convert("L")
    previous = before.convert("L")
    best = (float("inf"), 0, 0)
    for dy in range(-4, 5):
        for dx in range(-5, 6):
            delta = ImageChops.difference(reference, ImageChops.offset(previous, dx, dy))
            hist = delta.crop((7, 6, SIZE[0] - 7, SIZE[1] - 6)).histogram()
            cost = sum(min(i, 40) * count for i, count in enumerate(hist)) + 500 * (abs(dx) + abs(dy))
            best = min(best, (cost, dx, dy))
    _, dx, dy = best
    # 이동으로 비어 있는 가장자리는 변화량 계산에서 제외한다.
    result = after.copy()
    result.paste(before, (dx, dy))
    return result


# 가까운 차이 픽셀을 묶고 고립된 빛 반사와 벽 그림자를 제외한다.
def components(mask):
    w, h = mask.size
    pixels = bytearray(mask.tobytes())
    for start in range(len(pixels)):
        if not pixels[start]:
            continue
        todo = [start]
        pixels[start] = 0
        points = []
        while todo:
            index = todo.pop()
            x, y = index % w, index // w
            points.append((x, y))
            for other in (index - w, index + w, index - 1, index + 1):
                if 0 <= other < len(pixels) and pixels[other] and abs(other % w - x) <= 1:
                    pixels[other] = 0
                    todo.append(other)
        if len(points) >= w * h * 0.004:
            yield points


# 전후 조명 차이를 억제하고 첫 촬영에서는 바닥보다 채도와 무늬가 강한 영역을 찾는다.
def change_mask(after, before, *, local=True):
    gray = after.convert("L")
    if before is None:
        edges = ImageChops.difference(gray.filter(ImageFilter.MaxFilter(3)), gray.filter(ImageFilter.MinFilter(3)))
        saturation = after.convert("HSV").getchannel(1)
        mask = ImageChops.lighter(edges.point([255 * (i > 60) for i in range(256)]),
                                  saturation.point([255 * (i > 120) for i in range(256)]))
    else:
        # 카메라에 가까운 윗면과 바닥은 이동 폭이 달라 근처 색 범위까지 비교한다.
        if local:
            low = before.filter(ImageFilter.MinFilter(5))
            high = before.filter(ImageFilter.MaxFilter(5))
            before = ImageChops.lighter(low, ImageChops.darker(high, after))
        delta = ImageChops.difference(after, before)
        red, green, blue = delta.split()
        peak = ImageChops.lighter(red, ImageChops.lighter(green, blue))
        threshold = max(42, ImageStat.Stat(peak).median[0] + 32)
        mask = peak.point([255 * (i > threshold) for i in range(256)])
    mask = mask.filter(ImageFilter.MedianFilter(3))
    return mask.filter(ImageFilter.MaxFilter(7)).filter(ImageFilter.MinFilter(7))


# 가늘게 이어진 가장자리 잡음을 버리고 정규화한 포장 외곽을 산출한다.
def bounds_of(points):
    xs, ys = zip(*points)
    margin = int(len(points) * 0.025)
    x, y = sorted(xs), sorted(ys)
    return (x[margin], y[margin], x[-1 - margin] + 1, y[-1 - margin] + 1)


# 포장의 흰 바탕과 검은 글씨는 빼고 대표 인쇄색을 구한다.
def package_color(image, bounds):
    colors = Counter()
    for r, g, b in image.crop(bounds).get_flattened_data():
        if max(r, g, b) - min(r, g, b) > 48 and max(r, g, b) > 85:
            colors[(r // 40, g // 40, b // 40)] += 1
    if not colors:
        return "#a4b9bc"
    return "#" + "".join(f"{min(240, c * 40 + 24):02x}" for c in colors.most_common(1)[0][0])


# 작은 반사광, 화면 전체에 걸친 조명 변화는 포장으로 쓰지 않는다.
def main_region(mask):
    w, h = mask.size
    best, winner = 0, None
    for points in components(mask):
        left, top, right, bottom = bounds_of(points)
        width, depth = (right - left) / w, (bottom - top) / h
        if not (0.035 < width < 0.75 and 0.04 < depth < 0.86 and width * depth < 0.42):
            continue
        if len(points) > best:
            best, winner = len(points), (left, top, right, bottom)
    return winner


# 실제 포장 크기는 알 수 없으므로 화면에 보인 폭과 깊이로 상대 크기를 정한다.
def placement(after, before=None):
    w, h = after.size
    if before is not None:
        before = align(before, after)
    winner = main_region(change_mask(after, before))
    # 흰 포장 위 흰 튜브처럼 주변 색이 비슷하면 정렬한 두 장을 직접 비교한다.
    if before is not None and not winner:
        winner = main_region(change_mask(after, before, local=False))
    if not winner:
        return None
    left, top, right, bottom = winner
    box = [Decimal(str(round(v, 5))) for v in (left / w, top / h, right / w, bottom / h)]
    area = float((box[2] - box[0]) * (box[3] - box[1]))
    size = "SMALL" if area < .075 else "LARGE" if area > .17 else "MEDIUM"
    position = {"x": (box[0] + box[2]) * 305 / 2, "y": (box[1] + box[3]) * 165 / 2,
                "z_estimated": 0, "certainty": "UNCERTAIN" if before is None else "ESTIMATED"}
    return {"candidate": {"box": box}, "geometry": {"position": position, "size_class": size},
            "color": package_color(after, winner)}


# 가장 가까운 이전 닫힘 사진을 사용한다. OCR 확인 대기 사진도 물리적 변화의 기준이다.
def locate_session(s3, bucket, prefix, stage, records):
    current = read_frame(s3, bucket, prefix, stage)
    previous = {}
    for record in records:
        other = record.get("SESSION_CLOSED") or {}
        if (other.get("box_id") == stage["box_id"] and other.get("interior_capture_ok")
                and other.get("session_id") == record.get("session_id")
                and previous.get("sequence", 0) < other.get("sequence", 0) < stage["sequence"]):
            previous = other
    before = None
    if previous:
        try:
            before = read_frame(s3, bucket, prefix, previous)
        except Exception as exc:
            print("INTERIOR_REFERENCE_UNAVAILABLE", type(exc).__name__)
    return placement(current, before)
