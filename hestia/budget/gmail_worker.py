"""Length-framed client and isolated parser for in-memory Gmail documents.

The sidecar image runs this module directly. Only the PDF renderer imports
pypdf. Hestia uses the client for all live input.
"""
from __future__ import annotations

from collections import deque
from collections.abc import Iterable, Iterator
from html.parser import HTMLParser
from io import BytesIO
from itertools import chain, islice
import logging
import os
from pathlib import Path
import re
import resource
import select
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import zlib


PARSER_SOCKET = "/run/hestia-receipt-parser/worker.sock"
PARSE_TIMEOUT_SECONDS = 5.0
_READY_TIMEOUT_SECONDS = 1.0
MAX_HTML_BYTES = 1024 * 1024
MAX_PDF_BYTES = 5 * 1024 * 1024
MAX_PDF_PAGES = 10
MAX_PDF_STREAM_BYTES = 4 * 1024 * 1024
MAX_PDF_DECOMPRESSED_BYTES = 8 * 1024 * 1024
MAX_PDF_RECURSION = 64
_PDF_CHILD_ADDRESS_SPACE = 192 * 1024 * 1024
_PDF_WHITESPACE = b"\0\t\n\f\r "  # ISO 32000-1, Table 1
_MAX_FLATE_PADDING_BYTES = 32
MAX_TEXT_BYTES = 32 * 1024
MAX_TEXT_LINES = 500
_PDF_LAST_PAGE_BYTES = 8 * 1024
_PDF_LAST_PAGE_LINES = 100
PDF_TRUNCATION_MARKER = "--- [truncated] ---"
_PDF_TRUNCATION_MARKER_BYTES = PDF_TRUNCATION_MARKER.encode("ascii")
_MAX_REQUEST_BYTES = 11 * 1024 * 1024 // 2
_MAX_RESPONSE_BYTES = 64 * 1024
_KINDS = {"html": b"H", "text": b"T", "pdf": b"P"}
_LIMITS = {b"H": MAX_HTML_BYTES, b"T": MAX_HTML_BYTES, b"P": MAX_PDF_BYTES}
_TRUNCATED_PDF_KIND = b"d"
_DIAGNOSTIC_KINDS = frozenset(kind.lower() for kind in _LIMITS) | {_TRUNCATED_PDF_KIND}
_REJECTION_SUBCODES = frozenset({
    "parser_rejected", "unsupported", "payload_type", "empty", "size", "mime", "encoding",
    "pages", "encrypted", "invalid_pdf", "stream_size", "pdf_limit", "pdf_recursion", "memory",
    "text_size", "text_lines", "combining_marks",
})
_REJECTION_RESPONSES = {b"-" + subcode.encode("ascii"): subcode for subcode in _REJECTION_SUBCODES}
_TRANSPORT_SUBCODES = frozenset({"transport", "timeout", "protocol", "connection", "worker_eof"})
_HIDDEN = frozenset({"head", "script", "style", "noscript", "template", "iframe", "object", "svg"})
_BLOCKS = frozenset({"div", "p", "table", "tr", "td", "th", "li", "ul", "ol", "article", "section",
                     "hr", "blockquote", "pre", "h1", "h2", "h3", "h4", "h5", "h6", "dt", "dd"})
_CONTROL_CATEGORIES = frozenset({"Cc", "Cf", "Cs"})
_PDF_LINE = re.compile(r"(?!\Z)([^\r\n]*)(?:\r\n?|\n|$)")
_REMOTE = re.compile(r"(?i)\b(?:https?:|cid:|javascript:|data:[a-z0-9/+.-]{0,128}[;,])\S*")
_PARSER_WORKER_SEMAPHORE = threading.Semaphore(1)
_FIXTURE_ROOT = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "gmail"
_PDF_BENIGN_WARNINGS = frozenset({
    ("pypdf._reader", "Xref table not zero-indexed. ID numbers for objects will be corrected."),
    ("pypdf._cmap", "fontTools is required to fully parse the encoding of a CFF Type1 font in font "
     "dictionary %(font_dictionary)s, but is not installed. Consider installing fontTools if you encounter encoding problems."),
})


class WorkerUnavailable(RuntimeError):
    """Retryable parser transport or deadline failure."""

    def __init__(self, *args, subcode: str = "transport", kind: str | None = None):
        super().__init__(*args)
        self.subcode = subcode if isinstance(subcode, str) and subcode in _TRANSPORT_SUBCODES else "transport"
        self.kind = kind if kind in _KINDS else None


class WorkerRejected(ValueError):
    """Terminal malformed or oversized document."""

    default_subcode = "parser_rejected"

    def __init__(self, *args, subcode: str | None = None):
        super().__init__(*args)
        self.subcode = subcode if isinstance(subcode, str) and subcode in _REJECTION_SUBCODES else self.default_subcode


class PDFUnsupported(WorkerRejected):
    """The parser reported an unsupported PDF."""

    default_subcode = "unsupported"


class ParsedText(str):
    """Validated document text with the sidecar's truncation flag."""

    truncated: bool

    def __new__(cls, text: str, *, truncated: bool):
        result = super().__new__(cls, text)
        result.truncated = truncated
        return result


def _remaining(deadline: float) -> float:
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise TimeoutError
    return seconds


def _send_frame(connection: socket.socket, body: bytes, deadline: float) -> None:
    connection.settimeout(_remaining(deadline))
    connection.sendall(len(body).to_bytes(4, "big") + body)


def _read_exactly(connection: socket.socket, size: int, deadline: float) -> bytes:
    body = bytearray()
    while len(body) < size:
        connection.settimeout(_remaining(deadline))
        chunk = connection.recv(size - len(body))
        if not chunk:
            raise WorkerUnavailable(subcode="worker_eof")
        body.extend(chunk)
    return bytes(body)


def _read_frame(connection: socket.socket, limit: int, deadline: float) -> bytes:
    size = int.from_bytes(_read_exactly(connection, 4, deadline), "big")
    if not size:
        raise WorkerRejected(subcode="empty")
    if size > limit:
        raise WorkerRejected(subcode="size")
    return _read_exactly(connection, size, deadline)


def _validate_request(kind: bytes, payload: bytes) -> None:
    if kind not in _LIMITS:
        raise WorkerRejected(subcode="unsupported")
    if not isinstance(payload, bytes):
        raise WorkerRejected(subcode="payload_type")
    if not payload:
        raise WorkerRejected(subcode="empty")
    if len(payload) > _LIMITS[kind]:
        raise WorkerRejected(subcode="size")
    if kind == b"P" and not payload.startswith(b"%PDF-"):
        raise WorkerRejected(subcode="mime")


def _validate_output(response: bytes, *, allow_truncated: bool = False) -> ParsedText:
    if response == b"!":
        raise PDFUnsupported
    if response == b"-":
        raise WorkerRejected
    subcode = _REJECTION_RESPONSES.get(response)
    if subcode is not None:
        raise WorkerRejected(subcode=subcode)
    truncated = allow_truncated and response.startswith(b"~")
    if not (truncated or response.startswith(b"+")) or len(response) > MAX_TEXT_BYTES + 1:
        raise WorkerUnavailable(subcode="protocol")
    try:
        text = response[1:].decode("utf-8")
    except UnicodeDecodeError:
        raise WorkerUnavailable(subcode="protocol") from None
    if text.count("\n") >= MAX_TEXT_LINES or any(
        char != "\n" and unicodedata.category(char) in _CONTROL_CATEGORIES for char in text
    ):
        raise WorkerUnavailable(subcode="protocol")
    return ParsedText(text, truncated=truncated)


class ReceiptParserWorker:
    """Live parsing always uses the isolated Unix socket service."""

    def __init__(self, socket_path: str = PARSER_SOCKET):
        self.socket_path = socket_path

    def _exchange(self, request: bytes, *, deadline: float) -> bytes:
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                connection.settimeout(_remaining(deadline))
                connection.connect(self.socket_path)
                _send_frame(connection, request, deadline)
                response = _read_frame(connection, _MAX_RESPONSE_BYTES, deadline)
                _remaining(deadline)
                return response
        except TimeoutError:
            raise WorkerUnavailable(subcode="timeout") from None
        except WorkerRejected:
            raise WorkerUnavailable(subcode="protocol") from None
        except OSError:
            raise WorkerUnavailable(subcode="connection") from None

    def ready(self) -> bool:
        try:
            return self._exchange(b"?", deadline=time.monotonic() + _READY_TIMEOUT_SECONDS) == b"+"
        except WorkerUnavailable:
            return False

    def parse(self, kind: str, payload: bytes) -> ParsedText:
        code = _KINDS.get(kind, b"")
        _validate_request(code, payload)
        deadline = time.monotonic() + PARSE_TIMEOUT_SECONDS
        try:
            if code == b"P":
                response = self._exchange(_TRUNCATED_PDF_KIND + payload, deadline=deadline)
                if response != b"-":
                    return _validate_output(response, allow_truncated=True)
            response = self._exchange(code.lower() + payload, deadline=deadline)
            if response == b"-":
                # Older sidecars reject unrecognized kinds before rendering.
                response = self._exchange(code + payload, deadline=deadline)
            return _validate_output(response)
        except WorkerUnavailable as error:
            raise WorkerUnavailable(*error.args, subcode=error.subcode, kind=kind) from None


class _InvoiceHTML(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.hidden = []
        self.fragments = []

    def _boundary(self):
        if self.fragments and not self.fragments[-1].endswith("\n"):
            self.fragments.append("\n")

    def handle_starttag(self, tag, attrs):
        if tag in _HIDDEN:
            self.hidden.append(tag)
        elif not self.hidden:
            if tag == "br":
                self.fragments.append("\n")
            elif tag in _BLOCKS:
                self._boundary()

    def handle_endtag(self, tag):
        if self.hidden:
            if self.hidden[-1] == tag:
                self.hidden.pop()
        elif tag in _BLOCKS:
            self._boundary()

    def handle_data(self, data):
        if self.hidden:
            return
        if "\n" in data and data.isspace():
            # Source indentation around HTML tags is ordinary browser whitespace,
            # unlike a structural newline or an explicit pair of <br> elements.
            if self.fragments and not self.fragments[-1][-1].isspace():
                self.fragments.append(" ")
            return
        self.fragments.append(data)


def _bounded_text(raw: str, *, html: bool) -> bytes:
    text = raw.replace("\r\n", "\n").replace("\r", "\n").replace("\t", " ").strip()
    if len(text) > MAX_TEXT_BYTES:
        raise WorkerRejected(subcode="text_size")
    if text.count("\n") >= MAX_TEXT_LINES:
        raise WorkerRejected(subcode="text_lines")
    if html:
        text = _REMOTE.sub("", text)
    normalized = _visible_text(text)
    result = "\n".join(line.strip() for line in normalized.split("\n")).strip().encode("utf-8")
    if len(result) > MAX_TEXT_BYTES:
        raise WorkerRejected(subcode="text_size")
    return result


def _visible_text(text: str) -> str:
    visible = []
    combining_run = 0
    for char in text:
        if char != "\n" and unicodedata.category(char) in _CONTROL_CATEGORIES:
            continue
        combining_run = combining_run + 1 if unicodedata.combining(char) else 0
        if combining_run > 8:
            raise WorkerRejected(subcode="combining_marks")
        visible.append(char)
    return unicodedata.normalize("NFC", "".join(visible))


def _pdf_page_lines(text: str) -> Iterator[bytes | None]:
    for match in _PDF_LINE.finditer(text):
        start, end = match.span(1)
        if end - start > MAX_TEXT_BYTES:
            yield None
        else:
            yield _visible_text(text[start:end].replace("\t", " ")).strip().encode("utf-8")


def _pdf_line_prefix(lines: Iterable[bytes | None], *, max_lines: int = MAX_TEXT_LINES,
                     max_bytes: int = MAX_TEXT_BYTES) -> tuple[list[bytes], bool]:
    kept = []
    for line in lines:
        if line is None or len(kept) == max_lines or len(line) > max_bytes:
            return kept, True
        kept.append(line)
        max_bytes -= len(line) + 1  # Include the following newline if another line fits.
    return kept, False


def _pdf_line_suffix(lines: Iterable[bytes | None], *, max_lines: int = MAX_TEXT_LINES,
                     max_bytes: int = MAX_TEXT_BYTES) -> tuple[list[bytes], int]:
    kept = deque()
    remaining = max_bytes + 1  # The final line does not need a newline.
    dropped = 0
    for line in lines:
        if line is None or len(line) > max_bytes:
            dropped += len(kept) + 1
            kept.clear()
            remaining = max_bytes + 1
            continue
        size = len(line) + 1
        while len(kept) == max_lines or size > remaining:
            remaining += len(kept.popleft()) + 1
            dropped += 1
        kept.append(line)
        remaining -= size
    return list(kept), dropped


def _extract_pdf_pages(pages) -> tuple[bytes, bool]:
    front = []
    front_truncated = False
    front_bytes = MAX_TEXT_BYTES
    last_text = ""
    last_index = len(pages) - 1
    for index, page in enumerate(pages):
        # Also enforce stream limits on pages whose text will not be retained.
        # pypdf's text extractor skips /Contents when resources are absent.
        has_contents = page.get_contents() is not None
        if index == last_index:
            last_text = page.extract_text().strip()
        elif not front_truncated:
            if len(front) == MAX_TEXT_LINES or front_bytes <= 0:
                front_truncated = has_contents
                continue
            text = page.extract_text().strip()
            lines, front_truncated = _pdf_line_prefix(
                _pdf_page_lines(text), max_lines=MAX_TEXT_LINES - len(front), max_bytes=front_bytes,
            )
            front.extend(lines)
            front_bytes -= sum(len(line) + 1 for line in lines)

    last, last_dropped = _pdf_line_suffix(_pdf_page_lines(last_text))
    combined, overflow = _pdf_line_prefix(chain(front, last))
    truncated = front_truncated or last_dropped > 0 or overflow
    if truncated:
        # Keep the document's opening summary and reserve room for its final payment box.
        tail, tail_dropped = _pdf_line_suffix(last, max_lines=_PDF_LAST_PAGE_LINES, max_bytes=_PDF_LAST_PAGE_BYTES)
        # A long single page can provide both the opening and closing lines.
        head_lines = front or islice(_pdf_page_lines(last_text), last_dropped + tail_dropped)
        marker_bytes = len(_PDF_TRUNCATION_MARKER_BYTES) + 1
        head, _ = _pdf_line_prefix(
            head_lines, max_lines=MAX_TEXT_LINES - len(tail) - 1,
            max_bytes=MAX_TEXT_BYTES - sum(len(line) + 1 for line in tail) - marker_bytes,
        )
        combined = [*head, _PDF_TRUNCATION_MARKER_BYTES, *tail] if head else tail
    return b"\n".join(combined).strip(), truncated


def _pdf_text(payload: bytes) -> tuple[bytes, bool]:
    # These hooks are scoped to a single render in the disposable child. They
    # cover streams pypdf reads before it exposes any pages (xref and objects).
    from pypdf import PasswordType, PdfReader, apply_configuration, filters
    from pypdf._encryption import AlgV4, AlgV5
    from pypdf.errors import FileNotDecryptedError, LimitReachedError
    from pypdf.generic import StreamObject

    class RejectPDF(BaseException):
        """Abort pypdf recovery paths that catch Exception and return partial text."""

    class RejectPDFWarning(logging.Handler):
        def emit(self, record):
            # Match pinned pypdf templates without formatting document data.
            if record.levelno == logging.WARNING and (record.name, record.msg) in _PDF_BENIGN_WARNINGS:
                return
            raise RejectPDF("invalid_pdf")

    class EmptyUserPasswordReader(PdfReader):
        def _handle_encryption(self, password):
            super()._handle_encryption(b"")
            encryption = self._encryption
            if encryption._password_type == PasswordType.USER_PASSWORD:
                return

            # pypdf tries the owner credential first. If that matches, require
            # the empty user credential to independently unlock the same key.
            values = encryption.values
            if encryption.version <= 4:
                user_key = AlgV4.verify_user_password(
                    b"", encryption.revision, encryption.key_size, values.owner_password_value,
                    values.user_password_value, encryption.permissions, encryption.id1_entry,
                    encryption.encrypt_metadata,
                )
            else:
                user_key = AlgV5.verify_user_password(
                    encryption.revision, b"", values.user_password_value,
                    values.user_encryption_value,
                )
            if user_key != encryption._key:
                raise RejectPDF("encrypted")

    initialize_stream = StreamObject.initialize_from_dictionary
    decode_stream = filters.decode_stream_data
    decompress = filters.decompress
    decode_ascii85 = filters.ASCII85Decode.decode
    total = 0
    decoded = {}  # id of a stream: the stream, which keeps its id taken, and its data

    def remaining_stream_bytes() -> int:
        return min(MAX_PDF_STREAM_BYTES, MAX_PDF_DECOMPRESSED_BYTES - total)

    def charge_stream(data: bytes) -> None:
        nonlocal total
        total += len(data)
        if len(data) > MAX_PDF_STREAM_BYTES or total > MAX_PDF_DECOMPRESSED_BYTES:
            raise RejectPDF("stream_size")

    def read_stream(data):
        if "/F" in data:
            raise RejectPDF("unsupported")
        if "/Filter" not in data:
            charge_stream(data["__streamdata__"])
        return initialize_stream(data)

    def read_filtered_stream(stream):
        # pypdf decodes a stream again each time it reads it. Only the first time costs budget and work.
        if id(stream) in decoded:
            return decoded[id(stream)][1]
        limit = max(1, remaining_stream_bytes())
        with apply_configuration(
            lzw_maximum_output_length=limit,
            run_length_maximum_output_length=limit,
            brotli_maximum_output_length=limit,
        ):
            data = decode_stream(stream)
        charge_stream(data)
        decoded[id(stream)] = stream, data
        return data

    def strict_flate(data):
        # pypdf's default Flate recovery can accept a truncated zlib member.
        decoder = zlib.decompressobj()
        limit = remaining_stream_bytes()
        result = decoder.decompress(data, limit + 1)
        # Some producers count the EOL before endstream in the stream length.
        padding = decoder.unused_data
        if len(result) > limit:
            raise RejectPDF("stream_size")
        if not decoder.eof or len(padding) > _MAX_FLATE_PADDING_BYTES or padding.strip(_PDF_WHITESPACE):
            raise RejectPDF("invalid_pdf")
        return result

    def bounded_ascii85(data):
        # The decoder has no output cap. Each 'z' encodes four zero bytes.
        digits = data.translate(None, _PDF_WHITESPACE).removeprefix(b"<~").removesuffix(b"~>")
        zero_groups = digits.count(b"z")
        if 4 * zero_groups + 4 * (len(digits) - zero_groups) // 5 > remaining_stream_bytes():
            raise RejectPDF("stream_size")
        return decode_ascii85(data)

    logger = logging.getLogger("pypdf")
    handlers, level, propagate = logger.handlers, logger.level, logger.propagate
    recursion_limit = sys.getrecursionlimit()
    depth, frame = 0, sys._getframe()
    while frame is not None:
        depth += 1
        frame = frame.f_back

    logger.handlers = [RejectPDFWarning(logging.WARNING)]
    logger.setLevel(logging.WARNING)
    logger.propagate = False
    StreamObject.initialize_from_dictionary = staticmethod(read_stream)
    filters.decode_stream_data = read_filtered_stream
    filters.decompress = strict_flate
    filters.ASCII85Decode.decode = staticmethod(bounded_ascii85)
    try:
        with apply_configuration(
            maximum_declared_stream_length=MAX_PDF_STREAM_BYTES,
            array_based_stream_maximum_output_length=MAX_PDF_DECOMPRESSED_BYTES,
            stream_decoding_work_maximum_length=3 * MAX_PDF_STREAM_BYTES,
            page_tree_maximum_depth=MAX_PDF_RECURSION,
            page_tree_maximum_entries=MAX_PDF_PAGES * MAX_PDF_RECURSION,
            jbig2dec_binary=None,
            disable_legacy_handling=True,
        ):
            # The page tree is traversed iteratively. The interpreter limit
            # separately bounds recursive object parsing and form extraction.
            sys.setrecursionlimit(depth + MAX_PDF_RECURSION)
            reader = EmptyUserPasswordReader(BytesIO(payload), strict=True)
            if len(reader.pages) > MAX_PDF_PAGES:
                raise RejectPDF("pages")
            return _extract_pdf_pages(reader.pages)
    except RejectPDF as error:
        raise WorkerRejected(subcode=error.args[0]) from None
    except FileNotDecryptedError:
        raise WorkerRejected(subcode="encrypted") from None
    except LimitReachedError:
        raise WorkerRejected(subcode="pdf_limit") from None
    except RecursionError:
        raise WorkerRejected(subcode="pdf_recursion") from None
    except MemoryError:
        raise WorkerRejected(subcode="memory") from None
    except WorkerRejected:
        raise
    except Exception:
        raise WorkerRejected(subcode="invalid_pdf") from None
    finally:
        sys.setrecursionlimit(recursion_limit)
        filters.ASCII85Decode.decode = staticmethod(decode_ascii85)
        filters.decompress = decompress
        filters.decode_stream_data = decode_stream
        StreamObject.initialize_from_dictionary = staticmethod(initialize_stream)
        logger.handlers, logger.propagate = handlers, propagate
        logger.setLevel(level)


def _request_kind(code: bytes) -> bytes:
    return b"P" if code == _TRUNCATED_PDF_KIND else code.upper()


def _render(request: bytes) -> bytes:
    """Run only in the sidecar child or the bounded fixture subprocess."""
    code, payload = request[:1], request[1:]
    kind = _request_kind(code)
    try:
        _validate_request(kind, payload)
        if kind == b"P":
            text, truncated = _pdf_text(payload)
            if truncated:
                return b"~" + text if code == _TRUNCATED_PDF_KIND else b"-text_size"
            return b"+" + text
        text = payload.decode("utf-8")
        if kind == b"H":
            parser = _InvoiceHTML()
            parser.feed(text)
            parser.close()
            text = "".join(parser.fragments)
        return b"+" + _bounded_text(text, html=kind == b"H")
    except WorkerRejected as error:
        return b"-" + error.subcode.encode("ascii")
    except UnicodeDecodeError:
        return b"-encoding"


def _parser_child(listener: socket.socket, client: socket.socket, parent: socket.socket,
                  writer: socket.socket, request: bytes, deadline: float) -> None:
    listener.close()
    client.close()
    parent.close()
    with writer:
        # Lowercase kinds opt in to reason codes, and 'd' additionally opts in
        # to a truncation flag. Legacy clients keep their original reply format.
        kind = request[:1]
        if _request_kind(kind) == b"P":
            # Leave headroom for the supervisor under the 256 MiB cgroup cap.
            resource.setrlimit(resource.RLIMIT_AS, (_PDF_CHILD_ADDRESS_SPACE,) * 2)
        response = _render(request)
        if kind not in _DIAGNOSTIC_KINDS and response.startswith(b"-"):
            response = b"-"
        _send_frame(writer, response, deadline)


def _kill_and_wait(pid: int) -> None:
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    os.waitpid(pid, 0)


def _serve_request(listener: socket.socket, client: socket.socket, deadline: float) -> None:
    request = _read_frame(client, _MAX_REQUEST_BYTES, deadline)
    if request == b"?":
        _send_frame(client, b"+", deadline)
        return
    reader, writer = socket.socketpair()
    with reader, writer:
        pid = os.fork()
        if pid == 0:
            try:
                _parser_child(listener, client, reader, writer, request, deadline)
            finally:
                os._exit(0)
        writer.close()
        try:
            readable, _, _ = select.select((client, reader), (), (), _remaining(deadline))
            # An additional byte or EOF from the client cancels the request.
            if client in readable or reader not in readable:
                return
            response = _read_frame(reader, _MAX_RESPONSE_BYTES, deadline)
            _send_frame(client, response, deadline)
        finally:
            _kill_and_wait(pid)


def serve(socket_path: str = PARSER_SOCKET) -> None:
    """Start the serial supervisor in the confined container."""
    Path(socket_path).unlink(missing_ok=True)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        # The socket volume is shared only with Hestia, running as the same UID.
        os.umask(0o177)
        listener.bind(socket_path)
        listener.listen(1)
        while True:
            client, _ = listener.accept()
            with client:
                try:
                    _serve_request(listener, client, time.monotonic() + PARSE_TIMEOUT_SECONDS)
                except (OSError, WorkerRejected, WorkerUnavailable):
                    # No access log or exceptions containing message material.
                    pass


def _read_fixture(name: str, kind: bytes) -> bytes:
    try:
        directory = os.open(_FIXTURE_ROOT, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            try:
                if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                    raise WorkerRejected
                with os.fdopen(descriptor, "rb", closefd=False) as source:
                    return source.read(_LIMITS[kind] + 1)
            finally:
                os.close(descriptor)
        finally:
            os.close(directory)
    except OSError:
        raise WorkerRejected from None


def parse_fixture(name: str, *, production: bool = True, environ=None) -> str:
    """Explicit non-production helper for server-selected HTML/PDF fixtures."""
    env = os.environ if environ is None else environ
    if production or env.get("HESTIA_BUDGET_RECEIPTS_PARSER_ALLOW_SUBPROCESS") != "1":
        raise WorkerUnavailable
    path = Path(name)
    kind = {".html": b"H", ".pdf": b"P"}.get(path.suffix, b"")
    if path.name != name or not kind:
        raise WorkerRejected
    payload = _read_fixture(name, kind)
    _validate_request(kind, payload)
    with _PARSER_WORKER_SEMAPHORE, tempfile.TemporaryDirectory() as cwd:
        deadline = time.monotonic() + PARSE_TIMEOUT_SECONDS
        try:
            process = subprocess.Popen(
                (sys.executable, "-I", "-B", os.path.abspath(__file__), "--fixture", kind.decode("ascii")),
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env={}, cwd=cwd,
            )
        except OSError:
            raise WorkerUnavailable from None
        with process:
            try:
                response, _ = process.communicate(payload, timeout=_remaining(deadline))
                _remaining(deadline)
            except (subprocess.TimeoutExpired, TimeoutError):
                process.kill()
                process.communicate()
                raise WorkerUnavailable from None
        if process.returncode != 0:
            raise WorkerUnavailable
        return _validate_output(response)


def _fixture_child(kind: bytes) -> None:
    for limit, value in ((resource.RLIMIT_AS, 256 * 1024 * 1024), (resource.RLIMIT_CPU, 5),
                         (resource.RLIMIT_FSIZE, 0), (resource.RLIMIT_NOFILE, 32)):
        resource.setrlimit(limit, (value, value))
    sys.stdout.buffer.write(_render(kind + sys.stdin.buffer.read(_LIMITS[kind] + 1)))


if __name__ == "__main__":
    if sys.argv[1:] == ["--probe"]:
        raise SystemExit(0 if ReceiptParserWorker().ready() else 1)
    if len(sys.argv) == 3 and sys.argv[1] == "--fixture":
        _fixture_child(sys.argv[2].encode("ascii"))
    else:
        serve()
