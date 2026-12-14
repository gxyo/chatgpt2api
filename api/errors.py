from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from services.protocol.error_response import anthropic_error_response, openai_error_response

# 只有图片接口的校验失败进业务日志：这两条路径的请求体小、失败常见，
# 客户端传错 n/prompt 时日志里能直接看到是哪个 key 在重试。
_IMAGE_LOG_PATHS = frozenset({"/v1/images/generations", "/v1/images/edits"})


def _validation_error_text(exc: RequestValidationError) -> str:
    parts: list[str] = []
    for error in exc.errors():
        loc = ".".join(str(part) for part in (error.get("loc") or ()))
        msg = str(error.get("msg") or "")
        parts.append(f"{loc}: {msg}" if loc else msg)
    return "; ".join(part for part in parts if part) or "invalid request"


def _write_validation_log(
        identity: dict[str, object],
        path: str,
        model: str,
        prompt: str,
        error_text: str,
) -> None:
    from fastapi import HTTPException

    from services.log_service import LoggedCall

    summary = "文生图" if path.endswith("/generations") else "图生图"
    call = LoggedCall(identity, path, model, summary, request_text=prompt)
    call.log_failure(HTTPException(status_code=422, detail={"error": error_text}), error=error_text)


async def _log_validation_error(request: Request, exc: RequestValidationError) -> None:
    """请求校验失败也落一条调用日志（仅图片接口、且 key 有效时）。

    FastAPI 在进路由之前就返回 422，正常的 LoggedCall 不会创建；这里补一条，
    避免客户端看到报错、日志页却完全查不到。未授权请求不记，防止刷日志。
    """
    path = request.url.path
    if path not in _IMAGE_LOG_PATHS:
        return
    try:
        from api.support import require_identity

        identity = require_identity(request.headers.get("authorization"))
    except Exception:
        return
    body = exc.body if isinstance(exc.body, dict) else {}
    try:
        await run_in_threadpool(
            _write_validation_log,
            identity,
            path,
            str(body.get("model") or ""),
            str(body.get("prompt") or ""),
            _validation_error_text(exc),
        )
    except Exception:
        pass


def _is_openai_compatible_path(path: str) -> bool:
    return path == "/v1" or path.startswith("/v1/")


def _is_anthropic_messages_path(path: str) -> bool:
    return path == "/v1/messages"


def _compatible_error_response(
    request: Request,
    detail: object,
    status_code: int,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    if _is_anthropic_messages_path(request.url.path):
        return anthropic_error_response(detail, status_code, headers=headers)
    return openai_error_response(detail, status_code, headers=headers)


def install_exception_handlers(app: FastAPI) -> None:
    @app.exception_handler(StarletteHTTPException)
    async def http_exception_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        if _is_openai_compatible_path(request.url.path):
            return _compatible_error_response(request, exc.detail, exc.status_code, exc.headers)
        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": jsonable_encoder(exc.detail)},
            headers=exc.headers,
        )

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
        await _log_validation_error(request, exc)
        if _is_openai_compatible_path(request.url.path):
            return _compatible_error_response(request, exc.errors(), 422)
        return JSONResponse(status_code=422, content={"detail": jsonable_encoder(exc.errors())})
