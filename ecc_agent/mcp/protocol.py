"""JSON-RPC 2.0 over newline-delimited or Content-Length framed stdio."""

import json
import math
from collections.abc import Callable
from typing import Any, BinaryIO

from ecc_agent.policy import MAX_TOOL_BYTES, json_text, wire_request_id


class RpcError(ValueError):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


def _error(code: int, message: str, request_id: object = None) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def _dispatch(request: Any, dispatch: Callable[[str, dict[str, Any]], object]):
    if not isinstance(request, dict):
        return _error(-32600, "Invalid Request")
    request_id = request.get("id")
    if (
        request.get("jsonrpc") != "2.0"
        or not isinstance(request.get("method"), str)
        or (isinstance(request_id, float) and not math.isfinite(request_id))
        or (request_id is not None and type(request_id) not in (str, int, float))
    ):
        return _error(-32600, "Invalid Request")

    # Leave room to echo the ID and encode a receipt or error.
    if (
        request["method"] == "tools/call"
        and len(json_text(request_id).encode("utf-8", errors="replace")) > MAX_TOOL_BYTES - 1024
    ):
        return _error(-32600, "Request ID exceeds the tool response budget")
    token = wire_request_id.set(request_id)
    notification = "id" not in request
    try:
        params = request.get("params", {})
        if not isinstance(params, dict):
            raise RpcError(-32602, "Invalid params")
        response = {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": dispatch(request["method"], params),
        }
    except RpcError as exc:
        response = _error(exc.code, str(exc), request_id)
    except Exception:
        response = _error(-32603, "Internal error", request_id)
    finally:
        wire_request_id.reset(token)
    return None if notification else response


def _read_frame(source: BinaryIO, first: bytes) -> bytes:
    headers = [first]
    while line := source.readline():
        if not line.strip():
            break
        headers.append(line)
    lengths = [
        value.strip()
        for header in headers
        for name, _, value in (header.partition(b":"),)
        if name.lower() == b"content-length"
    ]
    if len(lengths) != 1 or not lengths[0].isdigit():
        raise ValueError("Invalid Content-Length")
    length = int(lengths[0])
    payload = source.read(length)
    if len(payload) != length:
        raise ValueError("Incomplete frame")
    return payload


def _reject_constant(value: str):
    raise ValueError(f"Invalid JSON constant: {value}")


def serve(
    source: BinaryIO,
    sink: BinaryIO,
    dispatch: Callable[[str, dict[str, Any]], object],
) -> None:
    while first := source.readline():
        if not first.strip():
            continue
        framed = first.lower().startswith((b"content-length:", b"content-type:"))
        try:
            payload = _read_frame(source, first) if framed else first
            request = json.loads(payload.decode("utf-8"), parse_constant=_reject_constant)
        except (ValueError, OverflowError, RecursionError):
            response = _error(-32700, "Parse error")
        else:
            if isinstance(request, list) and request:
                response = [
                    result for item in request if (result := _dispatch(item, dispatch)) is not None
                ] or None
            else:
                response = _dispatch(request, dispatch)
        if response is not None:
            try:
                encoded = json_text(response).encode("utf-8")
            except (ValueError, UnicodeError, RecursionError):
                encoded = json_text(_error(-32603, "Internal error")).encode("utf-8")
            if framed:
                sink.write(f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii"))
            sink.write(encoded if framed else encoded + b"\n")
            sink.flush()
