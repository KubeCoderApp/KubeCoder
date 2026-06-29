"""problem+json errors for the controller REST API (surface ①).

Every non-2xx is an RFC 9457 ``application/problem+json`` body with a stable ``type``
slug, matching the other KubeCoder surfaces (KubeCoderSpecs/api/README.md). Extension
members (e.g. the admission gate's three memory quantities) ride along via the
``extensions`` mapping — ``Problem`` allows extras (``extra="allow"``).
"""

from __future__ import annotations

from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse

from kubecoder_contracts import Problem, ProblemType

PROBLEM_CONTENT_TYPE = "application/problem+json"


class ProblemException(Exception):
    """Raise to return a problem+json response with the given status + slug."""

    def __init__(
        self,
        status: int,
        # A ``ProblemType`` enum member OR a plain controller-local slug string (e.g. slice 052's
        # ``name-conflict``, deliberately NOT a ``ProblemType`` member so it stays off the worker
        # Go-codegen closure — D112). ``Problem.type`` is a plain ``str``, so ``str(type_)`` covers
        # both.
        type_: ProblemType | str,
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
