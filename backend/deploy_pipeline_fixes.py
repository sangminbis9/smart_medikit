"""기존 배포 패키지·역할·환경변수를 유지하며 파이프라인 코드만 갱신한다."""

import argparse
import hashlib
import io
import urllib.request
import zipfile
from pathlib import Path

ACCOUNT = "842544789367"
REGION = "ap-northeast-2"
OCR_HASH = "84fc7cd0cc7848293a9d7223583bec82b5fda275044b136fb626bd5ff4e0a7db"
OCR_RECOGNITION_HASH = "bf9e33c045da0afd3e08fbfaeadc66cc2ce8c445a004e7090becfe891ff47aa7"
VERIFIED_OCR_ZIP_HASH = "ce252246cb071fc17b2eabdd77b8f2633c73f6c37c8f9a70d4d4b18fb5298e4a"
GEMINI_OCR_ZIP_HASH = "e762b63963da711a6643809b7d0f29c8854c7f474182b61d97c0ae53c46bd817"
ESTIMATE_BASE_ZIP_HASH = "f95a6ebf7e42f804b7e396651a22911e1d9049b0c5785c3f40b6c1261ad88572"
CANDIDATE_BASE_ZIP_HASH = "0a130603e43ebc003a38c002b5e526b976117d31ae8ef000d1fd773dff8dd34d"
RETURN_BASE_ZIP_HASH = "f52bffae9df10914256b3888c6fea1f150c25de33a6332b0af1364a01f813ead"
SNAPSHOT_BASE_ZIP_HASH = "c3f768eefa0e85ade90f862bd4d325420578876cec6a6add4597b6c8a90edfb0"
VARIANT_BASE_ZIP_HASH = "470a86389176507608ac64b67257b8e58ce9a1e6dab422ca4f0479441f2808a1"
STACKED_BASE_ZIP_HASH = "532b715d12c0bf224407bb814ad9e7b1ab95fbb0bec540a8b6b79b3b1499f089"
MODIFIER_BASE_ZIP_HASH = "6cf5bf3bc4ba23882158771bc8e71a40edc958e3adf8fa7d8546701166ad51d6"
ROOT = Path(__file__).resolve().parents[1]
PACKAGE_OCR_MODULES = (
    "diagnostics", "image_ocr", "mfds", "pi_package", "recognition", "package_matching",
    "package_evidence", "product_index", "gemini_vision", "hybrid_matching",
)


# 검토한 배포 OCR만 수정하고 알 수 없는 버전은 덮어쓰지 않는다.
def patch_ocr(source):
    if "from backend.pi_contract import" in source:
        return source
    if hashlib.sha256(source.encode()).hexdigest() != OCR_HASH:
        raise ValueError("UNREVIEWED_OCR_VERSION")
    source = source.replace(
        "from backend.storage import DynamoStore",
        "from backend.storage import DynamoStore\nfrom backend.pi_contract import bind_pi_event, pi_completed, save_result",
    )
    source = source.replace(
        "        try:\n            previous = store.failure_snapshot(event_id)",
        """        pi_source = None
        try:
            # 이미지 버전을 고정한 메타데이터로 Pi 세션의 식별자를 먼저 연결한다.
            head_request = {"Bucket": bucket, "Key": key}
            if obj.get("versionId"):
                head_request["VersionId"] = obj["versionId"]
            else:
                head_request["IfMatch"] = '"' + obj["eTag"].strip('"') + '"'
            head = s3.head_object(**head_request)
            event_id, pi_source = bind_pi_event(head, bucket, key, event_id)
            if pi_source and pi_completed(store, event_id, pi_source):
                processed += 1
                continue
            previous = store.failure_snapshot(event_id)""",
    )
    source = source.replace("store.save_result(", "save_result(store, pi_source, ")
    compile(source, "<deployed-ocr-patch>", "exec")
    return source


# Pi 메타데이터가 검증된 포장 사진만 새 판독기로 연결한다.
def patch_package_entrypoint(source):
    if "from medikit_package_ocr.pi_package import PackageReader" in source:
        if (
            source.count("_package_reader = PackageReader(_reader)") != 1
            or source.count("_package_reader.identify(data, api, identify, min_score, event_id, context)") != 1
            or "bind_pi_event(head, bucket, key, event_id)" not in source
            or "pi_completed(store, event_id, pi_source)" not in source
        ):
            raise ValueError("UNREVIEWED_OCR_VERSION")
        return source
    original = "            result = identify(ocr(data), api, min_score)"
    if source.count(original) != 1 or "pi_source = None" not in source:
        raise ValueError("UNREVIEWED_OCR_VERSION")
    source = source.replace(original, """            if pi_source:
                result = _package_reader.identify(data, api, identify, min_score, event_id, context)
            else:
                result = identify(ocr(data), api, min_score)""")
    source = source.replace(
        "from backend.pi_contract import bind_pi_event, pi_completed, save_result",
        "from backend.pi_contract import bind_pi_event, pi_completed, save_result\n"
        "from medikit_package_ocr.pi_package import PackageReader",
    )
    source = source.replace(
        "_reader = PaddleReader()", "_reader = PaddleReader()\n_package_reader = PackageReader(_reader)"
    )
    if source.count("_package_reader = PackageReader(_reader)") != 1 or (
        "from medikit_package_ocr.pi_package import PackageReader" not in source
    ):
        raise ValueError("UNREVIEWED_OCR_VERSION")
    compile(source, "<deployed-package-entrypoint>", "exec")
    return source


# 확인된 품목코드는 운영 함수에서 다시 검색하지 않고 기존 상세정보 보완만 적용한다.
def patch_verified_enrichment(source):
    if "*, verified_product=None):" in source:
        if "p = verified_product" not in source or "if verified_product is None:" not in source:
            raise ValueError("UNREVIEWED_OCR_RECOGNITION_VERSION")
        return source
    if hashlib.sha256(source.encode()).hexdigest() != OCR_RECOGNITION_HASH:
        raise ValueError("UNREVIEWED_OCR_RECOGNITION_VERSION")
    source = source.replace(
        "def identify(cells, api, min_score=0.9):",
        "def identify(cells, api, min_score=0.9, *, verified_product=None):",
    )
    source = source.replace(
        "            item, p = resolve_product(cell, api, min_score, search_results)",
        """            if verified_product is None:
                item, p = resolve_product(cell, api, min_score, search_results)
            else:
                p = verified_product
                item.update(recognition_status="SUCCEEDED", product_code=str(p["ITEM_SEQ"]))""",
    )
    compile(source, "<deployed-verified-enrichment>", "exec")
    return source


# 원래 ZIP의 의존성과 나머지 파일을 보존하고 지정된 소스만 치환·제외한다.
def replace_files(original, replacements, *, remove=()):
    result = io.BytesIO()
    with (
        zipfile.ZipFile(io.BytesIO(original)) as source,
        zipfile.ZipFile(result, "w", zipfile.ZIP_DEFLATED) as output,
    ):
        for member in source.infolist():
            if member.filename not in replacements and member.filename not in remove:
                output.writestr(member, source.read(member))
        for name, content in replacements.items():
            output.writestr(name, content)
    return result.getvalue()


# 운영판에서 확인한 코드가 정확히 한 곳에 있을 때만 연결부를 바꾼다.
def replace_checked(source, before, after):
    if source.count(before) != 1:
        raise ValueError("UNREVIEWED_OCR_VERSION")
    return source.replace(before, after)


# 운영 판독기·저장기의 확정 경로를 보존하고 추정 이벤트만 기존 실패 저장 경로에 추가한다.
def prepare_estimate_zip(original):
    if hashlib.sha256(original).hexdigest() != ESTIMATE_BASE_ZIP_HASH:
        raise ValueError("UNREVIEWED_OCR_VERSION")
    with zipfile.ZipFile(io.BytesIO(original)) as archive:
        reader = archive.read("backend/verified_package.py").decode("utf-8")
        handler = archive.read("backend/lambda_function.py").decode("utf-8")
        storage = archive.read("backend/storage.py").decode("utf-8")
    reader = replace_checked(
        reader, "from .package_review import PackageReview",
        "from .package_review import PackageReview\nfrom .package_estimate import estimate_package",
    )
    reader = replace_checked(
        reader, "            review_unresolved(review, data, context, failure)\n            raise",
        """            review_unresolved(review, data, context, failure)
            # 엄격 대조가 끝난 포장에서 공식 1순위 후보를 별도로 반환한다.
            candidate = estimate_package(review, joined_strength_readings(lines), failure, context)
            if candidate:
                return {"estimated_product": candidate}
            raise""",
    )
    reader = replace_checked(
        reader, '        evidence = medicine.pop("evidence")',
        """        if "estimated_product" in medicine:
            return {"processing_status": "REVIEW_REQUIRED", **medicine}
        evidence = medicine.pop("evidence")""",
    )
    handler = replace_checked(
        handler, '            for medicine in result["medicines"]:',
        """            if result.get("estimated_product"):
                stage = "storage"
                saved = store.fail(
                    event_id, source, "matching", "ESTIMATED_PRODUCT", False,
                    datetime.now(timezone.utc).isoformat(), estimate=result["estimated_product"],
                )
                if saved:
                    log_failure(event_id, "matching", "ESTIMATED_PRODUCT")
                processed += int(saved)
                skipped += int(not saved)
                continue
            for medicine in result["medicines"]:""",
    )
    storage = replace_checked(
        storage, "    def fail(self, event_id, source, stage, code, retryable, checked_at):",
        "    def fail(self, event_id, source, stage, code, retryable, checked_at, *, estimate=None):",
    )
    storage = replace_checked(
        storage, '            item["source"] = source\n        try:',
        '''            item["source"] = source
            if estimate is not None:
                # 공식 후보는 촬영 이력에만 남긴다. MEDICINE과 재고는 확정 경로에서만 쓴다.
                item["estimated_product"] = estimate
        try:''',
    )
    storage = replace_checked(
        storage, "AND (attribute_not_exists(source_fingerprint) OR source_fingerprint=:source)\",\n                ExpressionAttributeNames",
        "AND (attribute_not_exists(source_fingerprint) OR source_fingerprint=:source) AND attribute_not_exists(estimated_product)\",\n                ExpressionAttributeNames",
    )
    replacements = {
        "backend/verified_package.py": reader.encode("utf-8"),
        "backend/lambda_function.py": handler.encode("utf-8"),
        "backend/storage.py": storage.encode("utf-8"),
        "backend/package_estimate.py": (ROOT / "ocr-lambda/backend/package_estimate.py").read_bytes(),
        "backend/permit_cache.py": (ROOT / "ocr-lambda/backend/permit_cache.py").read_bytes(),
    }
    for name, content in replacements.items():
        compile(content, name, "exec")
    return replace_files(original, replacements)


# 운영 후보 판독 결과를 별도 식별 상태와 함께 기존 저장 경로로 연결한다.
def prepare_candidate_zip(original):
    if hashlib.sha256(original).hexdigest() != CANDIDATE_BASE_ZIP_HASH:
        raise ValueError("UNREVIEWED_OCR_VERSION")
    with zipfile.ZipFile(io.BytesIO(original)) as archive:
        if len(set(archive.namelist())) != len(archive.namelist()):
            raise ValueError("DUPLICATE_OCR_ZIP_MEMBER")
        reader = archive.read("backend/verified_package.py").decode("utf-8")
        handler = archive.read("backend/lambda_function.py").decode("utf-8")
    reader = replace_checked(
        reader,
        '        if "estimated_product" in medicine:\n            return {"processing_status": "REVIEW_REQUIRED", **medicine}\n        evidence = medicine.pop("evidence")\n        catalog_product = medicine.pop("catalog_product")',
        '''        if "estimated_product" in medicine:
            # 자동 선택은 검증된 품목 식별과 구분해 이벤트에 보존한다.
            candidate = medicine["estimated_product"]
            form = candidate.get("dosage_form") or ""
            evidence = {"box": candidate["evidence_box"], "name_score": candidate["name_similarity"]}
            catalog_product = None
            medicine = {
                "medicine_id": "MFDS#" + candidate["product_code"],
                "product_code": candidate["product_code"], "name": candidate["name"],
                "form": "CAPSULE" if "캡슐" in form else "TABLET" if form.endswith("정") else "OTHER",
                "dosage_form": form, "strength": candidate.get("strength"),
                "manufacturer": candidate.get("manufacturer"), "ingredients": [],
                "ingredients_status": "NOT_FETCHED", "ingredients_error_code": None,
                "identity_certainty": "CANDIDATE",
            }
        else:
            evidence = medicine.pop("evidence")
            catalog_product = medicine.pop("catalog_product")''',
    )
    marker = '''            if result.get("estimated_product"):
                stage = "storage"
                saved = store.fail(
                    event_id, source, "matching", "ESTIMATED_PRODUCT", False,
                    datetime.now(timezone.utc).isoformat(), estimate=result["estimated_product"],
                )
                if saved:
                    log_failure(event_id, "matching", "ESTIMATED_PRODUCT")
                processed += int(saved)
                skipped += int(not saved)
                continue
'''
    handler = replace_checked(handler, marker, "")
    handler = replace_checked(
        handler,
        '            saved = store.finish(event_id, source, result, datetime.now(timezone.utc).isoformat())',
        '''            saved = store.finish(event_id, source, result, datetime.now(timezone.utc).isoformat())
            # 개인정보나 OCR 원문 대신 이벤트·품목·선택 방식만 남긴다.
            for selected in result["medicines"]:
                print("ocr_result event_id={} product_code={} identity={} saved={}".format(
                    event_id, selected["product_code"], selected.get("identity_certainty", "VERIFIED"), saved
                ), flush=True)''',
    )
    replacements = {
        "backend/verified_package.py": reader.encode("utf-8"),
        "backend/lambda_function.py": handler.encode("utf-8"),
        "backend/package_estimate.py": (ROOT / "ocr-lambda/backend/package_estimate.py").read_bytes(),
        "backend/permit_cache.py": (ROOT / "ocr-lambda/backend/permit_cache.py").read_bytes(),
    }
    for name, content in replacements.items():
        compile(content, name, "exec")
    return replace_files(original, replacements)


# 기존 운영 판독기를 보존하고 재반입 시 공식 자료 재사용과 수량 판독만 연결한다.
def prepare_return_zip(original):
    if hashlib.sha256(original).hexdigest() != RETURN_BASE_ZIP_HASH:
        raise ValueError("UNREVIEWED_OCR_VERSION")
    base = ROOT / "ocr-lambda/backend"
    with zipfile.ZipFile(io.BytesIO(original)) as archive:
        handler = archive.read("backend/lambda_function.py").decode()
        reader = archive.read("backend/verified_package.py").decode()
        storage = archive.read("backend/storage.py").decode()
        image = archive.read("backend/image_ocr.py").decode()
    handler = replace_checked(
        handler,
        '                result = package_ocr.recognize_package(data, api, min_score, diagnostics, context)',
        '''                if isinstance(api, MfdsClient):
                    api.permit_store = store
                result = package_ocr.recognize_package(data, api, min_score, diagnostics, context)''',
    )
    handler = replace_checked(
        handler,
        '''                print("ocr_result event_id={} product_code={} identity={} saved={}".format(
                    event_id, selected["product_code"], selected.get("identity_certainty", "VERIFIED"), saved''',
        '''                print("ocr_result event_ref={} source={} identity={} saved={}".format(
                    event_reference(event_id), selected.get("detail_source", "LIVE"),
                    selected.get("identity_certainty", "VERIFIED"), saved''',
    )
    reader = replace_checked(
        reader, '        if "estimated_product" in medicine:',
        '''        cached = medicine.get("estimated_product", {}).get("cached_medicine")
        if "estimated_product" in medicine:''',
    )
    reader = replace_checked(
        reader,
        '''        enrich_medicines([medicine], api, diagnostics=diagnostics)
        if isinstance(api, MfdsClient):''',
        '''        if cached:
            medicine.update(cached)
        else:
            enrich_medicines([medicine], api, diagnostics=diagnostics)
        if not cached and isinstance(api, MfdsClient):''',
    )
    loop = '        for index, medicine in enumerate(result["medicines"]):'
    storage = replace_checked(storage, loop, loop + '''
            if medicine.get("detail_source") == "RECENT_MFDS_SNAPSHOT":
                from .permit_cache import snapshot_check

                writes.append(snapshot_check(self.table_name, medicine))
                continue''')
    # 운영판의 별도 재판독 로직은 그대로 두고 두 코드에서 공통으로 사용하는 분기만 가져온다.
    start = "def choose_reading(old, new):\n"
    end = '    same = normalize_name(old["text"]) == normalize_name(new["text"])'
    snippet = (base / "image_ocr.py").read_text(encoding="utf-8").split(start, 1)[1].split(end, 1)[0]
    image = replace_checked(image, start + end, start + snippet + end)
    replacements = {
        "backend/image_ocr.py": image.encode(),
        "backend/verified_package.py": reader.encode(),
        "backend/lambda_function.py": handler.encode(),
        "backend/storage.py": storage.encode(),
        "backend/package_estimate.py": (base / "package_estimate.py").read_bytes(),
        "backend/permit_cache.py": (base / "permit_cache.py").read_bytes(),
    }
    for name, content in replacements.items():
        compile(content, name, "exec")
    return replace_files(original, replacements)


# 재반입 지원 운영판에서 캐시 조건 검사와 저장 오류 진단만 교체한다.
def prepare_snapshot_zip(original):
    if hashlib.sha256(original).hexdigest() != SNAPSHOT_BASE_ZIP_HASH:
        raise ValueError("UNREVIEWED_OCR_VERSION")
    with zipfile.ZipFile(io.BytesIO(original)) as archive:
        handler = archive.read("backend/lambda_function.py").decode()
    marker = '                code, retryable = stage.upper() + "_SYSTEM_ERROR", True'
    handler = replace_checked(handler, marker, marker + '''
                if stage == "storage":
                    # 원문·응답·인증정보를 제외하고 예외 종류와 서비스 오류 코드만 남긴다.
                    response = getattr(exc, "response", {})
                    reason = response.get("Error", {}).get("Code") if isinstance(response, dict) else None
                    print("ocr_storage event_ref={} type={} reason={}".format(
                        event_reference(event_id), type(exc).__name__, reason or "-"
                    ), flush=True)''')
    replacements = {
        "backend/lambda_function.py": handler.encode(),
        "backend/permit_cache.py": (ROOT / "ocr-lambda/backend/permit_cache.py").read_bytes(),
    }
    for name, content in replacements.items():
        compile(content, name, "exec")
    return replace_files(original, replacements)


# 검토한 운영판에서 제목 대조 모듈만 교체한다.
def prepare_stacked_zip(original):
    if hashlib.sha256(original).hexdigest() not in (STACKED_BASE_ZIP_HASH, MODIFIER_BASE_ZIP_HASH):
        raise ValueError("UNREVIEWED_OCR_VERSION")
    member = "backend/package_estimate.py"
    content = (ROOT / "ocr-lambda" / member).read_bytes()
    compile(content, member, "exec")
    return replace_files(original, {member: content})


# 기존 판독기와 공식 검증을 보존하고 구분 단서가 명확할 때만 반복 추론을 줄인다.
def prepare_variant_zip(original):
    if hashlib.sha256(original).hexdigest() != VARIANT_BASE_ZIP_HASH:
        raise ValueError("UNREVIEWED_OCR_VERSION")
    with zipfile.ZipFile(io.BytesIO(original)) as archive:
        reader = archive.read("backend/verified_package.py").decode()
        image = archive.read("backend/image_ocr.py").decode()
    marker = "                error = caught\n            # 기존 검증을 통과하지 못한 첫 화면"
    reader = replace_checked(reader, marker, '''                error = caught
            if index == 0 and review.policy == "off":
                candidate = estimate_package(review, lines, error, context, early=True)
                if candidate:
                    return {"estimated_product": candidate}
            # 기존 검증을 통과하지 못한 첫 화면''')
    image = replace_checked(image, "                enable_mkldnn=False,",
                            "                enable_mkldnn=False,\n                cpu_threads=1,")
    replacements = {
        "backend/verified_package.py": reader.encode(),
        "backend/image_ocr.py": image.encode(),
        "backend/package_estimate.py": (ROOT / "ocr-lambda/backend/package_estimate.py").read_bytes(),
    }
    for name, content in replacements.items():
        compile(content, name, "exec")
    return replace_files(original, replacements)


# 검토한 운영판에서 첫 전체 프레임과 마지막 보류 처리 위치만 보완한다.
def _patch_verified_package(source):
    prediction = b"            fresh = self._predict(image, box, package=True, scale_factor=scale, refined=index == 3)"
    original = b"        return review.recover_verified(data, lines, error, context)"
    if (
        source.splitlines().count(prediction) != 1
        or source.count(prediction) != 1
        or b"supplement_title_regions" in source
        or source.splitlines().count(original) != 1
        or source.count(b"review.recover_verified(") != 1
        or b"review_unresolved" in source
    ):
        raise ValueError("UNREVIEWED_OCR_VERSION")
    supplement = """
            if index == 0:
                # 첫 전체 프레임에서만 같은 인식기로 빠진 상표 영역을 보완한다.
                from .gemini_vision import supplement_title_regions

                fresh = supplement_title_regions(self, image, fresh, min_score)"""
    source = source.replace(prediction, prediction + supplement.encode("utf-8"))
    replacement = """        try:
            return review.recover_verified(data, lines, error, context)
        except RecognitionError as failure:
            # 검색 한도와 보류 판정을 유지하고 추가 비교 결과로 등록하지 않는다.
            from .gemini_vision import review_unresolved

            review_unresolved(review, data, context, failure)
            raise"""
    return source.replace(original, replacement.encode("utf-8"))


# 별도 운영판의 교정·저장 로직을 보존하고 이전 공급자에서 전환할 때만 매처 연결을 바꾼다.
def _verified_vision_files(original, archive):
    digest = hashlib.sha256(original).hexdigest()
    if digest not in {VERIFIED_OCR_ZIP_HASH, GEMINI_OCR_ZIP_HASH}:
        raise ValueError("UNREVIEWED_OCR_VERSION")
    current = digest == GEMINI_OCR_ZIP_HASH
    provider = b"gemini_vision" if current else b"bedrock_vision"
    entry = "backend/verified_package.py"
    if entry not in archive.namelist() or "backend/hybrid_matching.py" not in archive.namelist():
        raise ValueError("UNREVIEWED_OCR_VERSION")
    matcher = archive.read("backend/hybrid_matching.py")
    expected = b"from ." + provider + b" import review_package, vision_policy"
    if matcher.splitlines().count(expected) != 1 or matcher.count(provider) != 1:
        raise ValueError("UNREVIEWED_OCR_VERSION")
    name = "backend/gemini_vision.py"
    source = (ROOT / "ocr-lambda" / name).read_bytes()
    replacements = {entry: _patch_verified_package(archive.read(entry)), name: source}
    if current:
        if name not in archive.namelist() or "backend/bedrock_vision.py" in archive.namelist():
            raise ValueError("UNREVIEWED_OCR_VERSION")
        # 같은 코드로 ZIP을 다시 묶으면 시각만 달라져 불필요한 배포가 발생한다.
        if archive.read(name) == source:
            return {}
    else:
        replacements["backend/hybrid_matching.py"] = matcher.replace(b".bedrock_vision", b".gemini_vision")
    if b"\ndef review_unresolved(" not in source or b"\ndef supplement_title_regions(" not in source:
        raise ValueError("MISSING_GEMINI_REVIEW")
    return replacements


# 내려받은 ZIP의 기존 저장기·라이브러리는 보존하고 Pi 전용 모듈의 문법과 연결을 점검한다.
def prepare_ocr_files(original, include_package):
    with zipfile.ZipFile(io.BytesIO(original)) as archive:
        if len(set(archive.namelist())) != len(archive.namelist()):
            raise ValueError("DUPLICATE_OCR_ZIP_MEMBER")
        # 별도 운영판을 구형 호환 어댑터로 덮어쓰지 않는다.
        if {"backend/verified_package.py", "backend/hybrid_matching.py"}.intersection(archive.namelist()):
            replacements = _verified_vision_files(original, archive)
            if not include_package:
                return {}
        else:
            source = patch_ocr(archive.read("backend/lambda_function.py").decode("utf-8"))
            replacements = {
                "backend/lambda_function.py": source.encode("utf-8"),
                "backend/pi_contract.py": (ROOT / "ocr-lambda/backend/pi_contract.py").read_bytes(),
            }
            if include_package:
                recognition = archive.read("backend/recognition.py").decode("utf-8")
                replacements["backend/lambda_function.py"] = patch_package_entrypoint(source).encode("utf-8")
                replacements["backend/recognition.py"] = patch_verified_enrichment(recognition).encode("utf-8")
                replacements["medikit_package_ocr/__init__.py"] = b""
                for module in PACKAGE_OCR_MODULES:
                    replacements[f"medikit_package_ocr/{module}.py"] = (
                        ROOT / "ocr-lambda" / "backend" / f"{module}.py"
                    ).read_bytes()
    for name, content in replacements.items():
        compile(content, name, "exec")
    return replacements


# 새 판독기가 연결되는 패키지에서만 이전 공급자 모듈을 제거한다.
def prepare_ocr_zip(original, include_package):
    replacements = prepare_ocr_files(original, include_package)
    if not replacements:
        return original
    retired = {
        f"{package}/bedrock_vision.py"
        for package in ("backend", "medikit_package_ocr")
        if f"{package}/gemini_vision.py" in replacements
    }
    return replace_files(original, replacements, remove=retired)


# 계정과 변경 전 리비전을 확인하고 비밀 설정·IAM·공개 범위를 그대로 유지한다.
def deploy(apply=False, activity_only=False, ocr_only=False, candidate=False):
    import boto3

    session = boto3.Session(region_name=REGION)
    if session.client("sts").get_caller_identity()["Account"] != ACCOUNT:
        raise ValueError("WRONG_ACCOUNT")
    client = session.client("lambda")
    names = [
        "smart-medikit-capture-events",
        "smart-medikit-activity-api",
        "smart-medikit-notifications",
    ]
    if candidate:
        names = ["smart-medikit-capture-events", "smart-medikit-read-api", "inha-capstone-02-ocr"]
    elif ocr_only:
        names = ["inha-capstone-02-ocr"]
    elif not activity_only:
        names = ["inha-capstone-02-ocr", *names, "smart-medikit-read-api"]
    prepared = []
    for name in names:
        function = client.get_function(FunctionName=name)
        config = function["Configuration"]
        if config["PackageType"] != "Zip" or not config["Role"].startswith(
            f"arn:aws:iam::{ACCOUNT}:role/"
        ):
            raise ValueError("UNEXPECTED_DEPLOYMENT")
        with urllib.request.urlopen(function["Code"]["Location"], timeout=30) as response:
            original = response.read()
        if name == "inha-capstone-02-ocr":
            if ocr_only and hashlib.sha256(original).hexdigest() in (STACKED_BASE_ZIP_HASH, MODIFIER_BASE_ZIP_HASH):
                code = prepare_stacked_zip(original)
            elif ocr_only and hashlib.sha256(original).hexdigest() == VARIANT_BASE_ZIP_HASH:
                code = prepare_variant_zip(original)
            elif ocr_only and hashlib.sha256(original).hexdigest() == SNAPSHOT_BASE_ZIP_HASH:
                code = prepare_snapshot_zip(original)
            elif ocr_only and hashlib.sha256(original).hexdigest() == RETURN_BASE_ZIP_HASH:
                code = prepare_return_zip(original)
            else:
                code = prepare_candidate_zip(original) if candidate else prepare_ocr_zip(original, ocr_only)
            if code == original:
                continue
        elif candidate:
            # 운영 함수의 다른 모듈은 그대로 두고 이번 변경 파일만 교체한다.
            member = "inventory_events.py" if name == "smart-medikit-capture-events" else "read_api.py"
            code = replace_files(original, {member: (ROOT / "backend" / member).read_bytes()})
        elif name == "smart-medikit-read-api":
            replacements = {
                p: (ROOT / "backend" / p).read_bytes()
                for p in ("read_api.py", "product_document.py")
            }
            replacements["medkit_mfds.py"] = (ROOT / "ocr-lambda/backend/mfds.py").read_bytes()
            code = replace_files(original, replacements)
        else:
            replacements = {
                p: (ROOT / "backend" / p).read_bytes()
                for p in (
                    "capture_events.py",
                    "activity_api.py",
                    "inventory_events.py",
                    "interior_layout.py",
                    "notifications.py",
                )
            }
            code = replace_files(original, replacements)
        prepared.append((name, config, original, code))
        print("PREPARED", name, hashlib.sha256(code).hexdigest(), flush=True)
    if not apply:
        return
    backup = Path.home() / "medkit-pipeline-backup-20261111"
    backup.mkdir(exist_ok=True, mode=0o700)
    for name, config, original, code in prepared:
        path = backup / f"{name}-{config['RevisionId']}.zip"
        if not path.exists():
            path.write_bytes(original)
            path.chmod(0o600)
        if path.read_bytes() != original:
            raise ValueError("DEPLOYMENT_BACKUP_MISMATCH")
        client.update_function_code(
            FunctionName=name, ZipFile=code, RevisionId=config["RevisionId"]
        )
        client.get_waiter("function_updated_v2").wait(FunctionName=name)
        after = client.get_function_configuration(FunctionName=name)
        if after.get("Environment") != config.get("Environment") or after["Role"] != config["Role"]:
            raise ValueError("DEPLOYMENT_CONFIGURATION_CHANGED")
        print("UPDATED", name, after["LastUpdateStatus"], flush=True)


# 기본은 배포 차이만 검증하고 명시적인 적용 시에만 기존 함수를 갱신한다.
def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--activity-only", action="store_true", help="촬영·복약·알림 함수만 준비한다.")
    group.add_argument("--ocr-only", action="store_true", help="운영 OCR에 Pi 포장 판독 개선만 준비한다.")
    group.add_argument("--candidate", action="store_true", help="후보 자동 선택 및 식별 상태 전달을 준비한다.")
    args = parser.parse_args()
    deploy(args.apply, args.activity_only, args.ocr_only, args.candidate)


if __name__ == "__main__":
    main()
