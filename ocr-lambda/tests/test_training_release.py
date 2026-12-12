"""모델 배포 전에 비교 결과·이벤트 경계·복구를 실제 AWS 없이 확인한다."""

import base64
import hashlib
import io
import json
import zipfile
from unittest.mock import Mock

import pytest

from training import release as r


# 네 조합을 같은 정답표에서 평가한 모의 보고서를 만든다.
def comparison():
    table = {}
    for name in r.PAIRS:
        table[name] = {
            "images": 4,
            "positive_labels": 3,
            "title_labels": 4,
            "title_accuracy": 0.25 if name == r.BASE else 0.5,
            "models_sha256": {"det": name.split("_")[0], "rec": name.split("_")[2]},
            "correct_auto_count": 2,
            "wrong_auto_count": 0,
            "new_wrong": 0,
            "lost_correct": 0,
            "lost_title": 0,
            "failed_rate": 0.0,
            "offline_candidate": True,
        }
    return {"runtime": "zip", "runtime_sha256": r.CODE, "metrics": table, "synthetic": False}


# 합성 학습 또는 한 조합의 모델 파일이 바뀐 비교표는 승인되지 않는다.
def test_reject_synthetic_or_mixed_report():
    old, new = {"det": "old", "rec": "old"}, {"det": "new", "rec": "new"}
    report = comparison()
    with pytest.raises(r.ReleaseError, match="REAL_EVALUATION_REQUIRED"):
        r.validate_metrics(dict(report, synthetic=True), old, new)
    report["metrics"]["new_det_old_rec"]["models_sha256"]["det"] = "changed"
    with pytest.raises(r.ReleaseError, match="INCONSISTENT_COMPARISON"):
        r.validate_metrics(report, old, new)


# 평균이 좋아져도 기존 정답 소실·오확정·호출 실패·동점은 배포할 수 없다.
@pytest.mark.parametrize(
    "change",
    [
        {"new_wrong": 1},
        {"lost_title": 1},
        {"lost_correct": 1},
        {"wrong_auto_count": 1},
        {"failed_rate": 0.25},
        {"title_accuracy": 0.25},
        {"offline_candidate": False},
        {"images": 3},
        {"correct_auto_count": 1},
    ],
)
def test_regression(change):
    report = comparison()
    old = {"det": "old", "rec": "old"}
    chosen = {"det": "old", "rec": "new"}
    assert r.validate_metrics(report, old, chosen) == "old_det_new_rec"
    report["metrics"]["old_det_new_rec"].update(change)
    with pytest.raises(r.ReleaseError, match="REGRESSION"):
        r.validate_metrics(report, old, chosen)


# 기존 실행 모듈과 추론 모델만 담은 작은 Linux 모의 패키지를 준비한다.
@pytest.fixture
def archive(tmp_path, monkeypatch):
    backup = tmp_path / "backup"
    backup.mkdir()
    models = tmp_path / "inference"
    (backup / "function.zip").write_bytes(b"fixed")
    with zipfile.ZipFile(backup / "runtime.zip", "w") as z:
        z.writestr("python/paddle/base/libpaddle.so", b"\x7fELF\x02\x01" + bytes(12) + b">\0")
        for kind in ("det", "rec"):
            folder = models / kind
            folder.mkdir(parents=True)
            for name in r.FILES:
                old, new = b"old", b"new"
                if name.endswith(".json"):
                    graph = {
                        "base_code": {"magic": "pir"},
                        "program": {"regions": [{"blocks": [{"ops": []}]}]},
                    }
                    old = new = json.dumps(graph).encode()
                if name.endswith(".yml"):
                    old = new = b"Global: {}\nPreProcess: {}\nPostProcess: {character_dict: [a]}"
                z.writestr(f"models/{kind}/{name}", old)
                (folder / name).write_bytes(new)
    monkeypatch.setattr(r, "CODE", r.sha(backup / "function.zip"))
    monkeypatch.setattr(r, "RUNTIME", r.sha(backup / "runtime.zip"))
    return backup, models, tmp_path / "candidate.zip"


# 추론용 파일만 바꾸며 합성 시험을 운영 배포 증거로 받아들이지 않는다.
def test_local_build_only(archive, tmp_path):
    backup, models, target = archive
    (models / "rec" / "latest.pdparams").write_bytes(b"training only")
    assert r.build(backup, models, target) == r.sha(target)
    with zipfile.ZipFile(target) as z:
        assert len(z.namelist()) == 7
        assert z.read("models/rec/inference.pdiparams") == b"new"
    checks = tmp_path / "proof.json"
    checks.write_text('{"dataset":633,"synthetic":true}')
    with pytest.raises(r.ReleaseError, match="EVIDENCE_REQUIRED"):
        r.qualify(backup, target, checks, checks)


# 3.3.1 검출기의 보간 속성은 3.2.2에서 로드할 수 없어 압축 전 거부한다.
def test_incompatible_interpolation(archive):
    backup, models, target = archive
    path = models / "det/inference.json"
    graph = json.loads(path.read_bytes())
    graph["program"]["regions"][0]["blocks"][0]["ops"].append(
        {
            "#": "1.nearest_interp",
            "A": [{"N": "scale", "AT": {"D": [{"#": "0.a_f64", "D": 2.0}]}}],
        }
    )
    path.write_text(json.dumps(graph), encoding="utf8")
    with pytest.raises(r.ReleaseError, match="INCOMPATIBLE_INTERPOLATION"):
        r.build(backup, models, target)
    assert not target.exists()


# 모델 사전이 달라지면 기존 Lambda의 한글 해석과 호환되지 않는다.
def test_incompatible_alphabet(archive):
    backup, models, target = archive
    path = models / "rec/inference.yml"
    path.write_bytes(path.read_bytes().replace(b"[a]", b"[b]"))
    with pytest.raises(r.ReleaseError, match="INCOMPATIBLE_CONFIG"):
        r.build(backup, models, target)
    assert not target.exists()


# 실제 OCR 트리거의 접두사와 분리된 경우에만 모델 파일을 업로드한다.
def notifications(arn, prefix="ocr-input/"):
    return {
        "LambdaFunctionConfigurations": [
            {
                "LambdaFunctionArn": arn,
                "Events": ["s3:ObjectCreated:*"],
                "Filter": {"Key": {"FilterRules": [{"Name": "prefix", "Value": prefix}]}},
            }
        ]
    }


# 트리거가 없는 경우, 여러 경로와 겹치는 경우를 모두 차단한다.
def test_trigger_overlap():
    for config in ({}, notifications("other"), notifications("ocr", "")):
        with pytest.raises(r.ReleaseError):
            r.verify_triggers(config, "ocr", "ocr-runtime/633/model.zip")


# AWS 호출을 가로채 이전 버전·대상 버전·복구 후 상태를 재현한다.
def state(key, digest, revision):
    return {
        "RevisionId": revision,
        "FunctionArn": f"arn:aws:lambda:{r.REGION}:111111111111:function:{r.FUNCTION}",
        "PackageType": "Zip",
        "Runtime": "python3.12",
        "Architectures": ["x86_64"],
        "Version": "$LATEST",
        "State": "Active",
        "LastUpdateStatus": "Successful",
        "CodeSha256": base64.b64encode(bytes.fromhex(r.CODE)).decode(),
        "EphemeralStorage": {"Size": 5120},
        "Environment": {
            "Variables": {
                "OCR_BUCKET": r.BUCKET,
                "OCR_RUNTIME_BUCKET": r.BUCKET,
                "OCR_INPUT_PREFIX": "ocr-input/",
                "OCR_GEMINI_PACKAGE_MODE": "masked",
                "OCR_RUNTIME_KEY": key,
                "OCR_RUNTIME_SHA256": digest,
                "UNCHANGED": "private-synthetic",
            }
        },
    }


# 갱신 뒤 기동 실패 시 원본을 복원하고 원본의 실제 기동 여부까지 검사한다.
def test_restore_on_startup_failure(tmp_path, monkeypatch):
    old = b"previous-package"
    monkeypatch.setattr(r, "RUNTIME", hashlib.sha256(old).hexdigest())
    s3, client = Mock(), Mock()
    package = tmp_path / "test.zip"
    package.write_bytes(b"test")
    digest = r.sha(package)
    prior = state(r.ORIGINAL, r.RUNTIME, "previous")
    new = state(f"ocr-runtime/633/{digest}.zip", digest, "current")
    s3.get_object.side_effect = [{"Body": io.BytesIO(old)} for _ in range(2)]
    s3.get_bucket_notification_configuration.return_value = notifications(prior["FunctionArn"])
    client.get_function_configuration.side_effect = [prior, new, new, new, prior]
    client.invoke.side_effect = [
        {"FunctionError": "Unhandled"},
        {"StatusCode": 200, "Payload": io.BytesIO(b'{"processed":0,"skipped":1}')},
    ]
    with pytest.raises(r.ReleaseError, match="STARTUP_FAILED"):
        r.deploy(client, s3, "111111111111", package, digest, tmp_path)
    assert s3.put_object.call_args.kwargs["IfNoneMatch"] == "*"
    before, after = client.update_function_configuration.call_args_list
    assert before.kwargs["RevisionId"] == "previous"
    assert after.kwargs["RevisionId"] == "current"
    assert after.kwargs["Environment"] == prior["Environment"]
    for call in client.invoke.call_args_list:
        assert json.loads(call.kwargs["Payload"]) == {
            "Records": [{"eventSource": "local:startup-check"}]
        }
    assert "private-synthetic" not in next(tmp_path.glob("restore*.json")).read_text()
    s3.delete_object.assert_not_called()
    client.update_function_code.assert_not_called()
