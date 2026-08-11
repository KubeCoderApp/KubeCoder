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

# How much of a failure's own text an operator-facing message carries. The cause is embedded
# *ahead of* the instruction that follows it ("Start it once the cause is cleared"), so no
# exception may push that instruction out of view: long enough for a sentence, short enough to stay
# one.
CAUSE_CAP = 160


def cause_text(exc: BaseException) -> str:
    """The failure as **one short, readable line** for an operator-facing message.

    The recorded detail becomes the env's ``status_reason`` and the body of the bot's error card,
    and the instruction the operator must act on sits *behind* this text — so it has to stay one
    readable sentence's worth, whatever was raised.

    A :class:`ProblemException` already is one: it stringifies to its title (*"node srvk8s4 is at
    its environment limit"*). A ``kubernetes`` ``ApiException`` — what a failed pod delete raises —
    is **not**: its ``__str__`` is a transport dump (``(500)`` / ``Reason: …`` / ``HTTP response
    headers: HTTPHeaderDict({…})`` / ``HTTP response body: {…}`` — ``kubernetes/client/rest.py``),
    and merely collapsing its newlines would put a wall of HTTP headers in front of the actionable
    half of the error card. It is therefore reduced to the two parts that identify the failure —
    **status and reason** — and everything else is collapsed to one line. Both are then capped at
    :data:`CAUSE_CAP`."""
    # The kubernetes client is otherwise confined to ``k8s.py``, which imports this exception type
    # at its use sites the same way.
    from kubernetes.client.rest import ApiException

    if isinstance(exc, ApiException):
        reason = " ".join(str(exc.reason).split()) if exc.reason else ""
        text = f"the Kubernetes API answered {exc.status} {reason}".strip()
    else:
        text = " ".join(str(exc).split())
    if len(text) > CAUSE_CAP:
        text = text[:CAUSE_CAP].rstrip() + "…"
    return text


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
