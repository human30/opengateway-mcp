"""What may be read from this computer and where results may be written.

An agent picks these paths, so a wrong or tricked one must not send a private key to an API
or overwrite somebody's work. Uploads are recognised by their content, never by their name
alone, and nothing that exists is ever overwritten. Nothing here knows about OpenGateway.
"""

from __future__ import annotations

import base64
import binascii
import os
import re
import tempfile
import time
from typing import BinaryIO, Optional
from urllib.parse import urlparse
from urllib.request import url2pathname

from .mcp_stdio import ToolError

_EXTENSIONS = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/gif": "gif",
    "image/webp": "webp",
    "image/bmp": "bmp",
    "image/tiff": "tiff",
    "image/avif": "avif",
    "image/heic": "heic",
    "audio/mpeg": "mp3",
    "audio/wav": "wav",
    "audio/flac": "flac",
    "audio/ogg": "ogg",
    "audio/mp4": "m4a",
    "audio/aac": "aac",
    "audio/amr": "amr",
    "audio/aiff": "aiff",
    "audio/x-caf": "caf",
    "video/webm": "webm",
    "video/mp4": "mp4",
}
_SYSTEM_DIRS = (
    "/bin", "/sbin", "/usr", "/etc", "/lib", "/lib64", "/boot", "/dev", "/proc", "/sys",
    "/System", "/Library", "/Applications", "/private/etc", "/cores", "/opt/homebrew",
)  # fmt: skip
_PRIVATE_DIRS = frozenset({".ssh", ".gnupg", ".aws", ".azure", ".kube", ".docker", ".git"})
_SECRET_NAME = re.compile(
    r"\.env.*|id_[a-z0-9_]+|(oauth_)?cred(ential)?s.*|\.(netrc|npmrc|pypirc|pgpass|git-credentials)|"
    r"(mcp_config|auth|secrets?|tokens?)\.(json|ya?ml|toml|ini|txt)|"
    r".*\.(pem|key|p12|pfx|jks|ppk|kdbx|keychain-db|tfstate)",
    re.IGNORECASE,
)


def sniff(raw: bytes) -> str:
    """The media type the bytes themselves show, or ``""`` when they are not known media."""
    for magic, mime in (
        (b"\x89PNG\r\n\x1a\n", "image/png"),
        (b"\xff\xd8\xff", "image/jpeg"),
        (b"GIF87a", "image/gif"),
        (b"GIF89a", "image/gif"),
        (b"II*\x00", "image/tiff"),
        (b"MM\x00*", "image/tiff"),
        (b"ID3", "audio/mpeg"),
        (b"fLaC", "audio/flac"),
        (b"OggS", "audio/ogg"),
        (b"#!AMR", "audio/amr"),
        (b"caff\x00", "audio/x-caf"),
        (b"\x1aE\xdf\xa3", "video/webm"),
    ):
        if raw.startswith(magic):
            return mime
    if raw[:2] == b"BM" and raw[6:10] == b"\x00" * 4:
        return "image/bmp"
    if raw[:4] == b"RIFF":
        return {b"WEBP": "image/webp", b"WAVE": "audio/wav"}.get(raw[8:12], "")
    if raw[:4] == b"FORM" and raw[8:12] in (b"AIFF", b"AIFC"):
        return "audio/aiff"
    if raw[4:8] == b"ftyp":
        brand = raw[8:12]
        if brand in (b"avif", b"avis"):
            return "image/avif"
        if brand in (b"heic", b"heix", b"hevc", b"hevx", b"mif1", b"msf1"):
            return "image/heic"
        return "audio/mp4" if brand in (b"M4A ", b"M4B ") else "video/mp4"
    if len(raw) > 3 and raw[0] == 0xFF and raw[1] & 0xE0 == 0xE0:
        layer, version = (raw[1] >> 1) & 3, (raw[1] >> 3) & 3
        if raw[1] & 0xF6 == 0xF0:
            return "audio/aac"
        # Layers II and III only: FF FE, which would be layer I, also opens UTF-16 text.
        if layer in (1, 2) and version != 1 and raw[2] >> 4 != 0xF and (raw[2] >> 2) & 3 != 3:
            return "audio/mpeg"
    return ""


def extension(mime: str, default: str = "bin") -> str:
    return _EXTENSIONS.get(mime, default)


def mebibytes(size: int) -> str:
    return f"{size / 1048576:.1f} MiB"


def load_media(ref: str, kinds: tuple[str, ...], max_bytes: int) -> tuple[bytes, str, str]:
    """Read ``(bytes, file name, media type)`` from a local path or a base64 data URL.

    ``kinds`` lists the accepted type prefixes, such as ``("image/",)``. Web addresses are
    refused: the agent has its own way to download, and this server then never fetches an
    address that a page or a prompt chose.
    """
    value = ref.strip()
    wanted = " or ".join(kind.rstrip("/") for kind in kinds)
    if value.lower().startswith("data:"):
        head, comma, payload = value.partition(",")
        if not comma or not head.lower().endswith(";base64"):
            raise ToolError("Only base64 data URLs are accepted. A local file path is simpler.")
        try:
            raw = base64.b64decode(payload, validate=True)
        except (binascii.Error, ValueError):
            raise ToolError("The data URL is not valid base64.") from None
        name = "media"
    elif re.match(r"^(https?|ftp)://", value, re.IGNORECASE):
        raise ToolError("Web addresses are not read here. Download the file and pass its path.")
    else:
        path = _expand(value)
        if not os.path.isfile(path):
            raise ToolError(f"File not found: {path}")
        name = os.path.basename(path)
        if os.path.getsize(path) > max_bytes:
            raise ToolError(f"{name} is larger than the limit of {mebibytes(max_bytes)}.")
        try:
            with open(path, "rb") as handle:
                raw = handle.read(max_bytes + 1)
        except OSError as exc:
            raise ToolError(f"Could not read {path}: {exc.strerror}") from None
    if len(raw) > max_bytes:
        raise ToolError(f"{name} is larger than the limit of {mebibytes(max_bytes)}.")
    mime = sniff(raw)
    if not mime or not mime.startswith(kinds):
        found = f" (its content is {mime})" if mime else ""
        raise ToolError(f"{name} is not a supported {wanted} file{found}, so it was not sent.")
    if "." not in name:
        name = f"{name}.{extension(mime)}"
    return raw, name, mime


def load_text(ref: str, max_bytes: int) -> tuple[str, str]:
    """Read ``(file name, text)`` from a local path.

    A text can hold anything, so a file is refused when its place, its name or its content says
    that it holds secrets. A password in an ordinary file can't be told from other words.
    """
    if re.match(r"^(https?|ftp|data):", ref.strip(), re.IGNORECASE):
        raise ToolError("Web addresses are not read here. Give a file path, or put the text in.")
    path = _expand(ref.strip())
    if not os.path.isfile(path):
        raise ToolError(f"File not found: {path}")
    real, name = os.path.realpath(path), os.path.basename(path)
    parts = {part.lower() for part in real.replace("\\", "/").split("/")[:-1]}
    secret = parts & (_PRIVATE_DIRS | {".config"}) or any(
        _SECRET_NAME.fullmatch(os.path.basename(place)) for place in (path, real)
    )
    raw = b""
    if not secret:
        try:
            with open(path, "rb") as handle:
                raw = handle.read(max_bytes + 1)
        except OSError as exc:
            raise ToolError(f"Could not read {path}: {exc.strerror}") from None
    utf16 = raw[:2] in (b"\xff\xfe", b"\xfe\xff")  # What ">" writes in Windows PowerShell.
    if len(raw) > max_bytes:
        raise ToolError(f"{name} is larger than the limit of {mebibytes(max_bytes)}.")
    try:
        words = raw.decode("utf-16" if utf16 else "utf-8-sig")
    except UnicodeDecodeError:
        raise ToolError(f"{name} is not UTF-8 text, so it was not sent.") from None
    if secret or "PRIVATE KEY-----" in words:
        raise ToolError(f"{name} looks like it holds secrets, so it was not sent.")
    return name, words


def data_url(raw: bytes, mime: str) -> str:
    return f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"


def _expand(path: str) -> str:
    if path.lower().startswith("file://"):
        path = url2pathname(urlparse(path).path)
    path = os.path.expanduser(path)
    if not os.path.isabs(path):
        raise ToolError(
            f"Give an absolute path, not {path!r}: this server doesn't run in your workspace."
        )
    return os.path.normpath(path)


class Outputs:
    """Writes results into ``default_dir`` or where a call asks, never over an existing file."""

    def __init__(self, default_dir: str):
        self.default_dir = default_dir

    def plan(self, save_to: Optional[str], stem: str) -> tuple[str, str, Optional[str]]:
        """Resolve ``save_to`` to ``(folder, stem, extension asked for)`` and check it.

        Called before a paid request, so that a bad destination costs nothing.
        """
        asked: Optional[str] = None
        if save_to and save_to.strip():
            path = _expand(save_to.strip())
            base, ext = os.path.splitext(os.path.basename(path))
            if os.path.isdir(path) or save_to.rstrip().endswith(("/", os.sep)) or not ext:
                folder = path
            else:
                folder, stem, asked = os.path.dirname(path), base, ext[1:].lower()
            self._refuse_unsafe(folder, os.path.basename(path))
        else:
            folder = self.default_dir
        try:
            os.makedirs(folder, exist_ok=True)
            with tempfile.TemporaryFile(dir=folder):
                pass
        except OSError as exc:
            raise ToolError(f"Can't write to {folder}: {exc.strerror}. Nothing was sent.") from None
        return folder, stem, asked

    def _refuse_unsafe(self, folder: str, name: str) -> None:
        real = os.path.realpath(folder)
        own = os.path.realpath(self.default_dir)
        if real == own or real.startswith(own + os.sep):
            return
        parts = {part.lower() for part in real.replace("\\", "/").split("/")}
        system = any(real == d or real.startswith(d + "/") for d in _SYSTEM_DIRS)
        windows = re.match(r"^[a-z]:[\\/](windows|program files|programdata)", real, re.IGNORECASE)
        library = os.path.join(os.path.realpath(os.path.expanduser("~")), "Library") + os.sep
        cloud = (library + "Mobile Documents", library + "CloudStorage")
        in_library = (real + os.sep).startswith(library) and not real.startswith(cloud)
        if system or windows or in_library or parts & _PRIVATE_DIRS or name.startswith("."):
            raise ToolError(
                f"Results are not saved in system or credential folders ({folder}). "
                "Nothing was sent."
            )

    @staticmethod
    def open_new(folder: str, stem: str, ext: str) -> tuple[BinaryIO, str]:
        """Create a file that did not exist and return ``(binary handle, path)``."""
        stem = re.sub(r"[^\w.\- ]+", "_", stem).strip(" .")[:80] or "result"
        for number in range(1, 10000):
            suffix = "" if number == 1 else f"-{number}"
            path = os.path.join(folder, f"{stem}{suffix}.{ext}")
            try:
                fd = os.open(
                    path,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0),
                    0o644,
                )
            except FileExistsError:
                continue
            return os.fdopen(fd, "wb"), path
        raise ToolError(f"No free file name left for {stem} in {folder}.")

    def save(self, plan: tuple[str, str, Optional[str]], raw: bytes, ext: str) -> str:
        folder, stem, _ = plan
        handle, path = self.open_new(folder, stem, ext)
        with handle:
            handle.write(raw)
        return path


def stamp(prefix: str) -> str:
    return f"{prefix}-{time.strftime('%Y%m%d-%H%M%S')}"
