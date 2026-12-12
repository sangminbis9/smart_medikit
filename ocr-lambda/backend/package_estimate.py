"""엄격 대조가 보류된 단일 포장에서 확인할 공식 품목 한 건을 찾는다."""

import logging
import re

from .hybrid_matching import _brand_and_form, _maker, _plausible, _rows
from .image_ocr import adjacent, box_overlap
from .mfds import ApiError
from .package_evidence import _near, normalize_strength, official_package_fields
from .permit_cache import recent_permit
from .product_index import get_index, partial_queries, permit_candidate, product_row, score
from .recognition import (
    FORMS,
    NAME_MODIFIERS,
    RecognitionError,
    canonical_brand,
    name_fields,
    normalize_name,
)

ESTIMATABLE = {
    "PRODUCT_NOT_FOUND",
    "NO_PRODUCT_NAME",
    "LOW_OCR_CONFIDENCE",
    "AMBIGUOUS_PRODUCT",
    "TOO_MANY_SEARCH_QUERIES",
    "API_RESULT_LIMIT",
}


# 제목의 실제 관측 영역이 겹치는지 검사해 동일 제목의 다른 판독을 비교한다.
def same_title(left, right):
    for a in left["parts"]:
        for b in right["parts"]:
            overlap, a_area, b_area = box_overlap(a, b)
            if overlap >= 0.5 * min(a_area, b_area):
                return True
    return False


# 같은 영역에서 분리 판독한 플러스·큐 등의 표시와 다른 제품은 후보에서 제외한다.
def variant_conflict(hypothesis, others, target):
    observed = hypothesis["name"]
    for other in others:
        if other["score"] < 0.75 or not same_title(hypothesis, other):
            continue
        text = other["name"]
        if text.startswith(observed) and len(text) > len(observed):
            suffix = text[len(observed) :]
            if suffix in NAME_MODIFIERS and suffix not in target:
                return True
        if text in NAME_MODIFIERS and text in observed and text not in target:
            return True
    # 결합된 관측 이름 자체에 있는 변형 표지도 유사도만으로 버리지 않는다.
    return any(observed.endswith(word) and not target.endswith(word) for word in NAME_MODIFIERS)


# 분리된 다른 공식 제목이 명확할 때는 단일 제품을 제안하지 않는다.
def separate_product(hypothesis, others, code, rows):
    for other in others:
        if (
            other["score"] < 0.85
            or same_title(hypothesis, other)
            or other["name"] == hypothesis["name"]
            or not (other["form"] or other["strengths"])
        ):
            continue
        if any(
            other_code != code and score(other["name"], row["ITEM_NAME"]) == 1
            for other_code, row in rows.items()
        ):
            return True
    return False


# 품목명에서 확인 가능한 제형·함량 충돌을 제외하고 제조사는 순위에 반영한다.
def attribute_points(hypothesis, fields):
    _, form = _brand_and_form(hypothesis, canonical_brand(fields["name"]))
    strength, actual = hypothesis["strengths"], fields["strengths"]
    if (
        (form and fields["form"] and form != fields["form"])
        or (strength and actual and strength != actual)
        or any(
            fields["form"] and not fields["form"].endswith(unit)
            for _, unit in hypothesis["quantities"]
            if unit in FORMS
        )
    ):
        return None
    points = 0.055 * bool(form and form == fields["form"])
    points += 0.06 * bool(strength and strength == actual)
    if hypothesis["manufacturer"] and fields["manufacturer"]:
        points += (
            0.045
            if _maker(hypothesis["manufacturer"]) == _maker(fields["manufacturer"])
            else -0.045
        )
    return points


# 제품명에 성분 괄호가 있어도 후보의 제형·함량은 허가명 본문 기준으로 비교한다.
def candidate_fields(row):
    fields = official_package_fields(row)
    if fields is None:
        full_name = normalize_name(row["ITEM_NAME"])
        # 제품명 본문의 첫 괄호 뒤는 허가명의 부기이며 추정 점수에 사용하지 않는다.
        name = full_name.split("(", 1)[0]
        if not name:
            return None
        fields = name_fields(name)
        fields["manufacturer"] = row.get("ENTP_NAME")
    return fields


# 기존 식약처 검색 결과, 공식 색인, 관측 문자열의 부분 검색을 활용한다.
def candidate_rows(review, hypotheses):
    rows = _rows(review.matcher)
    index = get_index()
    queries = list(dict.fromkeys(h["name"] for h in hypotheses))[:6]
    for name in queries:
        rows.extend(index.search(name, limit=20))
    terms = [term for name in queries for term in (name, *partial_queries(name))]
    for term in dict.fromkeys(terms):
        if review.extra >= 6 or len(review.matcher.search_cache) >= 32:
            break
        if term in review.matcher.search_cache or not re.fullmatch(
            r"[가-힣a-z][가-힣a-z0-9-]{1,31}", term
        ):
            continue
        try:
            rows.extend(review.search(term))
        except RecognitionError as error:
            if error.code not in {"API_RESULT_LIMIT", "TOO_MANY_SEARCH_QUERIES"}:
                raise
    return rows


# 취하·취소·수출전용 품목은 조회 경로에 관계없이 제외한다.
def domestic_permit(row):
    return (
        permit_candidate(row)
        and not re.search(r"취하|취소", str(row.get("CANCEL_CODE_NAME", "")))
        and not re.search(r"수출용|수출전용", str(row.get("ITEM_NAME", "")))
    )


# 짧은 상표와 다음 줄을 합친 판독이 긴 허가명과 일치하면 상표 단독 일치보다 우선한다.
def compound_title_points(h, hypotheses, fields, similarity):
    target = fields["name"]
    if similarity < 0.88 or h["score"] < 0.9 or abs(len(h["name"]) - len(target)) > 1:
        return 0
    for short in hypotheses:
        brand = short["name"]
        if (
            2 <= len(brand) <= 4 and len(target) >= len(brand) + 3
            and short["score"] >= 0.9 and target.startswith(brand)
            and h["name"].startswith(brand) and same_title(short, h)
            and len(h["parts"]) > len(short["parts"])
        ):
            return 0.13
    return 0


# 현재 공식 검색에서 같은 품목을 확인했을 때만 일시 장애를 이전 공식 자료로 보완한다.
def candidate_detail(matcher, row):
    api = matcher.api
    try:
        return api.details(row["ITEM_SEQ"]), None
    except ApiError as error:
        if not error.retryable:
            raise
        store = getattr(api, "permit_store", None)
        detail, cached, status = None, None, "NO_CURRENT_MATCH"
        matches = [
            item for group in matcher.search_cache.values() if isinstance(group, list)
            for item in group if isinstance(item, dict)
            and str(item.get("ITEM_SEQ")) == row["ITEM_SEQ"]
        ]
        if store is not None and matches:
            try:
                if all(domestic_permit(item) and product_row(item) == row for item in matches):
                    detail, cached, status = recent_permit(store, row)
                if detail and (not domestic_permit(detail) or product_row(detail) != row):
                    detail, cached, status = None, None, "MISMATCH"
            except ValueError:
                detail, cached, status = None, None, "INVALID"
        logging.getLogger(__name__).warning(
            "permit_fallback event_ref=%s reason=%s cache=%s",
            getattr(getattr(api, "diagnostics", None), "event_ref", "-"), error.code, status,
        )
        if not detail:
            # 외부 조회 장애를 품목 불일치로 확정하거나 차순위 제품을 선택하지 않는다.
            raise RecognitionError("matching", error.code, True) from None
        return detail, cached


# 상표 오른쪽에 작게 인쇄된 성분은 상표 높이 안에 붙어 있을 때만 연결한다.
def title_neighbor(title, part):
    if adjacent(title, part) or adjacent(title, part, below=True):
        return True
    x1, y1, x2, y2 = title["box"]
    left, top, right, bottom = part["box"]
    height = y2 - y1
    return (
        y1 <= top < bottom <= y2 and bottom - top >= 0.12 * height
        and left >= (x1 + x2) / 2 and abs(left - x2) <= 0.4 * height and right > x2
    )


# 기울어진 글줄의 외접 사각형은 겹쳐도 글줄 중심이 아래로 이어져야 한다.
def stacked_line(top, bottom):
    x1, y1, x2, y2 = top["box"]
    a1, b1, a2, b2 = bottom["box"]
    return (
        min(x2, a2) - max(x1, a1) >= 0.5 * min(x2 - x1, a2 - a1)
        and (b1 + b2) / 2 - (y1 + y2) / 2 >= min(y2 - y1, b2 - b1) / 2
        and b1 - y2 <= min(y2 - y1, b2 - b1)
        and _near(top, bottom)
    )


# 상표 아래의 성분·제형과 단위가 명시된 함량을 한 묶음으로 대조한다.
def stacked_evidence(h, regions, family, products, threshold):
    brand = h["name"]
    suffixes = {name[len(brand):] for name, _ in family.values() if len(name) >= len(brand) + 3}
    if not suffixes:
        return None
    titles = set()
    strengths = set()
    parts = list(h["parts"])
    for part in regions:
        if not stacked_line(h["parts"][0], part):
            continue
        fields = name_fields(part["text"])
        if fields["name"] not in suffixes or not fields["form"] or fields["quantities"]:
            continue
        if part["score"] < threshold:
            return None, None
        titles.add((brand + fields["name"], fields["form"]))
        parts.append(part)
        strengths.update(normalize_strength(s) for s in fields["strengths"])
        for label in regions:
            strength = normalize_strength(label["text"])
            if strength and label["score"] >= threshold and stacked_line(part, label):
                strengths.add(strength)
    if not titles:
        return None
    # 약한 함량 단서로 다른 기본형을 대신 고르지 않는다.
    if not h["strong"] or len(titles) != 1 or len(strengths) != 1 or "" in strengths:
        return None, None
    if h["strengths"] and h["strengths"] != strengths:
        return None, None
    name, form = titles.pop()
    if h["form"] and h["form"] != form:
        return None, None
    matches = []
    for code, (target, _) in family.items():
        if target == name:
            fields = candidate_fields(products[code])
            if fields and fields["form"] == form and fields["strengths"] == strengths:
                matches.append(code)
    if len(matches) != 1:
        return None, None
    return matches[0], dict(h, name=name, form=form, strengths=strengths, parts=tuple(parts))


# 제형 끝의 유사 글자만 정리한다. 상표나 함량에는 치환을 적용하지 않는다.
def printed_form(text):
    return re.sub(r"캡[슬술]$", "캡슐", normalize_name(text))


# 큰 상표 옆에 작게 인쇄된 변형명과 제형을 대조한다. 제형 오독은 별도 포장 단위로 교차 확인한다.
def modifier_evidence(h, regions, family, products, threshold):
    brand = h["name"]
    if h["form"] or h["strengths"]:
        return None
    matches = {}
    for part in regions:
        if part["score"] < 0.8 or not title_neighbor(h, part):
            continue
        raw = normalize_name(part["text"])
        text = printed_form(raw)
        fields = name_fields(text)
        suffix, form = fields["name"], fields["form"]
        if suffix not in NAME_MODIFIERS or not form or text != suffix + form:
            continue
        # 다른 배율의 같은 글줄은 독립적인 수량 근거가 아니다.
        units = set()
        for other in regions:
            if other["score"] < threshold or box_overlap(part, other)[0]:
                continue
            quantity = re.fullmatch(r"[1-9]\d{0,3}([가-힣]+)", printed_form(other["text"]))
            if quantity and quantity[1] in FORMS:
                units.add(quantity[1])
        if any(not form.endswith(unit) for unit in units):
            return None, None
        if (raw != text or part["score"] < threshold) and not units:
            return None, None
        name = brand + suffix
        # 같은 상표의 짧은 조각은 무시하고 완성된 허가명과 제형이 유일할 때만 채택한다.
        compatible = []
        for code, (target, _) in family.items():
            if target != name:
                continue
            official = candidate_fields(products[code])
            if official and official["form"] == form:
                compatible.append(code)
        if len(compatible) != 1:
            return None, None
        matches[compatible[0]] = dict(h, name=name, form=form, parts=(*h["parts"], part))
    if len(matches) > 1:
        return None, None
    return next(iter(matches.items()), None)


# 상표에 붙어 있는 별도 인쇄 영역만 구분 근거로 쓴다. 포장 수량은 숫자 표지로 쓰지 않는다.
def sibling_evidence(review, lines, hypotheses, products):
    regions = getattr(review, "regions", None) or lines
    threshold = max(0.9, getattr(review.matcher, "min_score", 0.9))
    labels = {}
    for code, row in products.items():
        title, _, note = normalize_name(row["ITEM_NAME"]).partition("(")
        fields = name_fields(title)
        labels[code] = (fields["name"], note.rstrip(")"))
    selected = {}
    ambiguous = False
    for h in hypotheses:
        brand = h["name"]
        if h["score"] < threshold:
            continue
        family = {k: v for k, v in labels.items() if v[0].startswith(brand)}
        names = {name for name, _ in family.values()}
        # 분리된 상표 조각도 허가명 앞부분과 일치할 때만 사용한다.
        if h["strong"] and names - {brand}:
            modifier = modifier_evidence(h, regions, family, products, threshold)
            if modifier:
                if not modifier[0]:
                    # 검색에서 변형 품목이 누락돼도 공통 상표만으로 다른 제형을 고르지 않는다.
                    ambiguous = True
                    continue
                selected[modifier[0]] = modifier[1]
                continue
            # 공통 앞부분만 보이면 짧은 시럽명 등이 문자열 점수만으로 우선되지 않게 한다.
            if (brand not in names and len(names) > 1 and not h["form"]
                    and any(name[len(brand):] in NAME_MODIFIERS for name in names)):
                forms = {name_fields(products[k]["ITEM_NAME"].split("(", 1)[0])["form"] for k in family}
                ambiguous |= len(forms - {None}) > 1 and not any(
                    canonical_brand(other["name"]) in names and same_title(h, other)
                    and other["score"] >= threshold for other in hypotheses
                )
        if len(h["parts"]) != 1:
            continue
        if brand not in names or len(names) < 2:
            continue
        stacked = stacked_evidence(h, regions, family, products, threshold)
        if stacked and not stacked[0]:
            return None, None
        if not h["strong"]:
            continue
        if not stacked and not any(
            re.fullmatch(r"\d{2,4}[가-힣a-z]{3,}", name[len(brand):]) for name in names
        ):
            continue
        nearby = {
            normalize_name(p["text"]).strip("()")
            for p in regions
            if p["score"] >= threshold and title_neighbor(h, p)
        }
        numbers = {t for t in nearby if re.fullmatch(r"[0-9]{2,4}", t)}
        hits, partial = {}, False
        # 숫자 없는 다른 변형명까지 온전히 읽혔다면 기존 복합 제목 대조를 유지한다.
        other_title = False
        for code, (name, note) in family.items():
            suffix = name[len(brand):]
            split = re.fullmatch(r"(\d{2,4})([가-힣a-z]{3,})", suffix)
            if split:
                number, ingredient = split.groups()
                if number in nearby or ingredient in nearby:
                    partial = True
                if (number in nearby and ingredient in nearby) or suffix in nearby:
                    hits[code] = brand + number + ingredient
            elif not suffix and re.fullmatch(r"[가-힣a-z]{3,}", note) and note in nearby:
                hits[code] = brand
            elif suffix and suffix in nearby and (not stacked or name != stacked[1]["name"]):
                other_title = True
        if stacked:
            code, observed = stacked
            if hits or partial or numbers or other_title:
                return None, None
            selected[code] = observed
            continue
        if other_title:
            if hits or partial:
                return None, None
            continue
        # 구분 단서가 빠졌을 때 상표만으로 기본형을 선택하지 않는다.
        if not hits:
            ambiguous |= partial or not any(
                other["name"] in names - {brand}
                and other["strong"] and same_title(h, other) for other in hypotheses
            )
            continue
        if len(hits) != 1:
            return None, None
        code, observed = hits.popitem()
        expected = set(re.findall(r"\d+", observed[len(brand):]))
        if numbers - expected or (observed == brand and partial):
            return None, None
        selected[code] = dict(h, name=observed)
    if len(selected) == 1:
        return next(iter(selected.items()))
    if selected or ambiguous:
        return None, None
    return None


# 첫 판독은 이미 검색된 공식 후보만 대조하고 불충분하면 기존 재판독을 계속한다.
def estimate_package(review, lines, error, context=None, *, early=False):
    if error.code not in ESTIMATABLE or (error.retryable and error.code != "API_RESULT_LIMIT"):
        logging.getLogger(__name__).warning("candidate_selection skipped reason=%s retryable=%s", error.code, error.retryable)
        return None
    if context and context.get_remaining_time_in_millis() <= 33000:
        logging.getLogger(__name__).warning("candidate_selection skipped reason=INSUFFICIENT_TIME")
        return None
    hypotheses = [h for h in review.hypotheses(lines) if _plausible(h) and len(h["name"]) >= 2]
    if not hypotheses or len(hypotheses) > 128 or any(h["conflicts"] for h in hypotheses):
        logging.getLogger(__name__).warning("candidate_selection skipped reason=INVALID_HYPOTHESES count=%d", len(hypotheses))
        return None
    try:
        rows = _rows(review.matcher) if early else candidate_rows(review, hypotheses)
    except RecognitionError:
        logging.getLogger(__name__).warning("candidate_selection failed reason=SEARCH_ERROR")
        return None
    unique, conflicting = {}, set()
    for row in rows:
        if not domestic_permit(row):
            continue
        try:
            item = product_row(row)
        except ValueError:
            continue
        code = item["ITEM_SEQ"]
        if unique.setdefault(code, item) != item:
            conflicting.add(code)
    sibling = sibling_evidence(review, lines, hypotheses, unique)
    if sibling and not sibling[0]:
        logging.getLogger(__name__).warning("candidate_selection deferred reason=VARIANT_UNCLEAR")
        return None
    if early and not sibling:
        return None
    # 조기 종료는 떨어진 다른 제목이 의심돼도 금지한다. 재판독 후에는 아래 공식 품목 대조를 쓴다.
    if early:
        try:
            review.check_separate_titles(sibling[1])
        except RecognitionError:
            return None
    ranked = []
    for code, row in unique.items():
        if sibling and code != sibling[0]:
            continue
        fields = candidate_fields(row)
        if code in conflicting or not fields:
            continue
        for h in ([sibling[1]] if sibling else hypotheses):
            similarity = score(h["name"], row["ITEM_NAME"])
            if similarity < (0.73 if len(h["name"]) <= 2 else 0.64):
                continue
            points = attribute_points(h, fields)
            if (
                points is None
                or variant_conflict(h, hypotheses, fields["name"])
                or any(
                    same_title(h, other)
                    and other["score"] >= 0.8
                    and attribute_points(other, fields) is None
                    for other in hypotheses
                )
            ):
                continue
            points += compound_title_points(h, hypotheses, fields, similarity)
            ranked.append((similarity + points + 0.05 * float(h["score"]), similarity, code, h))
    checked = set()
    logging.getLogger(__name__).warning("candidate_selection ranked hypotheses=%d products=%d matches=%d", len(hypotheses), len(unique), len(ranked))
    for _, similarity, code, h in sorted(ranked, key=ranking_key):
        if code in checked:
            continue
        if len(checked) >= 5 or (context and context.get_remaining_time_in_millis() <= 33000):
            break
        if separate_product(h, hypotheses, code, unique):
            continue
        checked.add(code)
        try:
            detail, cached = candidate_detail(review.matcher, unique[code])
        except ApiError as failure:
            if failure.code == "API_PRODUCT_CODE_MISMATCH" and not failure.retryable:
                continue
            break
        if not domestic_permit(detail):
            continue
        try:
            current = product_row(detail)
        except ValueError:
            continue
        if current["ITEM_SEQ"] != code or current["ITEM_NAME"] != unique[code]["ITEM_NAME"]:
            continue
        fields = candidate_fields(detail)
        if not fields or attribute_points(h, fields) is None:
            continue
        logging.getLogger(__name__).warning(
            "candidate_selection selected name_similarity=%.3f reason=%s source=%s variant=%s early=%s",
            similarity, error.code, "SNAPSHOT" if cached else "LIVE", bool(sibling), early,
        )
        return {
            **({"cached_medicine": cached} if cached else {}),
            "status": "ESTIMATED",
            "product_code": code,
            "name": current["ITEM_NAME"],
            "manufacturer": current["ENTP_NAME"] or None,
            "dosage_form": fields["form"],
            "strength": next(iter(fields["strengths"])) if len(fields["strengths"]) == 1 else None,
            "name_similarity": str(round(similarity, 4)),
            "evidence_box": list(h["parts"][0]["box"]),
        }
    logging.getLogger(__name__).warning("candidate_selection failed reason=NO_ACCEPTABLE_PRODUCT checked=%d", len(checked))
    return None


# 같은 점수는 이름 유사도와 품목코드 순으로 항상 동일하게 정렬한다.
def ranking_key(entry):
    return (-entry[0], -entry[1], entry[2])
