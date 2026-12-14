"""Limits shared by the two in-memory Office readers."""

from io import BytesIO
from zipfile import BadZipFile, ZipFile

MAX_UPLOAD = 12 * 1024 * 1024


def checked_office(data: bytes, part: str) -> BytesIO:
    if not data or len(data) > MAX_UPLOAD:
        raise ValueError("Office 文件为空或超过 12 MiB")
    stream = BytesIO(data)
    try:
        with ZipFile(stream) as package:
            items = package.infolist()
            if len(items) > 2000 or sum(item.file_size for item in items) > 64 * 1024**2:
                raise ValueError("Office 文件解压后过大")
            if part not in package.namelist() or any(
                item.flag_bits & 1 or item.filename.lower().endswith("vbaproject.bin")
                for item in items
            ):
                raise ValueError("请提供未加密、无宏的相应 Office 文件")
    except BadZipFile as exc:
        raise ValueError("Office 文件损坏或格式不符") from exc
    stream.seek(0)
    return stream
