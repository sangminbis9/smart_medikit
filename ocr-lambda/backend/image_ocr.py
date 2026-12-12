"""문서 형식과 관계없이 전체 이미지에서 위치가 검증된 제품 후보를 만든다."""

import math
import os
import re
from operator import itemgetter

from .recognition import (
    candidate_name,
    fragment_kind,
    name_fields,
    normalize_name,
    reading_combinations,
)


class ImageError(Exception):
    # 이미지 오류를 원문 없는 사유 코드로 전달한다.
    def __init__(self, code):
        super().__init__(code)
        self.code = code


# 실제 포맷과 픽셀 수를 검증하고 이미지를 해석한다.
def read_image(data):
    import cv2
    import numpy as np

    if not data.startswith((b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n")):
        raise ImageError("INVALID_IMAGE")
    image = cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_COLOR)
    if image is None or image.shape[0] * image.shape[1] > 20_000_000:
        raise ImageError("INVALID_IMAGE")
    return image


# 균일한 외곽 배경에서만 모든 유의미한 전경을 포함하는 확대 영역을 구한다.
def foreground_region(image):
    import cv2
    import numpy as np

    height, width = image.shape[:2]
    scale = min(1.0, 960 / max(height, width))
    sample = cv2.resize(image, None, fx=scale, fy=scale) if scale < 1 else image
    edges = np.concatenate([sample[0], sample[-1], sample[:, 0], sample[:, -1]]).astype(np.float32)
    background = np.median(edges, axis=0)
    if np.percentile(np.linalg.norm(edges - background, axis=1), 90) > 20:
        return None
    mask = np.linalg.norm(sample.astype(np.float32) - background, axis=2) > 35
    ys, xs = np.nonzero(mask)
    if len(xs) < 16:
        return None
    x1, y1, x2, y2 = (
        int(xs.min() / scale),
        int(ys.min() / scale),
        int((xs.max() + 1) / scale),
        int((ys.max() + 1) / scale),
    )
    pad = max(8, round(max(x2 - x1, y2 - y1) * 0.05))
    box = [max(0, x1 - pad), max(0, y1 - pad), min(width, x2 + pad), min(height, y2 + pad)]
    if (box[2] - box[0]) * (box[3] - box[1]) > height * width * 0.65:
        return None
    return box


# 높이·수평 거리·겹침을 함께 검사하여 가까운 조각만 연결한다.
def adjacent(left, right, *, below=False):
    x1, y1, x2, y2 = left["box"]
    a1, b1, a2, b2 = right["box"]
    height, other = max(1, y2 - y1), max(1, b2 - b1)
    if max(height, other) / min(height, other) > 4:
        return False
    if below:
        overlap = min(x2, a2) - max(x1, a1)
        return -other * 0.2 <= b1 - y2 <= height * 1.2 and overlap >= min(x2 - x1, a2 - a1) * 0.5
    return (
        # 기울어진 글자의 외접 사각형은 겹칠 수 있지만 중심 순서는 유지해야 한다.
        -min(x2 - x1, a2 - a1) * 0.35 <= a1 - x2 <= height * 1.2
        and (a1 + a2) > (x1 + x2)
        and min(y2, b2) - max(y1, b1) >= min(height, other) * 0.5
    )


# 검증된 상표 조각 또는 명시적 제형·함량만 결합 대상으로 삼는다.
def can_join(left, right):
    tail = left.get("parts", [left])[-1]
    if abs((tail.get("angle", 0) - right.get("angle", 0) + 90) % 180 - 90) > 15:
        return False
    # 수량·함량의 숫자와 단위가 분리된 경우 먼저 한 부가정보로 묶는다.
    if re.fullmatch(r"\d+(?:\.\d+)?", normalize_name(left["text"])):
        return fragment_kind(left["text"] + right["text"]) in {"quantity", "strength"}
    left_texts = [
        "".join(part["text"] for part in parts)
        for parts in reading_combinations(left.get("parts", [left]))
    ]
    if not any(candidate_name(text) for text in left_texts):
        return False
    if fragment_kind(right["text"]) in {"form", "strength"}:
        return True
    # 기존 검증된 조각은 유지하고 새 이름의 결합 가설은 공식 품목 대조 단계에서 다룬다.
    pairs = {
        "모드": {"코", "코s", "코에스"},
        "모드코": {"s", "에스"},
        "화이투벤": {"큐", "큐플러스"},
        "화이투벤큐": {"플러스", "코프", "노즈"},
        "화이투벤큐플러스": {"코프", "노즈"},
        "탁센": {"400"},
        "탁센400": {"이부프로펜", "이부프로펜연질캡슐"},
    }
    return any(
        normalize_name(right["text"]) in pairs.get(normalize_name(text), set())
        for text in left_texts
    )


# 결합한 구성 요소를 보존하여 이름과 부가정보 점수를 분리한다.
def combine(left, right):
    return {
        "text": left["text"].strip() + right["text"].strip(),
        "score": min(left["score"], right["score"]),
        "box": [
            min(left["box"][0], right["box"][0]),
            min(left["box"][1], right["box"][1]),
            max(left["box"][2], right["box"][2]),
            max(left["box"][3], right["box"][3]),
        ],
        "parts": left.get("parts", [left]) + right.get("parts", [right]),
    }


# 상표 구성 조각은 마지막 글자와의 기울어진 배치도 확인한다.
def fragment_adjacent(left, right, *, below=False):
    if adjacent(left, right, below=below):
        return True
    tail = left.get("parts", [left])[-1]
    if can_join(left, right) and adjacent(tail, right, below=below):
        return True
    if not below and fragment_kind(right["text"]) == "form":
        # 작은 제형은 큰 제목의 오른쪽 하단에 붙는 포장 표기도 허용한다.
        x1, y1, x2, y2 = tail["box"]
        a1, b1, a2, b2 = right["box"]
        height, other = y2 - y1, b2 - b1
        return (
            height * 0.2 <= other <= height * 0.65
            and a1 >= x1
            and a2 > x2
            and -other * 0.25 <= a1 - x2 <= height * 0.35
            and y2 - height * 0.5 <= (b1 + b2) / 2 <= y2 + other * 0.4
        )
    if not below or fragment_kind(right["text"]) != "name" or not can_join(left, right):
        return False
    x1, y1, x2, y2 = tail["box"]
    a1, b1, a2, b2 = right["box"]
    height, other = y2 - y1, b2 - b1
    return (
        max(height, other) <= min(height, other) * 4
        and (b1 + b2) - (y1 + y2) >= min(height, other) * 0.5
        and -other * 0.55 <= b1 - y2 <= height * 1.2
        and min(x2, a2) - max(x1, a1) >= min(x2 - x1, a2 - a1) * 0.5
    )


# 같은 줄에서도 공간·의미 조건을 모두 만족한 유일한 연결만 수행한다.
def merge_lines(lines):
    rows = sorted((dict(line) for line in lines), key=itemgetter("box"))
    changed = True
    while changed:
        changed = False
        for index, right in enumerate(rows):
            owners = [
                i
                for i, left in enumerate(rows)
                if i != index and fragment_adjacent(left, right) and can_join(left, right)
            ]
            if len(owners) == 1:
                owner = owners[0]
                rows[owner] = combine(rows[owner], right)
                rows.pop(index)
                changed = True
                break
    return rows


# 함량 유무와 무관하게 인접한 제형·함량을 연결하고 포장 수량은 분리한다.
def join_fragments(lines):
    rows = merge_lines(lines)
    changed = True
    while changed:
        changed = False
        for index, right in enumerate(rows):
            owners = [
                i
                for i, left in enumerate(rows)
                if i != index
                and fragment_adjacent(left, right, below=True)
                and can_join(left, right)
            ]
            if len(owners) == 1:
                owner = owners[0]
                rows[owner] = combine(rows[owner], right)
                rows.pop(index)
                changed = True
                break
    return rows


# 약품 목록의 제품 제목과 인접 함량만 남기고 설명·개인정보는 검색에서 제외한다.
def product_row_titles(lines):
    titles = []
    for line in lines:
        text = line["text"].strip()
        if re.search(r"[.…]", text) and re.search(r"정|캡슐|캅셀|액|시럽", text):
            # 소수점 함량은 잘림 기호와 구분한다.
            if re.search(r"\.{2,}|…|\.$", text):
                raise ImageError("TRUNCATED_PRODUCT_NAME")
        text = re.sub(r"^\((?:한|비|급여|비급여)\)\s*", "", text)
        if name_fields(text)["form"] and candidate_name(text):
            titles.append({**line, "text": text})
    strengths = [
        line
        for line in lines
        if fragment_kind(line["text"]) == "strength"
        and any(adjacent(title, line) for title in titles)
    ]
    return titles + strengths


# 열 제목 또는 반복되는 약품명·분류 쌍을 근거로 제품 목록의 검색 범위를 좁힌다.
def select_product_rows(lines):
    headers = [
        line
        for line in lines
        if normalize_name(line["text"])
        in {"약품명/성분", "약품명및성분", "약명/성분", "약품명", "제품명"}
    ]
    selected = []
    for header in headers:
        x1, top, x2, bottom = header["box"]
        height = max(1, bottom - top)
        boundaries = [
            line["box"][0]
            for line in lines
            if line["box"][0] > x2
            and abs(line["box"][1] - top) < height
            and re.search(r"복약|투약|횟수|일수", line["text"])
        ]
        right = min(boundaries) if boundaries else x2 + height * 5
        selected.extend(
            line
            for line in lines
            if line["box"][1] > bottom
            and x1 - height <= line["box"][0] < right
            and line["box"][2] <= right + height
        )
    if headers:
        # 제목 아래에 제품이 없으면 개인정보 영역으로 검색 범위를 다시 넓히지 않는다.
        return product_row_titles(selected)
    pairs = []
    for label in lines:
        if not name_fields(label["text"])["form"] and not re.search(r"\.{2,}|…", label["text"]):
            continue
        if any(
            description["box"][0] >= label["box"][2]
            and abs(description["box"][1] - label["box"][1])
            <= max(3, label["box"][3] - label["box"][1])
            and re.match(r"^\[(?!비\]|급여)", description["text"].strip())
            for description in lines
        ):
            pairs.append(label)
    if len(pairs) >= 2:
        lefts = [line["box"][0] for line in pairs]
        heights = [line["box"][3] - line["box"][1] for line in pairs]
        if max(lefts) - min(lefts) <= max(heights) * 2:
            top = min(line["box"][1] for line in pairs)
            bottom = max(line["box"][1] for line in pairs)
            selected = [
                line
                for line in lines
                if min(lefts) - max(heights) <= line["box"][0] <= max(lefts) + max(heights)
                and top <= line["box"][1] <= bottom
            ]
            return product_row_titles(selected)
    return None


# 전체 OCR 영역에서 제품명 후보를 만들고 유일하게 가까운 부가정보만 연결한다.
def group_lines(lines):
    product_rows = select_product_rows(lines)
    rows = join_fragments(product_rows if product_rows is not None else lines)
    candidates = [
        {"box": line["box"], "lines": line.get("parts", [line]), "metadata": []}
        for line in rows
        if any(
            candidate_name("".join(part["text"] for part in parts))
            or (fragment_kind(line["text"]) == "name"
                and re.fullmatch(r"[가-힣]", normalize_name(line["text"])))
            for parts in reading_combinations(line.get("parts", [line]))
        )
    ]
    # 문자처럼 보인다는 이유만으로 주변 문구까지 필수 약품으로 간주하지 않는다.
    tallest = max((name_height(cell) for cell in candidates
                   if candidate_name("".join(p["text"] for p in cell["lines"]))), default=0)
    for cell in candidates:
        fields = name_fields("".join(part["text"] for part in cell["lines"]))
        evidence = (
            "fragment"
            if len(fields["name"]) == 1
            else "row"
            if product_rows is not None
            else "form"
            if fields["form"] or fields["strengths"]
            else "title"
            if name_height(cell) >= tallest * 0.6
            else "lexical"
        )
        cell["evidence"] = evidence
        cell["required"] = evidence not in {"lexical", "fragment"}
        text = normalize_name("".join(part["text"] for part in cell["lines"]))
        if product_rows is None and re.fullmatch(r"[a-z]+", text):
            # 영문 로고와 영문 상표는 공식 품목에 일치할 때만 제품으로 승격한다.
            cell.update(evidence="lexical", required=False)
    for line in rows:
        if fragment_kind(line["text"]) not in {"quantity", "manufacturer", "package_size"}:
            continue
        owners = [
            candidate
            for candidate in candidates
            if adjacent(candidate, line)
            or adjacent(candidate, line, below=True)
            or adjacent(line, candidate, below=True)
        ]
        if len(owners) == 1:
            owners[0]["metadata"].append(line)
    if len(candidates) > 25:
        raise ImageError("TOO_MANY_PRODUCTS")
    return candidates


# 결합 상자 대신 이름을 읽은 글자 조각의 높이를 제품 제목 근거로 사용한다.
def name_height(cell):
    return max(
        (
            min(part["box"][3] - part["box"][1], part["box"][2] - part["box"][0])
            for part in cell["lines"]
            if fragment_kind(part["text"]) == "name"
        ),
        default=0,
    )


# 두 영역의 교집합과 각 면적을 계산한다.
def box_overlap(left, right):
    x1, y1, x2, y2 = left["box"]
    a1, b1, a2, b2 = right["box"]
    intersection = max(0, min(x2, a2) - max(x1, a1)) * max(0, min(y2, b2) - max(y1, b1))
    return intersection, max(1, (x2 - x1) * (y2 - y1)), max(1, (a2 - a1) * (b2 - b1))


# 재검출 결과를 같은 위치의 판독 대안으로 통합하고 다른 제품 영역은 보존한다.
def reconcile_regions(original, refined):
    retained, updated = [], [dict(line) for line in refined]
    for old in original:
        overlaps, equivalents = [], []
        for index, new in enumerate(updated):
            intersection, old_area, new_area = box_overlap(old, new)
            if intersection / min(old_area, new_area) >= 0.7:
                overlaps.append((index, new))
            if intersection / max(old_area, new_area) >= 0.6:
                equivalents.append((intersection / (old_area + new_area - intersection), index))
        # 주변 작은 상자의 겹침 여부와 무관하게 같은 위치의 판독부터 하나로 통합한다.
        if equivalents:
            _, index = max(equivalents)
            updated[index] = choose_reading(old, updated[index])
            continue
        if not overlaps:
            retained.append(old)
            continue
        children = [new for _, new in overlaps]
        if len(children) == 1 and old["score"] < 0.9 <= children[0]["score"]:
            intersection, old_area, new_area = box_overlap(old, children[0])
            if intersection / new_area >= 0.9 and new_area / old_area >= 0.3:
                continue
        old_height = old["box"][3] - old["box"][1]
        # 큰 검출 상자 안에서 둘 이상의 겹치지 않는 작은 줄이 확인되면 줄 분리를 우선한다.
        split = (
            len(children) >= 2
            and all(new["box"][3] - new["box"][1] <= old_height * 0.8 for new in children)
            and all(box_overlap(old, new)[0] / box_overlap(old, new)[2] >= 0.8 for new in children)
            and all(
                box_overlap(a, b)[0] / min(box_overlap(a, b)[1:]) < 0.25
                for i, a in enumerate(children)
                for b in children[i + 1 :]
            )
        )
        if split:
            continue
        retained.append(old)
    return sorted(retained + updated, key=itemgetter("box"))


# 같은 물리 영역의 점수를 부풀리지 않고 확신 높은 판독 충돌을 보존한다.
def choose_reading(old, new):
    # 같은 수량의 단위만 잘린 판독은 숫자가 완전히 일치할 때만 보완한다.
    for full, partial in ((old, new), (new, old)):
        if min(full["score"], partial["score"]) >= 0.9 and fragment_kind(full["text"]) == "quantity":
            digits = re.match(r"\d+", normalize_name(full["text"]))
            if digits and digits.group() == normalize_name(partial["text"]):
                return full
    same = normalize_name(old["text"]) == normalize_name(new["text"])
    conflict = (
        not same
        and min(old["score"], new["score"]) >= 0.9
        and (
            candidate_name(old["text"])
            or candidate_name(new["text"])
            or fragment_kind(old["text"]) != "name"
            or fragment_kind(new["text"]) != "name"
        )
    )
    if conflict:
        a, b = name_fields(old["text"]), name_fields(new["text"])
        # 이름 철자 대안은 공식 품목으로 판정하되 함량·제형·수량 충돌은 숨기지 않는다.
        if (
            fragment_kind(old["text"]) != "name"
            or fragment_kind(new["text"]) != "name"
            or any(a[key] and b[key] and a[key] != b[key] for key in ("form", "strengths", "quantities"))
        ):
            raise ImageError("OCR_TEXT_CONFLICT")
    selected = new if new["score"] > old["score"] else old
    variants = {}
    readings = [old, new] if conflict else [selected]
    readings += old.get("alternatives", []) + new.get("alternatives", [])
    for line in readings:
        key = normalize_name(line["text"])
        if key not in variants or line["score"] > variants[key]["score"]:
            variants[key] = {field: line[field] for field in ("text", "score", "box", "angle", "quad") if field in line}
    if len(variants) > 3:
        raise ImageError("TOO_MANY_OCR_ALTERNATIVES")
    selected = normalize_name(max(variants.values(), key=itemgetter("score"))["text"])
    result = variants[selected]
    if len(variants) > 1:
        result = {
            **result,
            "alternatives": [value for key, value in variants.items() if key != selected],
        }
    return result


# 큰 상표 영역을 여백과 함께 최대 두 개 선택하고 동일 영역의 중복 재검출을 막는다.
def product_regions(lines, shape):
    height, width = shape[:2]
    proposals = []
    ranked = sorted(lines, key=region_area, reverse=True)
    for line in ranked:
        x1, y1, x2, y2 = line["box"]
        if y2 - y1 < max(24, height * 0.1) or x2 - x1 < 30:
            continue
        pad = max(8, int((y2 - y1) * 0.3))
        box = [max(0, x1 - pad), max(0, y1 - pad), min(width, x2 + pad), min(height, y2 + pad)]
        region = {"box": box}
        if any(
            box_overlap(region, other)[0] / min(box_overlap(region, other)[1:]) > 0.5
            for other in proposals
        ):
            continue
        proposals.append(region)
        if len(proposals) == 2:
            break
    return [region["box"] for region in proposals]


# 영역 면적으로 큰 검출 상자를 먼저 재검사한다.
def region_area(line):
    x1, y1, x2, y2 = line["box"]
    return (x2 - x1) * (y2 - y1)


# 긴 세로 영어와 단일 상표 글자를 원래 좌표·각도로 구분한다.
def vertical_english(line):
    text = line["text"]
    x1, y1, x2, y2 = line["box"]
    angle = line.get("angle", 0)
    return bool(
        len(re.findall(r"[a-zA-Z]", text)) > 1
        and re.fullmatch(r"[a-zA-Z0-9\s®™.-]+", text)
        and (abs(angle) >= 65 or (abs(angle) < 15 and y2 - y1 > (x2 - x1) * 1.8))
    )


# 재판독으로 함량·제형·제품 번호를 바꾸지 않고 한 음절 차이의 상표 대안만 허용한다.
def _same_title_attributes(original, alternative):
    old, new = name_fields(original), name_fields(alternative)
    left, right = old["name"], new["name"]
    return (
        len(left) == len(right) >= 3
        and sum(x != y for x, y in zip(left, right)) == 1
        and re.findall(r"\d+", left) == re.findall(r"\d+", right)
        and all(old[k] == new[k] for k in ("form", "strengths", "quantities"))
    )


class PaddleReader:
    # 모델은 컨테이너에 미리 포함하고 워밍 실행 동안 한 번만 초기화한다.
    def __init__(self):
        self.engine = None

    # 공식 한국어 PP-OCRv5 모델의 로컬 경로만 사용한다.
    def _engine(self):
        if self.engine is None:
            from paddleocr import PaddleOCR

            root = os.environ.get("OCR_MODEL_DIR", "/opt/models")
            if not all(
                os.path.isfile(os.path.join(root, name, "inference.yml")) for name in ("det", "rec")
            ):
                raise RuntimeError("OCR_MODELS_NOT_FOUND")
            self.engine = PaddleOCR(
                device="cpu",
                ocr_version="PP-OCRv5",
                lang="korean",
                text_detection_model_name="PP-OCRv5_mobile_det",
                text_detection_model_dir=root + "/det",
                text_recognition_model_name="korean_PP-OCRv5_mobile_rec",
                text_recognition_model_dir=root + "/rec",
                use_doc_orientation_classify=False,
                use_doc_unwarping=False,
                use_textline_orientation=False,
                enable_mkldnn=False,
                text_recognition_batch_size=1,
            )
        return self.engine

    # 모델 출력을 검증하고 확대·잘라내기 전 원본 좌표로 돌려놓는다.
    def _predict(self, image, source_box, *, refined=False, package=False, scale_factor=1,
                 deskew_angle=0):
        import cv2
        import numpy as np

        x1, y1, x2, y2 = source_box
        crop = image[y1:y2, x1:x2]
        inverse = None
        if deskew_angle:
            h, w = crop.shape[:2]
            matrix = cv2.getRotationMatrix2D((w / 2, h / 2), deskew_angle, 1)
            c, s = abs(matrix[0, 0]), abs(matrix[0, 1])
            rotated_w, rotated_h = math.ceil(h * s + w * c), math.ceil(h * c + w * s)
            matrix[0, 2] += rotated_w / 2 - w / 2
            matrix[1, 2] += rotated_h / 2 - h / 2
            # 원본 해상도의 큰 회전 버퍼를 만들지 않고 제한 크기로 직접 변환한다.
            rotation_scale = min(1, 2048 / max(rotated_w, rotated_h))
            matrix *= rotation_scale
            size = (min(2048, math.ceil(rotated_w * rotation_scale)),
                    min(2048, math.ceil(rotated_h * rotation_scale)))
            crop = cv2.warpAffine(crop, matrix, size, borderValue=(255, 255, 255))
            inverse = cv2.invertAffineTransform(matrix)
        crop_h, crop_w = crop.shape[:2]
        options = {"text_rec_score_thresh": 0.0}
        if package and scale_factor != 1:
            scale = min(scale_factor, 2048 / max(crop.shape[:2]))
            crop = cv2.resize(crop, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
        elif package and not refined and max(crop.shape[:2]) > 1280:
            # 고해상도 Pi 사진의 첫 검출 해상도를 제한해 Lambda 메모리 여유를 확보한다.
            scale = 1280 / max(crop.shape[:2])
            crop = cv2.resize(crop, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
        if package and not refined:
            options.update(
                text_det_limit_side_len=2048 if scale_factor != 1 else 1280,
                text_det_limit_type="max",
            )
        if refined:
            # 검출 상자 확장을 줄이고 최대 960픽셀에서 순차 추론하여 메모리를 제한한다.
            scale = min(3.0, 960 / max(crop.shape[:2]))
            crop = cv2.resize(crop, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
            options.update(
                text_det_limit_side_len=960, text_det_limit_type="max", text_det_unclip_ratio=1.1
            )
        scale_x, scale_y = crop.shape[1] / crop_w, crop.shape[0] / crop_h
        predictions = list(self._engine().predict(crop, **options))
        if len(predictions) != 1:
            raise ImageError("OCR_OUTPUT_INVALID")
        output = predictions[0]
        try:
            texts, scores, polys = output["rec_texts"], output["rec_scores"], output["rec_polys"]
            if len(texts) != len(scores) or len(texts) != len(polys) or len(texts) > 2000:
                raise ImageError("OCR_OUTPUT_INVALID")
            lines = []
            for text, score, poly in zip(texts, scores, polys):
                poly = np.asarray(poly, dtype=float)
                score = float(score)
                if (
                    not isinstance(text, str)
                    or not math.isfinite(score)
                    or not 0 <= score <= 1
                    or poly.shape != (4, 2)
                    or not np.isfinite(poly).all()
                ):
                    raise ImageError("OCR_OUTPUT_INVALID")
                if text.strip():
                    quad = poly / [scale_x, scale_y]
                    if inverse is not None:
                        quad = cv2.transform(quad[None, ...], inverse)[0]
                    quad += [x1, y1]
                    box = [
                        max(x1, int(quad[:, 0].min())),
                        max(y1, int(quad[:, 1].min())),
                        min(x2, int(round(quad[:, 0].max()))),
                        min(y2, int(round(quad[:, 1].max()))),
                    ]
                    if box[2] <= box[0] or box[3] <= box[1]:
                        raise ImageError("OCR_OUTPUT_INVALID")
                    # 잘라낸 가장자리의 불완전한 글자는 기존 전체 이미지 판독을 대체하지 않는다.
                    if refined and (
                        (x1 > 0 and box[0] - x1 < 3)
                        or (y1 > 0 and box[1] - y1 < 3)
                        or (x2 < image.shape[1] and x2 - box[2] < 3)
                        or (y2 < image.shape[0] and y2 - box[3] < 3)
                    ):
                        continue
                    line = {"text": text, "score": score, "box": box}
                    if package:
                        direction = quad[1] - quad[0]
                        angle = (math.degrees(math.atan2(direction[1], direction[0])) + 90) % 180 - 90
                        line.update(angle=angle, quad=quad.tolist())
                        if vertical_english(line):
                            continue
                    lines.append(line)
        except (KeyError, TypeError, ValueError, IndexError):
            raise ImageError("OCR_OUTPUT_INVALID") from None
        return lines

    # 이미 검출한 제목 사각형만 원근 보정한 뒤 밝은 글자와 어두운 글자를 따로 읽는다.
    def reread_package_titles(self, image, lines, minimum):
        import cv2
        import numpy as np

        pipeline = getattr(self.engine, "paddlex_pipeline", None)
        recognizer = getattr(getattr(pipeline, "_pipeline", pipeline), "text_rec_model", None)
        if not callable(recognizer):
            return []
        crops, targets = [], []
        for part in sorted(lines, key=region_area, reverse=True):
            if not part.get("quad") or not candidate_name(part["text"]):
                continue
            quad = np.asarray(part["quad"], dtype=np.float32)
            w, h = np.linalg.norm(quad[0] - quad[1]), np.linalg.norm(quad[1] - quad[2])
            if w < 24 or h < 12 or w < h or h < image.shape[0] * 0.035:
                continue
            scale = min(1, 960 / w, 256 / h)
            width, height = round(w * scale), round(h * scale)
            if min(width, height) < 8:
                continue
            dest = np.float32([[0, 0], [width - 1, 0], [width - 1, height - 1], [0, height - 1]])
            crop = cv2.warpPerspective(
                image,
                cv2.getPerspectiveTransform(quad, dest),
                (width, height),
                borderMode=cv2.BORDER_REPLICATE,
            )
            gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
            ink = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)[1]
            positive = cv2.cvtColor(ink, cv2.COLOR_GRAY2BGR)
            crops.extend([positive, cv2.bitwise_not(positive)])
            targets.append(part)
            if len(targets) == 3:
                break
        if not targets:
            return []
        try:
            results = list(recognizer(crops))
        except Exception:
            # 선택적 인식기 호출이 지원되지 않으면 기존 확대 경로를 유지한다.
            return []
        if len(results) != len(crops):
            return []
        extra = []
        for index, original in enumerate(targets):
            variants = {}
            for result in results[2 * index : 2 * index + 2]:
                try:
                    text, confidence = result["rec_text"], float(result["rec_score"])
                except (KeyError, ValueError, TypeError, IndexError):
                    continue
                if (
                    not isinstance(text, str)
                    or not minimum <= confidence <= 1
                    or not candidate_name(text)
                ):
                    continue
                variants.setdefault(normalize_name(text), []).append((text, confidence))
            # 다른 철자는 양쪽 극성이 모두 같은 판독일 때에만 공식 대조용 대안으로 추가한다.
            for key, values in variants.items():
                if key == normalize_name(original["text"]):
                    if original["score"] >= minimum:
                        continue
                elif len(values) != 2 or not _same_title_attributes(original["text"], key):
                    continue
                text, confidence = min(values, key=itemgetter(1))
                extra.append({**original, "text": text, "score": confidence})
        return extra

    # 포장 전체 판독이 약하면 큰 제목과 오른쪽 제형을 포함해 한 번만 확대한다.
    def refine_package_cells(self, image, lines, diagnostics=None):
        height, width = image.shape[:2]
        ranked = [line for line in lines if candidate_name(line["text"])]
        if ranked:
            x1, y1, x2, y2 = max(ranked, key=region_area)["box"]
            pad = max(12, y2 - y1)
            box = [
                max(0, x1 - pad),
                max(0, y1 - pad),
                min(width, x2 + pad),
                min(height, y2 + pad),
            ]
        else:
            box = foreground_region(image) or [
                width // 8,
                height // 8,
                width - width // 8,
                height - height // 8,
            ]
        refined = self._predict(image, box, refined=True)
        if diagnostics is not None:
            diagnostics.regions(refined, image.shape, pass_index=1, source_box=box)
        return group_lines(reconcile_regions(lines, refined))

    # 세로로 긴 저신뢰 제목 조각은 자동 90도 회전을 거치지 않고 기존 인식기로 다시 읽는다.
    def _retry_upright(self, image, cells, diagnostics):
        import cv2

        targets, crops, seen = [], [], set()
        for index, cell in enumerate(cells):
            if not cell.get("required", True):
                continue
            for part_index, part in enumerate(cell["lines"]):
                x1, y1, x2, y2 = part["box"]
                key = tuple(part["box"])
                if key in seen or not 0 <= part["score"] < 0.9 or (y2 - y1) / max(1, x2 - x1) < 1.5:
                    continue
                if len(targets) == 8:
                    break
                seen.add(key)
                crop = image[y1:y2, x1:x2]
                if max(crop.shape[:2]) > 960:
                    scale = 960 / max(crop.shape[:2])
                    crop = cv2.resize(crop, None, fx=scale, fy=scale)
                crops.append(crop)
                targets.append((index, part_index, part))
        if not targets:
            return cells
        # PaddleX의 기존 인식기를 재사용하며 두 번째 모델을 메모리에 올리지 않는다.
        pipeline = getattr(self._engine(), "paddlex_pipeline", None)
        pipeline = getattr(pipeline, "_pipeline", pipeline)
        recognizer = getattr(pipeline, "text_rec_model", None)
        if not callable(recognizer):
            raise ImageError("OCR_RUNTIME_INCOMPATIBLE")
        results = list(recognizer(crops))
        if len(results) != len(targets):
            raise ImageError("OCR_OUTPUT_INVALID")
        summaries = []
        for (index, part_index, part), result in zip(targets, results):
            try:
                text, score = result["rec_text"], float(result["rec_score"])
                if not isinstance(text, str) or not math.isfinite(score) or not 0 <= score <= 1:
                    raise ImageError("OCR_OUTPUT_INVALID")
            except (KeyError, TypeError, ValueError):
                raise ImageError("OCR_OUTPUT_INVALID") from None
            accepted = normalize_name(text) == normalize_name(part["text"]) and score >= 0.9
            summaries.append(
                {
                    "candidate_index": index,
                    "part_index": part_index,
                    "box": part["box"],
                    "score_before": part["score"],
                    "score_after": score,
                    "accepted": accepted,
                }
            )
            if accepted:
                part["score"] = score
        if diagnostics is not None:
            diagnostics.upright(summaries)
        return cells

    # 작은 제형이 큰 제품명 상자에 겹치면 실제 경계로 나눠 기존 인식기로 재검증한다.
    def _refine_word_boundaries(self, image, lines):
        import cv2

        targets, crops = [], []
        forms = [
            row for row in lines if fragment_kind(row["text"]) == "form" and row["score"] >= 0.9
        ]
        for index, line in enumerate(lines):
            if fragment_kind(line["text"]) != "name":
                continue
            x1, y1, x2, y2 = line["box"]
            height = y2 - y1
            neighbors = [
                form
                for form in forms
                if x1 + height < form["box"][0] < x2 < form["box"][2]
                and 0.3 * height <= form["box"][3] - form["box"][1] <= 0.85 * height
                and min(y2, form["box"][3]) - max(y1, form["box"][1])
                >= (form["box"][3] - form["box"][1]) * 0.8
            ]
            if len(neighbors) != 1 or len(targets) >= 4:
                continue
            boundary = neighbors[0]["box"][0]
            pad = max(2, round(height * 0.1))
            crop = image[
                max(0, y1 - pad) : min(image.shape[0], y2 + pad),
                max(0, x1 - pad) : min(image.shape[1], boundary + pad),
            ]
            if max(crop.shape[:2]) > 960:
                scale = 960 / max(crop.shape[:2])
                crop = cv2.resize(crop, None, fx=scale, fy=scale)
            gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
            binary = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)[1]
            crops.extend([crop, cv2.cvtColor(binary, cv2.COLOR_GRAY2BGR)])
            targets.append((index, [x1, y1, boundary, y2]))
        if not targets:
            return lines
        pipeline = getattr(self._engine(), "paddlex_pipeline", None)
        recognizer = getattr(getattr(pipeline, "_pipeline", pipeline), "text_rec_model", None)
        if not callable(recognizer):
            raise ImageError("OCR_RUNTIME_INCOMPATIBLE")
        predictions = list(recognizer(crops))
        if len(predictions) != len(crops):
            raise ImageError("OCR_OUTPUT_INVALID")
        refined = list(lines)
        for offset, (index, box) in enumerate(targets):
            readings = []
            for output in predictions[offset * 2 : offset * 2 + 2]:
                try:
                    text, score = output["rec_text"], float(output["rec_score"])
                    if not isinstance(text, str) or not math.isfinite(score) or not 0 <= score <= 1:
                        raise ImageError("OCR_OUTPUT_INVALID")
                except (KeyError, ValueError, TypeError):
                    raise ImageError("OCR_OUTPUT_INVALID") from None
                if score >= 0.9 and candidate_name(text) and not name_fields(text)["form"]:
                    readings.append({"text": text, "score": score, "box": box})
            if readings:
                selected = readings[0]
                for other in readings[1:]:
                    selected = choose_reading(selected, other)
                refined[index] = selected
        return refined

    # 전체 OCR 뒤 저해상도·큰 상표 영역을 같은 모델로 최대 세 번 더 검출한다.
    def __call__(self, data, diagnostics=None):
        image = read_image(data)
        height, width = image.shape[:2]
        full_box = [0, 0, width, height]
        lines = self._predict(image, full_box)
        if diagnostics is not None:
            diagnostics.regions(lines, image.shape)
        regions = product_regions(lines, image.shape)
        foreground = foreground_region(image)
        # 약봉투의 열 제한은 최종 후보 추출에서도 유지하며 임의의 문서 종류를 요구하지 않는다.
        if max(height, width) < 960 or regions or foreground:
            for index, box in enumerate([foreground or full_box] + regions, start=1):
                refined = self._predict(image, box, refined=True)
                refined = self._refine_word_boundaries(image, refined)
                if diagnostics is not None:
                    diagnostics.regions(refined, image.shape, pass_index=index, source_box=box)
                lines = reconcile_regions(lines, refined)
        if not lines:
            raise ImageError("NO_TEXT")
        return self._retry_upright(image, group_lines(lines), diagnostics)
