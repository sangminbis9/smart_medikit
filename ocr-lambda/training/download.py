"""AI-Hub Shell 0.6의 공식 633번 파일 API를 키 노출 없이 호출한다."""

import argparse
import getpass
import hashlib
import http.client
import json
import re
import shutil
import stat
import struct
import sys
import tarfile
import zipfile
import zlib
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

HOST = "api.aihub.or.kr"
# 공식 파일 목록의 표시 단위다. 실제 수신량·해시는 파일별로 따로 기록한다.
FILES = {
    "51046": ("TL1.zip", 431.26, "labels"),
    "51047": ("TL2.zip", 892.35, "labels"),
    "51048": ("TS1.zip", 62.19 * 1024, "images"),
    "51049": ("TS2.zip", 57.73 * 1024, "images"),
    "51050": ("VL1.zip", 330.78, "labels"),
    "51051": ("VS1.zip", 30.13 * 1024, "images"),
}
BLOCK = 1024 * 1024


# 네트워크 오류 메시지나 응답 본문 대신 고정 사유만 전달한다.
class DownloadError(Exception):
    pass


# 본문에 서명 URL이나 계정 정보가 있을 수 있어 출력하지 않는다.
def _check(response):
    if response.status in (200, 206) and "text" not in response.getheader("Content-Type", ""):
        return
    message = response.read(4096).decode("utf8", "replace")
    if "신청" in message and "승인" in message:
        raise DownloadError("DATASET_APPROVAL_REQUIRED")
    if "인증실패" in message or response.status in (401, 403):
        raise DownloadError("AUTH_DENIED")
    raise DownloadError(f"HTTP_{response.status}")


# 현재 파일 목록을 조회한다. 목록 조회 자체는 인증이나 다운로드 승인의 근거가 아니다.
def listing():
    connection = http.client.HTTPSConnection(HOST, timeout=30)
    try:
        connection.request("GET", "/info/633.do")
        response = connection.getresponse()
        data = response.read(65536).decode("utf8")
        for number, (name, _, _) in FILES.items():
            if not re.search(re.escape(name) + r"\s*\|[^\n]+\|\s*" + number + r"\b", data):
                raise DownloadError("FILE_LIST_CHANGED")
        return list(FILES)
    finally:
        connection.close()


# 서버가 Range를 무시하면 기존 앞부분과 바이트 대조 후 나머지만 덧붙인다.
def _transfer(response, partial, maximum):
    _check(response)
    offset = partial.stat().st_size if partial.exists() else 0
    length = response.getheader("Content-Length")
    total = int(length) if length else None
    if response.status == 206:
        match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", response.getheader("Content-Range", ""))
        if not match or int(match[1]) != offset or int(match[2]) != int(match[3]) - 1:
            raise DownloadError("INVALID_RANGE")
        total = int(match[3])
    elif offset:
        with partial.open("rb") as existing:
            while previous := existing.read(BLOCK):
                if response.read(len(previous)) != previous:
                    raise DownloadError("REMOTE_CONTENT_CHANGED")
    if total is not None and not offset <= total <= maximum:
        raise DownloadError("SIZE_MISMATCH")
    with partial.open("ab") as output:
        while chunk := response.read(BLOCK):
            if not output.tell() and (len(chunk) < 512 or chunk[257:262] != b"ustar"):
                raise DownloadError("NOT_A_TAR_ARCHIVE")
            if output.tell() + len(chunk) > maximum:
                raise DownloadError("SIZE_LIMIT")
            output.write(chunk)
        if not output.tell() or (total is not None and output.tell() != total):
            raise DownloadError("INCOMPLETE")


# 공식 다운로드 API가 발급한 단회용 경로만 따라간다. 키는 스트림 서버에 전달하지 않는다.
def receive(directory, number, key, probe=False):
    if number not in FILES or not re.fullmatch(r"[!-~]{1,512}", key):
        raise DownloadError("INVALID_INPUT")
    directory.mkdir(parents=True, exist_ok=True)
    partial = directory / f"{number}.tar.part"
    headers = {
        "apikey": key,
        "Cache-Control": "no-cache",
        "Accept": "*/*",
        "User-Agent": "SMART-MEDIKIT/1.0",
    }
    offset = partial.stat().st_size if partial.exists() else 0
    size = int(FILES[number][1] * BLOCK)
    if not probe:
        if offset:
            headers["Range"] = f"bytes={offset}-"
        if shutil.disk_usage(directory).free < 2.2 * size - offset + 2**30:
            raise DownloadError("DISK_SPACE")
    connection = http.client.HTTPSConnection(HOST, timeout=120)
    try:
        connection.request("GET", f"/down/0.6/633.do?fileSn={number}", headers=headers)
        response = connection.getresponse()
        if response.status == 302:
            target = urlsplit(response.getheader("Location", ""))
            if (
                target.scheme != "https"
                or target.netloc != "stream.aihub.or.kr"
                or target.path != "/shellStream.do"
                or not target.query
                or target.fragment
            ):
                raise DownloadError("INVALID_STREAM_REDIRECT")
            connection.close()
            connection = http.client.HTTPSConnection("stream.aihub.or.kr", timeout=120)
            public = {k: v for k, v in headers.items() if k != "apikey"}
            connection.request("GET", target.path + "?" + target.query, headers=public)
            response = connection.getresponse()
        if probe:
            _check(response)
            if response.read(512)[257:262] != b"ustar":
                raise DownloadError("NOT_A_TAR_ARCHIVE")
            return None
        _transfer(response, partial, int(size * 1.1))
        return partial
    finally:
        connection.close()


# 검증 전 쓰기 중인 파일을 완료된 결과와 구분한다.
def checksum(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


# tar 경로를 디스크에 풀지 않고, 지정한 ZIP 조각만 숫자 순서대로 합친다.
def assemble(source, destination, expected):
    temporary = destination.with_suffix(".assembling")
    if destination.exists():
        raise DownloadError("DESTINATION_EXISTS")
    with tarfile.open(source, "r:") as archive:
        parts = {}
        for member in archive:
            if member.isdir():
                continue
            name = PurePosixPath(member.name).name
            match = re.fullmatch(re.escape(expected) + r"(?:\.part(\d+))?", name)
            if not match or not member.isfile() or member.issparse():
                raise DownloadError("UNEXPECTED_ARCHIVE_MEMBER")
            number = -1 if match[1] is None else int(match[1])
            if number in parts:
                raise DownloadError("DUPLICATE_PART")
            parts[number] = member
        order = sorted(parts)
        # 공식 대용량 스트림은 순번 대신 0, 1073741824처럼 시작 바이트를 붙이기도 한다.
        offsets, offset = [], 0
        for number in order:
            offsets.append(offset)
            offset += parts[number].size
        if not order or (
            order not in ([-1], offsets)
            and (order[0] not in (0, 1) or order != list(range(order[0], order[0] + len(order))))
        ):
            raise DownloadError("MISSING_PART")
        with temporary.open("wb") as output:
            for number in order:
                with archive.extractfile(parts[number]) as stream:
                    shutil.copyfileobj(stream, output, BLOCK)
    with zipfile.ZipFile(temporary) as zipped:
        total = sum(m.file_size for m in zipped.infolist())
        if not total or total > temporary.stat().st_size * 60 or zipped.testzip() is not None:
            raise DownloadError("ZIP_VALIDATION_FAILED")
    temporary.replace(destination)


# 경로 이탈·링크·중복 파일을 차단하고 원천 이미지 또는 JSON만 압축 해제한다.
def unpack(path, output, kind):
    allowed = {".json"} if kind == "labels" else {".jpg", ".jpeg", ".png", ".bmp", ".webp"}
    output.mkdir(exist_ok=True, parents=True)
    seen = set()
    with zipfile.ZipFile(path) as archive:
        for item in archive.infolist():
            if item.is_dir():
                continue
            name = PurePosixPath(item.filename)
            target = (output / name).resolve()
            if (
                name.is_absolute()
                or ".." in name.parts
                or ":" in item.filename
                or "\\" in item.filename
                or stat.S_ISLNK(item.external_attr >> 16)
                or not target.is_relative_to(output.resolve())
                or target in seen
            ):
                raise DownloadError("UNSAFE_ARCHIVE")
            if name.suffix.lower() not in allowed:
                continue
            if item.file_size > 256 * BLOCK:
                raise DownloadError("MEMBER_TOO_LARGE")
            seen.add(target)
            target.parent.mkdir(exist_ok=True, parents=True)
            if target.exists() and target.stat().st_size == item.file_size:
                if zlib.crc32(target.read_bytes()) == item.CRC:
                    continue
            if shutil.disk_usage(output).free < item.file_size + 2**30:
                raise DownloadError("DISK_SPACE")
            tmp = target.with_suffix(target.suffix + ".part")
            with archive.open(item) as src, tmp.open("wb") as dest:
                shutil.copyfileobj(src, dest, BLOCK)
            tmp.replace(target)
    if not seen:
        raise DownloadError("NO_DATA")
    return len(seen)


# 승인 후 파일 단위로 재개한다. 공식 해시가 없으므로 첫 수신은 크기와 ZIP CRC로 검사한다.
def download(directory, number, key, extract):
    name, size, kind = FILES[number]
    destination = directory / name
    record = directory / (name + ".json")
    fresh = not destination.exists()
    if fresh:
        partial = receive(directory, number, key)
        assemble(partial, destination, name)
    length = destination.stat().st_size
    if not 0.90 * size * BLOCK <= length <= 1.1 * size * BLOCK:
        raise DownloadError("UNEXPECTED_ZIP_SIZE")
    digest = checksum(destination)
    if record.exists():
        previous = json.loads(record.read_text(encoding="utf8"))
        if previous["sha256"] != digest:
            raise DownloadError("LOCAL_HASH_CHANGED")
    elif not fresh:
        with zipfile.ZipFile(destination) as archive:
            if archive.testzip() is not None:
                raise DownloadError("CRC_ERROR")
    metadata = {"dataset": 633, "file": number, "bytes": length, "sha256": digest}
    record.write_text(json.dumps(metadata), encoding="utf8")
    if fresh:
        partial.unlink()
    if extract:
        metadata["members"] = unpack(destination, directory / kind / number, kind)
    return metadata


class _Parts:
    # 내려받은 시점까지 연속된 조각만 논리적인 ZIP 바이트 범위로 매핑한다.
    def __init__(self, stream, name):
        self.stream = stream
        self.position = self.end = 0
        self.chunks = []
        length = stream.seek(0, 2)
        stream.seek(0)
        with tarfile.open(fileobj=stream, mode="r:") as archive:
            for member in archive:
                if member.isdir():
                    continue
                part = PurePosixPath(member.name).name
                if not member.isfile() or part != f"{name}.part{self.end}":
                    raise DownloadError("UNEXPECTED_ARCHIVE_MEMBER")
                if length <= member.offset_data:
                    break
                self.chunks.append((self.end, member.offset_data))
                self.end += min(member.size, length - member.offset_data)
                if member.offset_data + member.size + 512 > length:
                    break

    # 조각 사이의 tar 헤더를 제외하고 ZIP 항목을 연속해서 읽는다.
    def read(self, size):
        data = bytearray()
        while size > 0 and self.position < self.end:
            start, offset = self.chunks[0]
            stop = self.chunks[1][0] if len(self.chunks) > 1 else self.end
            if self.position >= stop:
                self.chunks.pop(0)
                continue
            self.stream.seek(offset + self.position - start)
            piece = self.stream.read(min(size, stop - self.position))
            if not piece:
                raise DownloadError("INCOMPLETE_MEMBER")
            data.extend(piece)
            self.position += len(piece)
            size -= len(piece)
        return bytes(data)

    # 현재 위치에서 다음 항목까지의 압축 본문을 건너뛴다.
    def seek(self, size, whence):
        if whence != 1 or size < 0:
            raise DownloadError("INVALID_SEEK")
        self.position += size

    # 전체 ZIP의 중앙 디렉터리가 없어도 수신이 끝난 범위만 해제한다.
    def tell(self):
        return self.position


# 전송 중인 공식 파일에서 CRC 검증이 끝난 의약품 표본만 꺼낸다.
def pilot(directory, number, limit, otc=False):
    if number not in ("51046", "51048") or not 0 < limit <= 10000:
        raise DownloadError("INVALID_SAMPLE")
    name, _, kind = FILES[number]
    output = directory / ("otc" if otc else "pilot") / kind
    output.mkdir(parents=True, exist_ok=True)
    final = directory / name
    part = directory / f"{number}.tar.part"
    pattern = r"result/medicine/" + (
        r"annotations/(medicine_[0-9]+\.json)"
        if kind == "labels"
        else r"images/(medicine_[0-9]+\.(?i:jpe?g|png))"
    )
    source = final if final.exists() else part
    hashes = {}
    allowed = set()
    if otc and kind == "images":
        for path in (output.parent / "labels").glob("medicine_*.json"):
            allowed.add(json.loads(path.read_bytes())["images"][0]["name"])
        if not allowed:
            raise DownloadError("OTC_LABELS_REQUIRED")
    with source.open("rb") as stream:
        end = source.stat().st_size
        if source == part:
            stream = _Parts(stream, name)
            end = stream.end
        # 전체 ZIP의 중앙 디렉터리가 아직 없어도 완결된 개별 파일의 크기와 CRC를 확인한다.
        while len(hashes) < limit and stream.tell() + 30 <= end:
            header = struct.unpack("<4s5H3I2H", stream.read(30))
            signature, _, flags, method, _, _, crc, compressed, size, n, extra = header
            if signature == b"PK\x01\x02":
                break
            if signature != b"PK\x03\x04" or flags & ~2048 or method not in (0, 8):
                raise DownloadError("UNSUPPORTED_SAMPLE")
            if size > 32 * BLOCK or compressed > 32 * BLOCK:
                raise DownloadError("MEMBER_TOO_LARGE")
            if stream.tell() + n + extra + compressed > end:
                break
            filename = stream.read(n).decode("utf8")
            stream.seek(extra, 1)
            if filename.endswith("/") and not size and not compressed:
                continue
            match = re.fullmatch(pattern, filename)
            if not match:
                break
            if allowed and match[1] not in allowed:
                stream.seek(compressed, 1)
                continue
            target = output / match[1]
            if match[1] in hashes or target.is_symlink():
                raise DownloadError("UNSAFE_ARCHIVE")
            data = stream.read(compressed)
            if method == 8:
                decoder = zlib.decompressobj(-15)
                data = decoder.decompress(data, size + 1)
                if not decoder.eof or decoder.unused_data:
                    raise DownloadError("INCOMPLETE_MEMBER")
            if len(data) != size or zlib.crc32(data) != crc:
                raise DownloadError("CRC_ERROR")
            if otc and kind == "labels":
                metadata = json.loads(data)["images"][0]
                if metadata.get("product_category") != "의약품_일반의약품":
                    continue
            digest = hashlib.sha256(data).hexdigest()
            if target.exists():
                if checksum(target) != digest:
                    raise DownloadError("LOCAL_HASH_CHANGED")
            else:
                temp = target.with_suffix(".partial")
                with temp.open("xb") as out:
                    out.write(data)
                temp.replace(target)
            hashes[match[1]] = digest
    record = output.parent / f"{number}.sha256"
    record.write_text("".join(f"{sha}  {key}\n" for key, sha in hashes.items()), encoding="utf8")
    return len(hashes)


# 자격증명은 인수나 파일에 쓰지 않고 대화형 단말에서만 입력받는다.
def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--files", choices=FILES, nargs="+")
    parser.add_argument("--probe", action="store_true")
    parser.add_argument("--extract", action="store_true")
    parser.add_argument("--pilot", type=int, help="TL1·TS1에서 읽을 의약품 표본 수")
    parser.add_argument("--otc", action="store_true", help="일반의약품 분류의 표본만 추출")
    args = parser.parse_args()
    try:
        if args.pilot is not None:
            if args.files or args.extract or args.probe:
                parser.error("표본 추출은 로컬 파일에서만 실행합니다.")
            for number in ("51046", "51048"):
                print(number, pilot(args.output, number, args.pilot, args.otc))
            return
        if args.otc:
            parser.error("일반의약품 선별은 --pilot과 같이 실행하세요.")
        if not args.files:
            for number in listing():
                print(number, FILES[number][0])
            return
        if not sys.stdin.isatty():
            raise DownloadError("INTERACTIVE_INPUT_REQUIRED")
        key = getpass.getpass("AI-Hub API 키 입력 (화면에 표시되지 않음) ")
        for number in args.files:
            if args.probe:
                receive(args.output, number, key, True)
                print(number, "접근 확인")
            else:
                print(download(args.output, number, key, args.extract))
    except DownloadError as error:
        parser.exit(1, f"다운로드 중단 ({error}).\n")
    except Exception as error:
        parser.exit(1, f"다운로드 중단 ({type(error).__name__}).\n")


if __name__ == "__main__":
    main()
