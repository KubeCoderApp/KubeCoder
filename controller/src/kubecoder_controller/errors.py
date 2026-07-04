"""problem+json errors for the controller REST API (surface ①).

Every non-2xx is an RFC 9457 ``application/problem+json`` body with a stable ``type``
slug, matching the other KubeCoder surfaces (KubeCoderSpecs/api/README.md). Extension
members (e.g. the admission gate's three memory quantities) ride along via the
``extensions`` mapping — ``Problem`` allows extras (``extra="allow"``).
"""

from __future__ import annotations

from typing import Any

from fastapi import Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from kubecoder_contracts import Problem, ProblemType

PROBLEM_CONTENT_TYPE = "application/problem+json"


class ProblemException(Exception):
    """Raise to return a problem+json response with the given status + slug."""

    def __init__(
        self,
        status: int,
        # Always a ``ProblemType`` enum member — every slug the controller raises is a canonical
        # member of the shared contract (``name-conflict`` and ``github-unreachable`` included), so
        # the slug is never stringly-typed. ``Problem.type`` is a plain ``str``; ``str(type_)`` is
        # the member's slug value.
        type_: ProblemType,
        title: str,
        detail: str | None = None,
        extensions: dict[str, Any] | None = None,
    ) -> None:
        self.problem = Problem(
            type=str(type_),
            title=title,
            status=status,
            detail=detail,
            **(extensions or {}),
        )
        super().__init__(title)


async def problem_exception_handler(_request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, ProblemException)
    return JSONResponse(
        status_code=exc.problem.status,
        content=exc.problem.model_dump(by_alias=True, exclude_none=True),
        media_type=PROBLEM_CONTENT_TYPE,
    )


async def request_validation_exception_handler(
    request: Request, exc: Exception
) -> JSONResponse:
    """Render a pydantic ``RequestValidationError`` (body OR query/path) as problem+json instead of
    FastAPI's default ``{"detail": [...]}`` / ``application/json``. The pydantic error list is
    projected to ``[{loc, msg, type}]`` (mirroring ``manifest_reader``) and carried as a top-level
    ``errors`` problem extension; ``input``/``ctx``/``url`` are deliberately dropped so a validation
    failure never reflects the caller's raw payload back on the wire. Delegating to
    :func:`problem_exception_handler` keeps the body byte-shaped like every other problem+json."""
    assert isinstance(exc, RequestValidationError)
    # ``jsonable_encoder`` makes the projection JSON-safe — a ``loc`` tuple can hold ints (list
    # indices), and ``msg`` can be a non-str pydantic value.
    projected = jsonable_encoder(
        [{"loc": list(e["loc"]), "msg": e["msg"], "type": e["type"]} for e in exc.errors()]
    )
    problem = ProblemException(
        422,
        ProblemType.validation_error,
        "request validation failed",
        extensions={"errors": projected},
    )
    return await problem_exception_handler(request, problem)
