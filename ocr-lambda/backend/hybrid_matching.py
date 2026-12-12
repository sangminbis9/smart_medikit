"""한 포장의 OCR 근거와 공식 허가목록을 비교한다. 검색 순위로는 확정하지 않는다."""

import re

from .bedrock_vision import review_package, vision_policy
from .image_ocr import box_overlap
from .package_evidence import normalize_strength, official_package_fields, package_hypotheses
from .package_matching import korean_query, next_fragment
from .product_index import get_index, partial_queries, permit_candidate, rank_products, score
from .recognition import (
    FORMS,
    NAME_MODIFIERS,
    RecognitionError,
    canonical_brand,
    name_fields,
    normalize_name,
)

TOPICAL = {"크림", "겔", "연고"}
PRIVATE_OR_BAG = re.compile(
    r"처방전|환자|성명|생년|고객명|조제일|복약안내|조제약|약봉[투지]|의료기관|병원명|약국명|주민등록"
    r"|patient|prescription|birth|수진자|진료일|개인정보|@\w+\.|\d{6}-\d{7}"
)
# 기존 API의 단일 브랜드 검색과 별도로 추가 검색은 한 사진당 여섯 번만 시도한다.
EXTRA_LOOKUPS = 6


# 각 증거를 동일한 상표 문자열로 비교하며 숫자가 다른 이름은 교정하지 않는다.
def _near_spelling(left, right):
    return (
        len(left) == len(right) >= 4
        and re.findall(r"\d+", left) == re.findall(r"\d+", right)
        and sum(a != b for a, b in zip(left, right)) == 1
        and score(left, right) >= 0.70
    )


# 상표 자체가 겔로 끝나는 사례는 허가명 줄기와 실제 인쇄 문구가 같은 때에만 인정한다.
def _brand_and_form(hyp, target):
    if hyp["form"] == "겔" and hyp["name"] + "겔" == target:
        return target, None
    return canonical_brand(hyp["name"]), hyp["form"]


# 제조사의 법인 표기만 제거한다.
def _maker(value):
    return normalize_name(value or "").replace("(주)", "").replace("주식회사", "")


# 명시한 속성을 허가정보와 비교한다. 외용제는 제형이 안 보이면 보류한다.
def _compatible(hyp, fields, target, *, require_form=True):
    _, form = _brand_and_form(hyp, target)
    return (
        not hyp["conflicts"]
        and (not form or form == fields["form"])
        and (not require_form or fields["form"] not in TOPICAL or bool(form))
        and all(
            (fields["form"] or "").endswith(unit) for _, unit in hyp["quantities"] if unit in FORMS
        )
        and (not hyp["strengths"] or hyp["strengths"] == fields["strengths"])
        and (
            not hyp["manufacturer"] or _maker(hyp["manufacturer"]) == _maker(fields["manufacturer"])
        )
    )


# 수량 등 한 속성이 흐려도 같은 제목의 다른 함량·제형과 충돌하는 근거를 지우지 않는다.
def _plausible(hyp):
    return all(p["score"] >= 0.6 for p in hyp["parts"])


# 모델이 제목을 읽었다는 영역이 실제 해당 포장 제목인지 대조한다.
def _vision_support(hyp, target, vision, regions):
    if not vision or len(vision["product_name_candidates"]) != 1:
        return False
    if canonical_brand(normalize_name(vision["product_name_candidates"][0])) != target:
        return False
    boxes = {tuple(p["box"]) for p in hyp["parts"]}
    if not any(
        e["field"] == "product_name_candidates"
        and {tuple(regions[i]["box"]) for i in e["region_ids"]} == boxes
        for e in vision["evidence"]
    ):
        return False
    observed, form = _brand_and_form(hyp, target)
    strength = vision["strength"]
    if strength and hyp["strengths"] != {
        normalize_strength(str(strength["value"]) + strength["unit"])
    }:
        return False
    maker = vision["manufacturer"]
    if maker and _maker(maker) != _maker(hyp["manufacturer"]):
        return False
    if vision["dosage_form"] and form != vision["dosage_form"]:
        return False
    quantity = vision["package_quantity"]
    if quantity and hyp["quantities"] != {(quantity["value"], quantity["unit"])}:
        return False
    # 모델과의 이름 일치만으로 저신뢰/오탈자를 승격하지 않는다.
    if observed != target and not _near_spelling(observed, target):
        return False
    return bool(
        form
        and vision["dosage_form"] == form
        and (strength or maker)
        and not vision["uncertain_fields"]
    )


# 한 이미지 안의 식별 진단용 후보만 고유 코드 기준으로 보관한다.
def _rows(matcher):
    return [
        row
        for rows in matcher.search_cache.values()
        if isinstance(rows, list)
        for row in rows
        if permit_candidate(row)
    ]


class HybridMatcher:
    # 이미지별로 독립된 후보와 근거를 만든다. OCR 원문은 저장·기록하지 않는다.
    def __init__(self, matcher, mode, metrics):
        if mode not in {"baseline", "fuzzy", "vision", "hybrid"}:
            raise ValueError("INVALID_RECOGNITION_MODE")
        self.matcher = matcher
        self.mode = mode
        self.metrics = metrics if metrics is not None else {}
        self.fuzzy = mode in {"hybrid", "fuzzy"}
        self.policy = vision_policy() if mode in {"hybrid", "vision"} else "off"
        self.regions = []
        self.observations = []
        self.extra = 0
        self.ranked = []
        self.witness = None

    # 로컬 저장기에 필요한 검증 영역·실제 점수만 반환한다.
    def finish(self, medicine):
        if self.witness is not None:
            self.metrics["observed"] = {
                k: self.witness[k] for k in ("box", "score", "quantities", "package_size")
            }
        return medicine

    # 기존 판정에는 순위가 없어 선택 코드를 먼저 놓고 나머지는 조회 순서로만 집계한다.
    def record_candidates(self, chosen=None):
        codes = [chosen] if chosen else []
        codes.extend(str(row["ITEM_SEQ"]) for row in _rows(self.matcher))
        self.metrics["top_codes"] = list(dict.fromkeys(codes))[:5]

    # 배율별 원문을 유지하되 서로 다른 배율의 겹친 조각을 임의로 잇지 않는다.
    def observe(self, fresh, first):
        if first:
            self.metrics["raw_titles"] = [part["text"] for part in fresh]
        # 이름이 다른 영역에 인쇄된 경우도 식약처 검색·외부 재판독보다 먼저 차단한다.
        words = [normalize_name(p["text"]) for p in fresh]
        if PRIVATE_OR_BAG.search("".join(words)) or any(
            word.rstrip(":") in {"이름", "처방", "조제", "복약"} for word in words
        ):
            raise RecognitionError("validation", "PACKAGE_REVIEW_REQUIRED")
        if self.mode == "baseline":
            return
        readable = "".join(normalize_name(p["text"]) for p in fresh if p["score"] >= 0.6)
        if re.search(r"의[약익]외품", readable):
            raise RecognitionError("validation", "UNSUPPORTED_PRODUCT_TYPE")
        self.regions.extend(fresh)
        self.observations.extend(package_hypotheses(fresh, self.matcher.min_score))

    # 같은 위치의 다중 판독은 대안으로만 사용한다. 재시도 횟수는 신뢰도가 아니다.
    def hypotheses(self, lines):
        values = package_hypotheses(lines, self.matcher.min_score) + self.observations
        unique = {}
        for h in values:
            key = (
                h["name"],
                h["form"],
                frozenset(h["strengths"]),
                frozenset(h["quantities"]),
                h["manufacturer"],
                tuple(h["box"]),
                h["conflicts"],
                h["strong"],
            )
            unique.setdefault(key, h)
        return list(unique.values())

    # 검색·평가용 Top-K에 제형과 관측 속성을 반영하고 전체 API 결과는 별도로 보존한다.
    def rank(self, hypotheses, indexed=()):
        pool = _rows(self.matcher) + list(indexed)
        ranks = {}
        for h in hypotheses[:8]:
            query = h["name"] + (h["form"] or "") + next(iter(h["strengths"]), "")
            for pos, row in enumerate(rank_products(query, pool, manufacturer=h["manufacturer"])):
                code = row["ITEM_SEQ"]
                priority = (score(h["name"], row["ITEM_NAME"]) - pos * 0.02, -pos)
                if code not in ranks or priority > ranks[code][0]:
                    ranks[code] = priority, row
        self.ranked = [p[1] for p in sorted(ranks.values(), key=_priority, reverse=True)[:5]]
        self.metrics["top_codes"] = [r["ITEM_SEQ"] for r in self.ranked]

    # API가 반환한 전체 결과를 사용한다. 색인 누락·한도 초과를 유일성 근거로 쓰지 않는다.
    def search(self, query):
        if query not in self.matcher.search_cache:
            if self.extra >= EXTRA_LOOKUPS or len(self.matcher.search_cache) >= 32:
                raise RecognitionError("matching", "TOO_MANY_SEARCH_QUERIES")
            self.extra += 1
        return self.matcher._search(query)

    # 로컬 상표 역색인을 먼저 확인하고 없을 때만 관찰한 제목의 일부로 조회한다.
    def retrieve(self, hypotheses):
        indexed = []
        searched = set()
        if self.fuzzy:
            index = get_index()
            for h in hypotheses:
                name = h["name"]
                if name in searched or h["conflicts"]:
                    continue
                searched.add(name)
                query = name + (h["form"] or "") + next(iter(h["strengths"]), "")
                indexed.extend(index.search(query, manufacturer=h["manufacturer"]))
                if len(searched) >= 6:
                    break
            # 개인정보를 포함할 수 있는 약한 임의 문자열을 외부 검색어로 만들지 않는다.
            if not indexed and getattr(self.matcher.api, "supports_partial_search", False) is True:
                for h in hypotheses[:3]:
                    if (
                        self.extra >= 4
                        or not _plausible(h)
                        or not re.fullmatch("[가-힣]{3,16}", h["name"])
                    ):
                        continue
                    if self.matcher.search_cache.get(h["name"]):
                        continue
                    for term in partial_queries(h["name"]):
                        if self.extra >= 4:
                            break
                        try:
                            if self.search(term):
                                break
                        except RecognitionError as error:
                            if error.code != "API_RESULT_LIMIT":
                                raise
        self.rank(hypotheses, indexed)
        return indexed

    # 공식 행의 괄호·허가 상태를 검증하고 난 뒤에만 관측 필드와 비교한다.
    def fields(self, row):
        if not permit_candidate(row):
            return None
        fields = official_package_fields(row)
        if fields is None:
            self.matcher._fields(row)
            details = self.matcher.ingredient_cache.get(str(row["ITEM_SEQ"]), ())
            fields = official_package_fields(row, details)
        return fields

    # 수량의 단위는 제형 계열만 가리킨다. 10정으로 일반정과 서방정을 구분하지 않는다.
    def check_alternatives(self, h, target, code):
        if h["form"] or not any(unit in FORMS for _, unit in h["quantities"]):
            return
        for row in _rows(self.matcher):
            if str(row["ITEM_SEQ"]) == code:
                continue
            other = name_fields(row["ITEM_NAME"].split("(", 1)[0])
            if canonical_brand(other["name"]) != target:
                continue
            other["manufacturer"] = row.get("ENTP_NAME")
            if _compatible(h, other, target):
                raise RecognitionError("matching", "AMBIGUOUS_PRODUCT")

    # 독립된 약품명을 이미 검증한 첫 제목이나 여러 줄 결합으로 숨기지 않는다.
    def check_separate_titles(self, h):
        covered = {tuple(p["box"]) for p in h["parts"]}
        # 약하게 보인 플러스·큐 등의 제품 구분 표지를 버리고 기본형을 등록하지 않는다.
        for part in self.regions:
            if part["score"] < 0.6 or tuple(part["box"]) in covered:
                continue
            printed = name_fields(korean_query(part["text"]) or "")
            modifier = printed["name"]
            if (
                modifier in NAME_MODIFIERS
                and modifier not in h["name"]
                and next_fragment(
                    {"box": h["box"], "lines": h["parts"]}, {"box": part["box"], "lines": [part]}
                )
            ):
                raise RecognitionError("matching", "AMBIGUOUS_PRODUCT")
        # 다른 배율의 같은 위치는 대안이지만 떨어진 곳의 제형 포함 약품명은 독립된 제품일 수 있다.
        for other in self.observations:
            if (
                len(other["parts"]) == 1
                and other["score"] >= 0.6
                and other["name"] != h["name"]
                and (other["form"] or other["strengths"])
                and not box_overlap(h, other)[0]
            ):
                raise RecognitionError("matching", "AMBIGUOUS_PRODUCT")
        for cell in self.matcher.last_cells:
            if tuple(cell["box"]) in covered:
                continue
            other = name_fields(cell["lines"][0]["text"])
            if other["name"] != h["name"] and (other["form"] or other["strengths"]):
                raise RecognitionError("matching", "AMBIGUOUS_PRODUCT")

    # 기존의 빠른 경로도 관측 제형·함량 충돌 및 독립적인 다른 제품을 무시할 수 없다.
    def accept(self, medicine, lines, data, context):
        code = medicine["product_code"]
        if self.mode == "baseline":
            self.record_candidates(code)
            return medicine
        hypotheses = self.hypotheses(lines)
        row = next((r for r in _rows(self.matcher) if str(r["ITEM_SEQ"]) == code), None)
        fields = self.fields(row) if row else None
        if not fields:
            raise RecognitionError("validation", "UNVERIFIED_PRODUCT")
        target = canonical_brand(fields["name"])
        supporting = [h for h in hypotheses if _brand_and_form(h, target)[0] == target]
        if any(
            not _compatible(h, fields, target, require_form=False)
            for h in supporting
            if _plausible(h)
        ):
            raise RecognitionError("validation", "CONFLICTING_ATTRIBUTES")
        self.witness = next(
            (h for h in supporting if _compatible(h, fields, target) and h["strong"]), None
        )
        if not self.witness:
            raise RecognitionError("matching", "PRODUCT_NOT_FOUND")
        self.check_separate_titles(self.witness)
        self.check_alternatives(self.witness, target, code)
        self.record_candidates(code)
        if self.policy == "always":
            # 비교 모드에서도 독립적으로 검증된 결과를 모델 호출 실패로 잃지 않는다.
            self.review(data, context, [row])
        return medicine

    # 모든 배율의 개인 정보 검사를 거친 뒤에만 명시적으로 허용된 사진을 한 번 검토한다.
    def review(self, data, context, candidates):
        if self.policy == "off":
            return None
        return review_package(
            data, self.regions, candidates, context, metrics=self.metrics.setdefault("vision", {})
        )

    # 후보를 한 개로 잘라내기 전에 전체 이름 조회 결과에서 양립 가능한 모든 코드를 확인한다.
    def verify(self, target, h, lines):
        possible = {}
        for row in self.search(target):
            fields = self.fields(row)
            if not fields:
                return None
            if not _compatible(h, fields, canonical_brand(fields["name"])):
                continue
            if canonical_brand(fields["name"]) != target:
                # 부분 제목으로 계열 제품 중 하나를 배제하지 않는다.
                return None
            possible[str(row["ITEM_SEQ"])] = (row, fields)
        if len(possible) != 1:
            return None
        row, fields = next(iter(possible.values()))
        # 모든 독립 검색의 지지를 요구한다. 나머지 표지·잘린 조회는 resolve 이전에 검사한다.
        if any(str(row["ITEM_SEQ"]) not in codes for codes in self.matcher.evidence):
            return None
        self.check_separate_titles(h)
        return self.matcher.medicine(row, fields, lines)

    # 추가 후보도 기존 상한·독립 약품·충돌을 통과하고 공식 검색으로 재확인되어야 한다.
    def recover(self, data, lines, error, context):
        if self.mode == "baseline":
            self.record_candidates()
            raise error
        hypotheses = self.hypotheses(lines)
        if not hypotheses or len(hypotheses) > 128:
            raise error
        indexed = self.retrieve(hypotheses)
        if error.code not in {
            "PRODUCT_NOT_FOUND",
            "NO_PRODUCT_NAME",
            "LOW_OCR_CONFIDENCE",
            "AMBIGUOUS_PRODUCT",
        }:
            raise error
        if any(h["conflicts"] for h in hypotheses):
            raise RecognitionError("validation", "CONFLICTING_ATTRIBUTES")
        # 잘린 검색과 독립 약품이 남은 경우 모델도 해당 근거를 지울 수 없다.
        if self.matcher.limits or len(self.matcher.last_cells) > 12:
            raise error
        medicine = self.resolve(hypotheses, lines, None) if self.fuzzy else None
        vision = None
        if not medicine or self.policy == "always":
            vision = self.review(data, context, self.ranked)
        if not medicine and vision:
            medicine = self.resolve(hypotheses, lines, vision)
        self.rank(hypotheses, indexed)
        if not medicine:
            raise error
        return medicine

    # 강한 원문 일치 또는 인접 속성 두 개와 비전 재판독이 함께 지지하는 철자만 검증한다.
    def resolve(self, hypotheses, lines, vision):
        matches = {}
        for h in hypotheses:
            if not h["strong"]:
                continue
            name = canonical_brand(h["name"])
            if vision:
                targets = [
                    canonical_brand(normalize_name(n)) for n in vision["product_name_candidates"]
                ]
            else:
                targets = (
                    [name] if any(score(name, r["ITEM_NAME"]) == 1 for r in self.ranked) else []
                )
            for target in targets:
                if vision and not _vision_support(h, target, vision, self.regions):
                    continue
                # 앞에서 분리한 약품·표지 또는 설명 때문에 생긴 다른 이름을 버리지 않는다.
                if not re.fullmatch(r"[가-힣a-z][가-힣a-z0-9-]{1,59}", target):
                    continue
                if any(
                    c.get("required") and not any(part["box"] == c["box"] for part in h["parts"])
                    for c in self.matcher.last_cells
                ):
                    continue
                if any(
                    p and p["label"] and not p["text"].isdigit() and p["text"] not in target
                    for p in getattr(self.matcher, "singles", [])
                ):
                    continue
                if (
                    not vision
                    and name in self.matcher.search_cache
                    and not self.matcher.search_cache[name]
                ):
                    continue
                if error_in_fields(h, hypotheses):
                    continue
                medicine = self.verify(target, h, lines)
                if medicine:
                    matches[medicine["product_code"]] = (medicine, h)
        if len(matches) != 1:
            return None
        medicine, self.witness = next(iter(matches.values()))
        return medicine


# 동일한 제목의 다른 배율에서 발견한 함량·제형·제조사 모순을 검사한다.
def error_in_fields(current, hypotheses):
    return any(
        h["name"] == current["name"]
        and _plausible(h)
        and any(h[k] and h[k] != current[k] for k in ("form", "strengths", "manufacturer"))
        for h in hypotheses
    )


# 후보 집계 점수는 검색 순서에만 사용한다.
def _priority(pair):
    return pair[0]
