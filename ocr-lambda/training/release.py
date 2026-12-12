"""기존 ZIP Lambda와 S3 로더를 보존하고 검증한 두 추론 모델만 교체·복구한다."""

import argparse
import base64
import hashlib
import json
import shutil
import zipfile
from pathlib import Path

import yaml

REGION = "ap-northeast-2"
FUNCTION = "inha-capstone-02-ocr"
BUCKET = "inha-capstone-02-s3"
# 다른 배포가 먼저 적용됐다면 기존 백업이나 검증 결과를 재사용하지 않는다.
CODE = "f95a6ebf7e42f804b7e396651a22911e1d9049b0c5785c3f40b6c1261ad88572"
RUNTIME = "ee681e4a4ee66b15d566b3304170d661ca07167caf434e53db709c65685fd40a"
ORIGINAL = "ocr-runtime/v1/ocr-runtime.zip"
BASE = "old_det_old_rec"
PAIRS = (BASE, "new_det_old_rec", "old_det_new_rec", "new_det_new_rec")
FILES = ("inference.json", "inference.pdiparams", "inference.yml")


# 민감한 경로나 응답 본문을 오류에 넣지 않는다.
class ReleaseError(Exception):
    pass


# 원본과 사본을 파일 단위로 비교한다.
def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


# 평가 스크립트와 동일한 순서로 추론 파일 세 개의 해시를 결합한다.
def fingerprint(artifacts):
    digest = hashlib.sha256()
    for name in FILES:
        if not artifacts[name]:
            raise ReleaseError("EMPTY_MODEL")
        digest.update(hashlib.sha256(artifacts[name]).digest())
    return digest.hexdigest()


# 기존 사전과 전처리·후처리는 보존하고 Linux x86_64 실행 라이브러리를 확인한다.
def inspect_runtime(archive):
    with archive.open("python/paddle/base/libpaddle.so") as stream:
        header = stream.read(20)
    if not header.startswith(b"\x7fELF\x02\x01") or header[18:20] != b"\x3e\x00":
        raise ReleaseError("ARCHITECTURE")
    members = archive.infolist()
    if len(set(archive.namelist())) != len(members) or len(members) > 60_000:
        raise ReleaseError("ARCHIVE_MEMBERS")
    if sum(m.file_size for m in members) > 3_000_000_000:
        raise ReleaseError("ARCHIVE_SIZE")
    return {
        kind: {file: archive.read(f"models/{kind}/{file}") for file in FILES}
        for kind in ("det", "rec")
    }


# 운영 Paddle 3.2.2가 읽지 못하는 보간 배율과 전처리·한글 사전 변경을 차단한다.
def validate_model(previous, candidate):
    before = yaml.safe_load(previous["inference.yml"])
    after = yaml.safe_load(candidate["inference.yml"])
    if any(before[k] != after[k] for k in ("Global", "PreProcess", "PostProcess")):
        raise ReleaseError("INCOMPATIBLE_CONFIG")
    graph = json.loads(candidate["inference.json"])
    if graph["base_code"]["magic"] != "pir" or not graph["program"]["regions"]:
        raise ReleaseError("INCOMPATIBLE_GRAPH")
    # 3.3.1에서 내보낸 nearest_interp는 같은 배율도 f64로 기록해 3.2.2에서 로드에 실패했다.
    for region in graph["program"]["regions"]:
        for block in region["blocks"]:
            for op in block["ops"]:
                if not op["#"].endswith("_interp"):
                    continue
                for attr in op["A"]:
                    if attr["N"] == "scale" and any(
                        value["#"] != "0.a_f32" for value in attr["AT"]["D"]
                    ):
                        raise ReleaseError("INCOMPATIBLE_INTERPOLATION")
    fingerprint(candidate)


# 633번 데이터와 합성 시험 모두 로컬 빌드는 허용하되 이 단계에서는 AWS를 호출하지 않는다.
def build(backup, models, output):
    original = backup / "runtime.zip"
    if sha(original) != RUNTIME or sha(backup / "function.zip") != CODE:
        raise ReleaseError("UNREVIEWED_BACKUP")
    if output.exists():
        raise ReleaseError("OUTPUT_EXISTS")
    output.parent.mkdir(parents=True, exist_ok=True)
    temp = output.with_suffix(".building")
    if temp.exists() or temp == output:
        raise ReleaseError("STAGING_EXISTS")
    replacements = {}
    with zipfile.ZipFile(original) as archive:
        old = inspect_runtime(archive)
        for kind, previous in old.items():
            candidate = {file: (models / kind / file).read_bytes() for file in FILES}
            validate_model(previous, candidate)
            for name, data in candidate.items():
                replacements[f"models/{kind}/{name}"] = data
        with zipfile.ZipFile(temp, "x", compression=zipfile.ZIP_DEFLATED) as result:
            for member in archive.infolist():
                if member.filename in replacements:
                    result.writestr(member.filename, replacements[member.filename])
                else:
                    with archive.open(member) as src, result.open(member.filename, "w") as dst:
                        shutil.copyfileobj(src, dst, 1024 * 1024)
    if temp.stat().st_size > 1_500_000_000:
        raise ReleaseError("RUNTIME_TOO_LARGE")
    with zipfile.ZipFile(temp) as archive:
        inspect_runtime(archive)
        if archive.testzip() is not None:
            raise ReleaseError("RUNTIME_CRC")
    temp.replace(output)
    return sha(output)


# 실물 비교표의 네 조합과 최종 ZIP의 모델 일치 여부를 별도로 대조한다.
def validate_metrics(report, old, chosen):
    if report.get("synthetic") is not False:
        raise ReleaseError("REAL_EVALUATION_REQUIRED")
    if report.get("runtime") != "zip" or report.get("runtime_sha256") != CODE:
        raise ReleaseError("CODE_MISMATCH")
    table = report["metrics"]
    if set(table) != set(PAIRS) or table[BASE]["models_sha256"] != old:
        raise ReleaseError("INCOMPLETE_COMPARISON")
    new = table["new_det_new_rec"]["models_sha256"]
    for pair in PAIRS:
        expected = {k: new[k] if "new_" + k in pair else old[k] for k in ("det", "rec")}
        if expected != table[pair]["models_sha256"] or any(old[k] == new[k] for k in old):
            raise ReleaseError("INCONSISTENT_COMPARISON")
    base = table[BASE]
    if not base["positive_labels"] or not base["title_labels"]:
        raise ReleaseError("MISSING_LABELS")
    pair = next((p for p in PAIRS[1:] if table[p]["models_sha256"] == chosen), None)
    if not pair or chosen == old:
        raise ReleaseError("UNTESTED_MODEL")
    row = table[pair]
    if (
        row.get("offline_candidate") is not True
        or any(row[n] != base[n] for n in ("images", "positive_labels", "title_labels"))
        or not row["title_accuracy"] > base["title_accuracy"]
        or row["correct_auto_count"] < base["correct_auto_count"]
        or row["wrong_auto_count"] > base["wrong_auto_count"]
        or any(row[n] != 0 for n in ("new_wrong", "lost_correct", "lost_title", "failed_rate"))
    ):
        raise ReleaseError("REGRESSION")
    return pair


# 격리 환경 시험 결과는 대상 ZIP과 평가 파일에 묶는다. 미측정이나 합성 자료는 배포 불가다.
def qualify(backup, package, report, evidence):
    if sha(backup / "runtime.zip") != RUNTIME or sha(backup / "function.zip") != CODE:
        raise ReleaseError("UNREVIEWED_BACKUP")
    checks = json.loads(evidence.read_text("utf-8"))
    digest = sha(package)
    if (
        checks.get("dataset") != 633
        or checks.get("synthetic") is not False
        or checks.get("runtime_sha256") != digest
        or checks.get("report_sha256") != sha(report)
        or checks.get("function_sha256") != CODE
        or not all(
            checks.get(k) is True
            for k in (
                "training_complete",
                "export_complete",
                "heldout_evaluated",
                "pi_labels_verified",
                "lambda_cpu_inference",
                "korean_text",
                "masked_input",
                "isolated_matching",
                "s3_contract",
                "dynamodb_contract",
                "api_auth",
                "no_operational_writes",
            )
        )
    ):
        raise ReleaseError("EVIDENCE_REQUIRED")
    with zipfile.ZipFile(backup / "runtime.zip") as original, zipfile.ZipFile(package) as new:
        before, after = inspect_runtime(original), inspect_runtime(new)
        if set(original.namelist()) != set(new.namelist()):
            raise ReleaseError("PACKAGE_CHANGED")
        allowed = {f"models/{kind}/{name}" for kind in before for name in FILES}
        for name in set(original.namelist()) - allowed:
            with original.open(name) as a, new.open(name) as b:
                if (
                    hashlib.file_digest(a, "sha256").digest()
                    != hashlib.file_digest(b, "sha256").digest()
                ):
                    raise ReleaseError("UNEXPECTED_CODE_CHANGE")
        for kind in before:
            validate_model(before[kind], after[kind])
        old = {k: fingerprint(v) for k, v in before.items()}
        chosen = {k: fingerprint(v) for k, v in after.items()}
    validate_metrics(json.loads(report.read_text("utf-8")), old, chosen)
    return digest


# 변경 권한은 OCR 함수의 런타임 경로와 해시 두 값에 한정한다.
def configuration(client, account, current_key, digest):
    config = client.get_function_configuration(FunctionName=FUNCTION)
    env = config["Environment"]["Variables"]
    if (
        config["FunctionArn"] != f"arn:aws:lambda:{REGION}:{account}:function:{FUNCTION}"
        or config["PackageType"] != "Zip"
        or config["Runtime"] != "python3.12"
        or config["Architectures"] != ["x86_64"]
        or config["Version"] != "$LATEST"
        or config["State"] != "Active"
        or config["LastUpdateStatus"] != "Successful"
        or config["CodeSha256"] != base64.b64encode(bytes.fromhex(CODE)).decode()
        or config["EphemeralStorage"]["Size"] < 4608
        or env.get("OCR_RUNTIME_BUCKET") != BUCKET
        or env.get("OCR_RUNTIME_KEY") != current_key
        or env.get("OCR_RUNTIME_SHA256") != digest
        or env.get("OCR_INPUT_PREFIX") != "ocr-input/"
        or env.get("OCR_BUCKET") != BUCKET
        or env.get("OCR_GEMINI_PACKAGE_MODE") != "masked"
    ):
        raise ReleaseError("CONFIGURATION_CHANGED")
    return config


# 새 경로가 어떤 객체 생성 트리거에도 걸리지 않는지 먼저 검증한다.
def verify_triggers(config, arn, key):
    active = False
    for group in ("LambdaFunctionConfigurations", "TopicConfigurations", "QueueConfigurations"):
        for trigger in config.get(group, []):
            if not any(s.startswith("s3:ObjectCreated:") for s in trigger["Events"]):
                continue
            rules = trigger.get("Filter", {}).get("Key", {}).get("FilterRules", [])
            prefix = next((x["Value"] for x in rules if x["Name"].lower() == "prefix"), "")
            if key.startswith(prefix):
                raise ReleaseError("TRIGGER_OVERLAP")
            if trigger.get("LambdaFunctionArn") == arn and prefix == "ocr-input/":
                active = True
    if not active or "EventBridgeConfiguration" in config:
        raise ReleaseError("TRIGGER_REVIEW_REQUIRED")


# 수정 직전 리비전으로만 변경한다. 비밀값은 파일에 쓰지 않고 다른 설정은 그대로 전달한다.
def switch(client, config, key, digest):
    variables = dict(
        config["Environment"]["Variables"], OCR_RUNTIME_KEY=key, OCR_RUNTIME_SHA256=digest
    )
    client.update_function_configuration(
        FunctionName=FUNCTION, RevisionId=config["RevisionId"], Environment={"Variables": variables}
    )
    client.get_waiter("function_updated_v2").wait(FunctionName=FUNCTION)


# 실제 S3 이벤트로 해석되지 않는 입력으로 런타임 압축 해제와 핸들러 진입만 검사한다.
def smoke(client):
    response = client.invoke(
        FunctionName=FUNCTION,
        InvocationType="RequestResponse",
        Payload=b'{"Records":[{"eventSource":"local:startup-check"}]}',
    )
    if (
        response.get("FunctionError")
        or response.get("StatusCode") != 200
        or json.load(response["Payload"]) != {"processed": 0, "skipped": 1}
    ):
        raise ReleaseError("RUNTIME_STARTUP_FAILED")


# S3 백업의 해시를 재검사한 뒤 현재 배포에 대해서만 이전 키와 해시를 복구한다.
def rollback(client, s3, account, key, digest):
    if key != f"ocr-runtime/633/{digest}.zip" or len(digest) != 64:
        raise ReleaseError("WRONG_ROLLBACK_TARGET")
    backup = s3.get_object(Bucket=BUCKET, Key=ORIGINAL, ExpectedBucketOwner=account)
    with backup["Body"] as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != RUNTIME:
            raise ReleaseError("BACKUP_CHANGED")
    config = configuration(client, account, key, digest)
    switch(client, config, ORIGINAL, RUNTIME)
    configuration(client, account, ORIGINAL, RUNTIME)
    smoke(client)


# 기존 패키지를 덮어쓰지 않는다. 적용 실패와 동시 변경은 구분해 후속 배포를 보호한다.
def deploy(client, s3, account, package, digest, backup):
    key = f"ocr-runtime/633/{digest}.zip"
    config = configuration(client, account, ORIGINAL, RUNTIME)
    triggers = s3.get_bucket_notification_configuration(Bucket=BUCKET, ExpectedBucketOwner=account)
    verify_triggers(triggers, config["FunctionArn"], key)
    with s3.get_object(Bucket=BUCKET, Key=ORIGINAL, ExpectedBucketOwner=account)["Body"] as body:
        if hashlib.file_digest(body, "sha256").hexdigest() != RUNTIME:
            raise ReleaseError("BACKUP_CHANGED")
    # 복구에 필요한 변경 전 설정만 기록한다. 전체 환경변수는 키를 포함하므로 제외한다.
    restore = {k: config[k] for k in ("RevisionId", "CodeSha256", "Runtime", "Version")}
    restore.update(previous_key=ORIGINAL, previous_hash=RUNTIME, candidate_hash=digest)
    with (backup / f"restore-{digest}.json").open("x", encoding="utf8") as out:
        json.dump(restore, out)
    with package.open("rb") as src:
        s3.put_object(
            Bucket=BUCKET,
            Key=key,
            ExpectedBucketOwner=account,
            IfNoneMatch="*",
            Body=src,
            ChecksumSHA256=base64.b64encode(bytes.fromhex(digest)).decode(),
        )
    try:
        switch(client, config, key, digest)
        configuration(client, account, key, digest)
        smoke(client)
    except Exception:
        # 갱신 결과가 불분명하면 같은 후보가 현재 활성 상태인 경우에만 복구한다.
        state = client.get_function_configuration(FunctionName=FUNCTION)
        if state["Environment"]["Variables"].get("OCR_RUNTIME_KEY") == key:
            rollback(client, s3, account, key, digest)
        raise


# 빌드·배포·복구를 구분하고 미검증 자료로는 AWS 클라이언트조차 만들지 않는다.
def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["build", "deploy", "rollback"])
    parser.add_argument("--backup", required=True, type=Path)
    parser.add_argument("--package", required=True, type=Path)
    parser.add_argument("--models", type=Path)
    parser.add_argument("--report", type=Path)
    parser.add_argument("--evidence", type=Path)
    args = parser.parse_args()
    try:
        if args.action == "build":
            if not args.models:
                parser.error("내보낸 모델 경로가 필요합니다.")
            print(build(args.backup, args.models, args.package))
            return
        if args.action == "deploy":
            if not args.report or not args.evidence:
                parser.error("비교 결과와 격리 검증 기록이 필요합니다.")
            digest = qualify(args.backup, args.package, args.report, args.evidence)
        else:
            digest = sha(args.package)
            record = args.backup / f"restore-{digest}.json"
            if json.loads(record.read_text("utf8"))["candidate_hash"] != digest:
                raise ReleaseError("MISSING_BACKUP")
        import boto3
        from botocore.config import Config

        session = boto3.Session(region_name=REGION)
        account = session.client("sts").get_caller_identity()["Account"]
        client = session.client("lambda", config=Config(read_timeout=320))
        s3 = session.client("s3")
        if args.action == "deploy":
            deploy(client, s3, account, args.package, digest, args.backup)
        else:
            rollback(client, s3, account, f"ocr-runtime/633/{digest}.zip", digest)
        print("런타임 전환 및 기동 시험 완료")
    except ReleaseError as error:
        parser.exit(1, f"중단 ({error}).\n")
    except Exception as error:
        parser.exit(1, f"실행 상태를 확인하세요 ({type(error).__name__}).\n")


if __name__ == "__main__":
    main()
