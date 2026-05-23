from io import BytesIO
import ipaddress
import socket
from urllib.parse import urlparse

import certifi
import httpx
from pypdf import PdfReader

from app.errors import MalformedDocumentError, RetryableJobError

# Some hosts (e.g. academic nginx) reject or drop the default httpx User-Agent.
_FETCH_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "application/pdf,application/octet-stream,*/*;q=0.8",
}


def fetch_document_text(
    document_url: str,
    timeout_seconds: int,
    max_bytes: int,
    *,
    block_private_hosts: bool,
    ssl_verify: bool = True,
) -> str:
    parsed = urlparse(document_url)
    if parsed.scheme not in {"http", "https"}:
        raise MalformedDocumentError("Only http and https document URLs are allowed")
    if not parsed.hostname:
        raise MalformedDocumentError("Document URL must include a hostname")

    if block_private_hosts:
        _assert_public_hostname(parsed.hostname)

    verify: bool | str = certifi.where() if ssl_verify else False

    try:
        with httpx.stream(
            "GET",
            document_url,
            timeout=timeout_seconds,
            follow_redirects=True,
            headers=_FETCH_HEADERS,
            verify=verify,
        ) as response:
            if response.status_code >= 500:
                raise RetryableJobError(f"Source document server error: {response.status_code}")
            if response.status_code >= 400:
                raise MalformedDocumentError(f"Document URL returned {response.status_code}")

            content_type = (response.headers.get("content-type") or "").lower()
            chunks: list[bytes] = []
            total = 0
            for chunk in response.iter_bytes():
                total += len(chunk)
                if total > max_bytes:
                    raise MalformedDocumentError(f"Document exceeds maximum size of {max_bytes} bytes")
                chunks.append(chunk)
            raw = b"".join(chunks)
    except httpx.TimeoutException as exc:
        raise RetryableJobError(f"Document fetch timed out: {exc}") from exc
    except httpx.RequestError as exc:
        raise RetryableJobError(f"Document fetch request failed: {exc}") from exc

    is_pdf = (
        "pdf" in content_type
        or document_url.lower().split("?")[0].endswith(".pdf")
        or raw[:5].startswith(b"%PDF-")
    )
    if is_pdf:
        return _extract_pdf_text(raw)

    if "text/" in content_type:
        text = raw.decode("utf-8", errors="replace").strip()
        if not text:
            raise MalformedDocumentError("Text document is empty")
        return text

    try:
        text = raw.decode("utf-8").strip()
    except UnicodeDecodeError as exc:
        raise MalformedDocumentError("Unsupported document type; expected PDF or text") from exc

    if not text:
        raise MalformedDocumentError("Document content could not be parsed")
    return text


def _assert_public_hostname(hostname: str) -> None:
    """Reject URLs that resolve to loopback, link-local, or private addresses (SSRF mitigation)."""
    try:
        infos = socket.getaddrinfo(hostname, None, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise MalformedDocumentError(f"Could not resolve document host: {hostname}") from exc

    for _fam, _typ, _proto, _canon, sockaddr in infos:
        ip_str = sockaddr[0]
        try:
            ip_obj = ipaddress.ip_address(ip_str)
        except ValueError:
            continue
        if (
            ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or ip_obj.is_multicast
            or ip_obj.is_reserved
            or ip_obj.is_unspecified
        ):
            raise MalformedDocumentError("Document host resolves to a non-public address")


def _extract_pdf_text(raw: bytes) -> str:
    try:
        reader = PdfReader(BytesIO(raw))
        text_parts = [page.extract_text() or "" for page in reader.pages]
    except Exception as exc:  # noqa: BLE001
        raise MalformedDocumentError("Unable to parse PDF document") from exc

    text = "\n".join(part.strip() for part in text_parts if part.strip()).strip()
    if not text:
        raise MalformedDocumentError("PDF contains no extractable text")
    return text
