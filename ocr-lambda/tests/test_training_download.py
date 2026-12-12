"""공식 다운로드의 승인·분할·이어받기·무결성 경계를 모의한다."""

import io
import tarfile
import zipfile
from unittest.mock import Mock

import pytest

from training import download


# HTTP 헤더와 응답 본문을 메모리에서만 생성한다.
def response(status, body, headers=None):
    item = Mock(status=status, read=io.BytesIO(body).read)
    item.getheader.side_effect = (headers or {}).get
    return item


# 신청 안내문이 일반적인 서버 장애와 구분되며 비밀값은 반환되지 않는다.
def test_approval_needed(tmp_path, monkeypatch):
    conn = Mock()
    conn.getresponse.return_value = response(502, "신청 및 승인 후 사용 mock-private".encode())
    client = Mock(return_value=conn)
    monkeypatch.setattr(download.http.client, "HTTPSConnection", client)
    with pytest.raises(download.DownloadError, match="^DATASET_APPROVAL_REQUIRED$"):
        download.receive(tmp_path, "51046", "mock-private")
    client.assert_called_once_with("api.aihub.or.kr", timeout=120)
    assert "mock-private" not in repr(conn.request.call_args.args)
    assert conn.request.call_args.kwargs["headers"]["apikey"] == "mock-private"
    assert not list(tmp_path.iterdir())


# 다른 도메인으로 인증 헤더를 재전송하지 않는다.
def test_no_redirect():
    with pytest.raises(download.DownloadError, match="HTTP_302"):
        download._check(response(302, b"", {"Location": "https://example.invalid"}))


# 공식 스트림으로 이동해도 최초 API 서버의 인증 헤더는 전달하지 않는다.
@pytest.mark.parametrize("host", ["stream.aihub.or.kr", "stream.aihub.or.kr.example.org"])
def test_official_stream(tmp_path, monkeypatch, host):
    first, second = Mock(), Mock()
    first.getresponse.return_value = response(
        302, b"", {"Location": f"https://{host}/shellStream.do?test=mock"}
    )
    second.getresponse.return_value = response(200, bytes(257) + b"ustar" + bytes(250))
    client = Mock(side_effect=[first, second])
    monkeypatch.setattr(download.http.client, "HTTPSConnection", client)
    if host != "stream.aihub.or.kr":
        with pytest.raises(download.DownloadError, match="INVALID_STREAM_REDIRECT"):
            download.receive(tmp_path, "51046", "mock-private", True)
        second.request.assert_not_called()
        return
    download.receive(tmp_path, "51046", "mock-private", True)
    assert first.request.call_args.kwargs["headers"]["apikey"] == "mock-private"
    assert "apikey" not in second.request.call_args.kwargs["headers"]
    assert second.request.call_args.args[1] == "/shellStream.do?test=mock"


# 중앙 디렉터리가 도착하기 전에는 완전한 ZIP 항목만 해제하고 깨진 CRC는 거부한다.
def test_local_pilot(tmp_path):
    sample = io.BytesIO()
    with zipfile.ZipFile(sample, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("result/medicine/images/medicine_00001.jpeg", b"complete")
        archive.writestr("result/medicine/images/medicine_00002.jpg", b"incomplete")
    data = sample.getvalue()
    path = tmp_path / "51048.tar.part"
    with tarfile.open(path, "w") as tar:
        item = tarfile.TarInfo("TS1.zip.part0")
        item.size = len(data)
        tar.addfile(item, io.BytesIO(data))
    partial = path.read_bytes()[: 512 + data.index(b"PK\x03\x04", 4) + 10]
    path.write_bytes(partial)
    assert download.pilot(tmp_path, "51048", 5) == 1
    assert (tmp_path / "pilot/images/medicine_00001.jpeg").read_bytes() == b"complete"
    damaged = bytearray(partial)
    damaged[512 + 14] ^= 1
    path.write_bytes(damaged)
    with pytest.raises(download.DownloadError, match="CRC_ERROR"):
        download.pilot(tmp_path, "51048", 5)


# 공식 조각의 숫자가 시작 바이트일 때 헤더와 본문이 나뉘어도 일반약만 해제한다.
def test_otc_offsets(tmp_path):
    import json

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for i, kind in enumerate(("전문의약품", "일반의약품")):
            row = {"images": [{"name": f"medicine_{i}.jpg", "product_category": "의약품_" + kind}]}
            z.writestr(f"result/medicine/annotations/medicine_{i}.json", json.dumps(row))
    data = buf.getvalue()
    source = tmp_path / "51046.tar.part"
    with tarfile.open(source, "w") as tar:
        for offset, chunk in ((0, data[:15]), (15, data[15:109]), (109, data[109:])):
            member = tarfile.TarInfo(f"TL1.zip.part{offset}")
            member.size = len(chunk)
            tar.addfile(member, io.BytesIO(chunk))
    assert download.pilot(tmp_path, "51046", 2, otc=True) == 1
    assert (tmp_path / "otc/labels/medicine_1.json").is_file()
    assert not (tmp_path / "otc/labels/medicine_0.json").exists()
    download.assemble(source, tmp_path / "TL1.zip", "TL1.zip")
    assert (tmp_path / "TL1.zip").read_bytes() == data
    with zipfile.ZipFile(tmp_path / "TS1.zip", "w") as z:
        z.writestr("result/medicine/images/medicine_0.jpg", b"skip")
        z.writestr("result/medicine/images/medicine_1.jpg", b"keep")
    assert download.pilot(tmp_path, "51048", 2, otc=True) == 1
    assert (tmp_path / "otc/images/medicine_1.jpg").read_bytes() == b"keep"
    assert not (tmp_path / "otc/images/medicine_0.jpg").exists()


# 요청한 위치에서 이어받거나 서버가 처음부터 보냈을 때 모두 동일하게 복구한다.
@pytest.mark.parametrize("status", [200, 206])
def test_resume(tmp_path, status):
    partial = tmp_path / "file.part"
    partial.write_bytes(b"first")
    body = b"firstlast" if status == 200 else b"last"
    stream = response(status, body, {"Content-Range": "bytes 5-8/9"})
    download._transfer(stream, partial, 10)
    assert partial.read_bytes() == b"firstlast"


# 다른 버전의 파일이나 잘못된 범위는 기존 부분 파일을 손상하지 않는다.
@pytest.mark.parametrize("status", [200, 206])
def test_refuse_mixed_download(tmp_path, status):
    partial = tmp_path / "file.part"
    partial.write_bytes(b"first")
    with pytest.raises(download.DownloadError):
        download._transfer(response(status, b"other"), partial, 100)
    assert partial.read_bytes() == b"first"


# tar 내부 순서와 무관하게 같은 파일의 분할 조각을 연속된 번호로 합친다.
def test_join_and_extract(tmp_path):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zipped:
        zipped.writestr("labels/sample.json", b"{}")
    payload = buf.getvalue()
    source = tmp_path / "sample.tar"
    with tarfile.open(source, "w") as tar:
        for i, chunk in [(2, payload[40:]), (1, payload[:40])]:
            member = tarfile.TarInfo(f"data/TL1.zip.part{i}")
            member.size = len(chunk)
            tar.addfile(member, io.BytesIO(chunk))
    archive = tmp_path / "TL1.zip"
    download.assemble(source, archive, archive.name)
    assert archive.read_bytes() == payload
    assert download.unpack(archive, tmp_path / "output", "labels") == 1
    assert (tmp_path / "output/labels/sample.json").read_bytes() == b"{}"


# 상위 폴더를 가리키는 항목은 파일을 쓰기 전에 거부한다.
def test_no_external_path(tmp_path):
    archive = tmp_path / "TL1.zip"
    with zipfile.ZipFile(archive, "w") as zipped:
        zipped.writestr("../sample.json", b"{}")
    with pytest.raises(download.DownloadError, match="UNSAFE_ARCHIVE"):
        download.unpack(archive, tmp_path / "output", "labels")
    assert not (tmp_path / "sample.json").exists()
