"""Stream OSS objects through the application without staging downloads on disk."""

import mimetypes

from flask import Response
from werkzeug.http import parse_date, unquote_etag

import oss_store


_CONDITIONAL_HEADERS = (
    "If-Match", "If-None-Match", "If-Modified-Since", "If-Unmodified-Since",
)
_CHUNK_SIZE = 64 * 1024


def _range_matches(request, metadata):
    if "If-Range" not in request.headers:
        return True
    validator = request.if_range
    if validator.date is not None:
        return validator.date == parse_date(metadata.headers.get("Last-Modified"))
    etag, weak = unquote_etag(metadata.headers.get("ETag"))
    return (etag is not None and validator.etag == etag and not weak
            and not request.headers["If-Range"].lstrip().startswith("W/"))


def _verify_crc(result):
    client_crc = getattr(result, "client_crc", None)
    server_crc = getattr(result, "server_crc", None)
    if client_crc is not None and server_crc is not None and client_crc != server_crc:
        raise ValueError(f"OSS CRC mismatch: client={client_crc} server={server_crc}")


def _chunks(result, *, verify_crc=False):
    if not verify_crc:
        while chunk := result.read(_CHUNK_SIZE):
            yield chunk
        return
    # Hold back the final chunk until EOF CRC validation passes so a corrupt
    # stream aborts incomplete rather than silently completing a 200 response.
    pending = None
    while chunk := result.read(_CHUNK_SIZE):
        if pending is not None:
            yield pending
        pending = chunk
    _verify_crc(result)
    if pending is not None:
        yield pending


def stream_file(request, port_api, kind, hashes, *, download_name, mimetype,
                as_attachment, max_age):
    """Return the OSS response without staging a client download on disk."""
    headers = {name: request.headers[name] for name in _CONDITIONAL_HEADERS if name in request.headers}
    # The response length and range must describe the original object bytes.
    headers["Accept-Encoding"] = "identity"
    result = None
    try:
        byte_range = None
        head_only = request.method == "HEAD"
        selected_range = request.range if (not head_only and "Range" in request.headers) else None
        single_byte_range = (
            selected_range is not None
            and selected_range.units == "bytes"
            and len(selected_range.ranges) == 1
        )
        if head_only or single_byte_range:
            metadata = oss_store.open_download(port_api, kind, hashes, metadata_only=True, headers=headers)
            if head_only:
                result = metadata
            elif _range_matches(request, metadata):
                size = metadata.content_length
                if size is None:
                    return Response(status=502)
                interval = selected_range.range_for_length(size)
                if interval is None:
                    return Response(status=416, headers={"Content-Range": f"bytes */{size}"})
                start, stop = interval
                byte_range = (start, stop - 1)

        if not head_only:
            result = oss_store.open_download(port_api, kind, hashes, byte_range=byte_range, headers=headers)
        disposition = oss_store.content_disposition_value(download_name, as_attachment=as_attachment)
        response = Response(
            () if head_only else _chunks(result, verify_crc=byte_range is None), status=result.status,
            mimetype=mimetype or mimetypes.guess_type(download_name)[0] or "application/octet-stream",
        )
        if result.content_length is not None:
            response.content_length = result.content_length
        for name in ("ETag", "Last-Modified", "Content-Range"):
            if name in result.headers:
                response.headers[name] = result.headers[name]
        response.headers["Accept-Ranges"] = "bytes"
        response.headers["Content-Disposition"] = disposition or ("attachment" if as_attachment else "inline")
        response.cache_control.public = True
        response.cache_control.max_age = max_age
        response.headers["X-Accel-Buffering"] = "no"
        if not head_only:
            response.call_on_close(result.close)
        return response
    except Exception as error:
        if result is not None and hasattr(result, "close"):
            result.close()
        status = getattr(error, "status", None)
        if status in (304, 404, 412, 416):
            remote_headers = getattr(error, "headers", {}) or {}
            allowed = {name: remote_headers[name] for name in ("ETag", "Last-Modified", "Content-Range")
                       if name in remote_headers}
            resp = Response(status=status, headers=allowed)
            if status == 304:
                resp.cache_control.public = True
                resp.cache_control.max_age = max_age
            return resp
        print(f"[WARN] OSS download failed ({kind}/{hashes}): {type(error).__name__}")
        return Response(status=502)
