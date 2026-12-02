# -*- coding: utf-8 -*-
"""请求上下文中间件：为每个请求生成 requestId 并回写到响应头。

spec §8：每个响应含 requestId；日志使用脱敏结构化字段。
"""
from __future__ import annotations

import logging
import re
import time
import uuid

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request

logger = logging.getLogger("pathai.access")

#: 高频探活路径不记访问日志，避免淹没有效流量。
_ACCESS_LOG_SKIP_PATHS = {"/healthz"}


def generate_request_id() -> str:
    return f"req_{uuid.uuid4().hex}"


class RequestContextMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        request.state.request_id = generate_request_id()
        start = time.perf_counter()
        trace = None
        if request.method == "GET" and request.url.path == "/api/v1/field/plans":
            supplied = request.headers.get("X-Field-Trace-Id", "")
            if re.fullmatch(r"fp-[a-z0-9-]{1,48}", supplied):
                trace = supplied
                request.state.field_plan_trace = trace
                request.state.field_plan_ingress_at = start
                logger.info("field_plans_ingress trace=%s request_id=%s", trace, request.state.request_id)
        response = await call_next(request)
        duration_ms = (time.perf_counter() - start) * 1000
        if trace:
            handler_end = getattr(request.state, "field_plan_handler_end", None)
            logger.info(
                "field_plans_response_ready trace=%s request_id=%s status=%s total_ms=%.1f "
                "after_handler_ms=%s payload_bytes=%s",
                trace, request.state.request_id, response.status_code, duration_ms,
                round(duration_ms - (handler_end - start) * 1000, 1) if handler_end is not None else None,
                response.headers.get("content-length"),
            )
        if request.url.path not in _ACCESS_LOG_SKIP_PATHS:
            logger.info(
                "%s %s -> %s %.1fms request_id=%s",
                request.method, request.url.path, response.status_code, duration_ms, request.state.request_id,
                extra={
                    "request_id": request.state.request_id,
                    "method": request.method,
                    "path": request.url.path,
                    "status": response.status_code,
                    "duration_ms": round(duration_ms, 1),
                },
            )
        response.headers["X-Request-Id"] = request.state.request_id
        return response
