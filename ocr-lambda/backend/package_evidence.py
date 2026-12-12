"""포장의 원래 판독 영역과 점수를 유지한 채 이름과 주변 속성 가설을 만든다."""

import math
import re
from collections import Counter
from decimal import Decimal

from .image_ocr import adjacent, box_overlap, combine, vertical_english
from .package_matching import ENGLISH_LABELS, korean_query, next_fragment
from .recognition import (
    BRAND_ALIASES,
    FORMS,
    NAME_MODIFIERS,
    NOISE,
    STRENGTH,
    candidate_name,
    fragment_kind,
    name_fields,
    normalize_name,
    official_fields,
)

_MAKER = re.compile(r"(?:제조(?:업체명|업자|업소|회사|사|원)|업체명)\s*[:：]?\s*")
_EXPLANATION = re.compile(r"효능|효과|용법|용량|사용법|주의사항|판매원|판매사|보관방법")
_NUMBER = re.compile(r"\d+(?:\.\d+)?")
_WHOLE_DENOMINATOR = re.compile(r"/(\d+)\.0+(?=(?:ml|g)$)")


# 띄어 읽힌 단위도 정리하되 숫자, 단위, 농도의 분모를 임의로 바꾸지 않는다.
def normalize_strength(value):
    if not isinstance(value, str) or re.search(r"\d\s+\d", value):
        return ""
    text = normalize_name(re.sub(r"\s+", "", value))
    # 수치 형식을 검사하기 전에는 소수점 중복이나 단위 누락을 보정하지 않는다.
    text = _WHOLE_DENOMINATOR.sub(r"/\1", text)
    if not STRENGTH.fullmatch(text):
        return ""
    for number in set(_NUMBER.findall(text)):
        if Decimal(number) <= 0:
            return ""
    return _NUMBER.sub(_decimal_text, text)


# 단위 변환이나 반올림 없이 소수점 이하의 불필요한 0만 제거한다.
def _decimal_text(match):
    value = format(Decimal(match[0]), "f")
    return value.rstrip("0").rstrip(".") if "." in value else value


# 공식 성분이 검증된 괄호만 분리하고 실제 허가 업체와 함량을 대조용으로 반환한다.
def official_package_fields(product, details=()):
    raw = product.get("ITEM_NAME")
    if not isinstance(raw, str) or not raw.strip() or re.search(r"\d\s+\d", raw):
        return None
    text = normalize_name(re.sub(r"\s+", "", raw))
    fields = official_fields(
        {**product, "ITEM_NAME": _WHOLE_DENOMINATOR.sub(r"/\1", text)}, details
    )
    if fields is None:
        return None
    fields["strengths"] = {normalize_strength(s) for s in fields["strengths"]}
    fields["manufacturer"] = product.get("ENTP_NAME") or None
    return fields if "" not in fields["strengths"] else None


# 영문 상표와 제형 사이 공백이 소실되기 전에 검증된 대응어만 구분한다.
def _word(match):
    word = match[0].lower()
    return ENGLISH_LABELS.get(word, BRAND_ALIASES.get(word, word))


# 원문은 그대로 두고 이름과 업체·설명 문구의 경계만 분리한다.
def _reading(raw, index):
    if not 0 < raw["score"] <= 1 or vertical_english(raw) or len(raw["text"]) > 180:
        return None
    prefix = _EXPLANATION.split(raw["text"], 1)[0]
    title, *company = _MAKER.split(prefix, 1)
    maker = company[0].strip() if company else None
    title = re.sub(r"^(?:일반의약품|전문의약품|제품명|약품명)\s*[:：]?\s*", "", title.strip())
    text = re.sub("[a-zA-Z]+", _word, title.strip(" :：|,"))
    if re.search(r"\d\s+\d", text):
        return None
    text = _WHOLE_DENOMINATOR.sub(r"/\1", normalize_name(re.sub(r"\s+", "", text)))
    if not text and not maker:
        return None
    if text not in ("mg", "ug", "ml", "%", "g"):
        text = korean_query(text) or text
    # 각 배율의 대안을 같은 물리 위치에서 두 번 읽은 근거로 세지 않는다.
    return {
        **raw,
        "text": text,
        "_letter": bool(re.fullmatch("[a-zA-Z]", title)),
        "maker": maker or None,
        "source": index,
        "originals": (raw,),
    }


# 숫자와 단위가 따로 검출되면 같은 줄에 밀착된 유일한 단위와만 묶는다.
def _join_units(parts):
    edges = []
    for i, part in enumerate(parts):
        if not _NUMBER.fullmatch(part["text"]):
            continue
        for j, other in enumerate(parts):
            if (
                other["source"] != part["source"]
                and other["text"]
                and not other["text"][0].isdigit()
                and adjacent(part, other)
                and abs((part.get("angle", 0) - other.get("angle", 0) + 90) % 180 - 90) <= 20
                and fragment_kind(part["text"] + other["text"])
                in {"strength", "package_size", "quantity"}
            ):
                edges.append((i, j))
    links = Counter(index for pair in edges for index in pair)
    paired = {i: j for i, j in edges if links[i] == links[j] == 1}
    used = set(paired.values())
    for i, part in enumerate(parts):
        if i in paired:
            unit = parts[paired[i]]
            yield {
                **part,
                **combine(part, unit),
                "originals": part["originals"] + unit["originals"],
            }
        elif i not in used:
            yield part


# 같은 줄, 제목 바로 아래 또는 제목 안쪽의 작은 인쇄 영역만 속성으로 연결한다.
def _near(left, right):
    if abs((left.get("angle", 0) - right.get("angle", 0) + 90) % 180 - 90) > 25:
        return False
    overlap, _, area = box_overlap(left, right)
    # 함량·제형 표시는 제목의 왼쪽이나 바로 위에도 인쇄될 수 있다.
    if (
        overlap >= area * 0.8
        or adjacent(left, right)
        or adjacent(left, right, below=True)
        or adjacent(right, left)
        or adjacent(right, left, below=True)
    ):
        return True
    x1, y1, x2, y2 = left["box"]
    a1, b1, a2, b2 = right["box"]
    # 큰 제목의 아래쪽에 살짝 겹쳐 인쇄된 작은 제형과 함량을 보존한다.
    return (
        y1 <= b1 <= y2 + min(y2 - y1, b2 - b1)
        and min(x2, a2) - max(x1, a1) >= min(x2 - x1, a2 - a1) * 0.5
    )


# 이미 제형·함량이 완성된 서로 다른 제품명을 하나의 제목으로 연결하지 않는다.
def _can_follow(left, right):
    if left["source"] == right["source"]:
        return False
    fields = name_fields(left["text"])
    # 같은 상표의 한글·영문 병기는 두 번 이어 붙이지 않는다.
    if len(fields["name"]) > 1 and fields["name"] == name_fields(right["text"])["name"]:
        return False
    if fields["form"] or fields["strengths"] or fields["quantities"]:
        return False
    return next_fragment(
        {"box": left["box"], "lines": [left]}, {"box": right["box"], "lines": [right]}
    )


# 한 단어와 그 오른쪽 또는 다음 줄의 조각을 함께 보존하고 검색 조합 수를 제한한다.
def _title_paths(titles):
    paths = [(title,) for title in titles]
    result = list(paths)
    for _ in range(2):
        following = []
        for path in paths:
            sources = {p["source"] for p in path}
            for other in titles:
                if other["source"] not in sources and _can_follow(path[-1], other):
                    following.append((*path, other))
                    if len(following) > 64:
                        # 미검토 조합이 있으면 잘린 결과를 단일 강한 근거로 사용하지 않는다.
                        return []
        paths = following
        if not paths:
            break
        result.extend(paths)
    return result


# 별도 속성은 제목과의 거리, 이어진 제형·단위의 위치로 소속을 판단한다.
def _observation(path, attributes, minimum):
    text = "".join(part["text"] for part in path)
    name = candidate_name(text)
    if not name or name in NAME_MODIFIERS:
        return None
    fields = name_fields(text)
    sources = {part["source"] for part in path}
    nearby = [
        part
        for part in attributes
        if part["source"] not in sources and any(_near(title, part) for title in path)
    ]
    # 제목 → 제형 → 함량 → 수량의 한 줄을 따라가되 다음 행으로 넘어가지 않는다.
    metadata = list(nearby)
    for _ in range(2):
        connected = {id(p) for p in metadata}
        following = [
            part
            for part in attributes
            if part["source"] not in sources
            and id(part) not in connected
            and any(adjacent(prev, part) for prev in nearby)
        ]
        if not following:
            break
        nearby = following
        metadata.extend(nearby)
    forms = {fields["form"]} if fields["form"] else set()
    sizes = set()
    makers = {p["maker"] for p in (*path, *metadata) if p["maker"]}
    for part in metadata:
        marker = part["text"]
        if fragment_kind(marker) == "package_size":
            size = re.fullmatch(r"(\d+(?:\.\d+)?)(ml|g)", marker)
            sizes.add((Decimal(size[1]), size[2]))
            continue
        extra = name_fields(marker)
        if extra["form"]:
            forms.add(extra["form"])
        fields["strengths"].update(extra["strengths"])
        fields["quantities"].update(extra["quantities"])
    strengths = {normalize_strength(s) for s in fields["strengths"]}
    conflicts = "" in strengths or any(
        len(values) > 1 for values in (forms, makers, strengths, sizes, fields["quantities"])
    )
    # 수량에 적힌 정·캡슐은 별도 수량으로 남기며 특정 세부 제형을 추정하지 않는다.
    form = next(iter(forms)) if len(forms) == 1 else None
    if form and any(unit in FORMS and not form.endswith(unit) for _, unit in fields["quantities"]):
        conflicts = True
    size = None
    if len(sizes) == 1:
        value, unit = next(iter(sizes))
        size = {"value": value, "unit": unit}
    score = min(part["score"] for part in path)
    boxes = [part["box"] for part in path]
    return {
        **fields,
        "form": form,
        "strengths": strengths,
        "manufacturer": next(iter(makers)) if len(makers) == 1 else None,
        "package_size": size,
        "score": Decimal(str(score)),
        "strong": not conflicts and all(p["score"] >= minimum for p in (*path, *metadata)),
        "conflicts": conflicts,
        "parts": tuple(p["originals"][0] for p in path),
        "metadata": tuple(raw for p in metadata for raw in p["originals"]),
        "box": [
            min(b[0] for b in boxes),
            min(b[1] for b in boxes),
            max(b[2] for b in boxes),
            max(b[3] for b in boxes),
        ],
    }


# 넓은 실제 제목과 여러 조각의 결합을 우선하되 독립적인 판독도 후보에 남긴다.
def _rank(hypothesis):
    area = sum(
        (p["box"][2] - p["box"][0]) * (p["box"][3] - p["box"][1]) for p in hypothesis["parts"]
    )
    return (not hypothesis["conflicts"], area * float(hypothesis["score"]), hypothesis["strong"])


# 저신뢰 문자도 검색용으로 보존하되 확정에 쓸 수 있는지는 별도 표시한다.
def package_hypotheses(lines, min_score=0.9):
    if not math.isfinite(min_score) or not 0 < min_score <= 1:
        raise ValueError("OCR_SCORE_CONFIGURATION_INVALID")
    parts = []
    for index, line in enumerate(lines):
        for raw in (line, *line.get("alternatives", ())):
            part = _reading(raw, index)
            if part:
                parts.append(part)
    # 지나치게 복잡한 문서를 잘라 단일 후보로 오인하지 않는다.
    if len(parts) > 100:
        return []
    titles, attributes = [], []
    for part in _join_units(parts):
        text = part["text"]
        if text == "g" and part["_letter"]:
            # 단위로 짝지어지지 않은 단일 G는 기존 상표 표지 규칙을 따른다.
            text = part["text"] = korean_query(text)
        if not text or not name_fields(text)["name"]:
            attributes.append(part)
        elif (
            not NOISE.search(text)
            and not re.search(r"의[약익]외품|효능|처방전|조제|연락처", text)
            and text not in {"mg", "ug", "ml", "%"}
            and (candidate_name(text) or re.fullmatch(r"[가-힣]|\d{1,4}", text))
        ):
            titles.append(part)
    if len(titles) > 32:
        return []
    hypotheses = []
    for path in _title_paths(titles):
        observation = _observation(path, attributes, max(0.9, min_score))
        if observation:
            hypotheses.append(observation)
    return sorted(hypotheses, key=_rank, reverse=True)
