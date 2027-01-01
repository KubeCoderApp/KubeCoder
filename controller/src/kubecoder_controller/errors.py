"""problem+json errors for the controller REST API (surface ①).

Every non-2xx is an RFC 9457 ``application/problem+json`` body with a stable ``type``
slug, matching the other KubeCoder surfaces (docs/api/README.md). Extension
members (e.g. the admission gate's three memory quantities) ride along via the
``extensions`` mapping — ``Problem`` allows extras (``extra="allow"``).
"""

from __future__ import annotations

import json
import logging
from typing import Any

from fastapi import Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from kubecoder_contracts import Problem, ProblemType

logger = logging.getLogger(__name__)

PROBLEM_CONTENT_TYPE = "application/problem+json"

# What an unmapped failure says on the wire. Fixed prose, never the exception's own text: an
# arbitrary ``str(exc)`` can carry on-disk paths or secret-catalog contents onto operator-facing
# surfaces, and the traceback goes to the log instead.
INTERNAL_TITLE = "the controller hit an unexpected error"
INTERNAL_DETAIL = (
    "the controller failed while handling this request; retry it, and if it keeps failing "
    "the controller log holds the traceback"
)

# What the three worker-proxy modules (sessions, projects, tunnel) refuse in. Shared rather than
# triplicated: the guards they sit behind are byte-identical in all three, and copy that drifts
# apart between them would tell the same person three different things about one environment. The
# ``type`` slugs and the statuses stay each module's own — only the human half is shared.
ENV_NOT_READY_TITLE = "the environment is not ready to take requests"
ENV_NOT_READY_DETAIL = (
    "the environment may still be coming up; give it a few seconds and try again, and if it "
    "stays this way stop the environment and start it again"
)
ENV_UNREACHABLE_TITLE = "the environment is not responding"
ENV_UNREACHABLE_DETAIL = (
    "KubeCoder could not reach the environment to run this request; try again, and if it keeps "
    "failing stop the environment and start it again"
)
ENV_REQUEST_FAILED_DETAIL = (
    "the environment reported a failure; try again, and if it keeps failing stop the environment "
    "and start it again — the controller log holds what it reported"
)

# How much of a failure's own text an operator-facing message carries. The cause is embedded
# *ahead of* the instruction that follows it ("Start it once the cause is cleared"), so no
# exception may push that instruction out of view: long enough for a sentence, short enough to stay
# one.
CAUSE_CAP = 160

# What a failure with no operator-facing words of its own contributes instead (#268).
CAUSE_UNKNOWN = "the controller hit an unexpected error, and its log holds the traceback"


def _status_message(body: Any) -> str:
    """The ``message`` of a Kubernetes ``Status`` response body, or ``""`` when the body carries
    none. A failure raised below the API server — a proxy's HTML page, a dropped connection with no
    body at all — is not a ``Status``, and neither is one whose ``message`` is absent."""
    try:
        parsed = json.loads(body)
    except (TypeError, ValueError):
        return ""
    message = parsed.get("message") if isinstance(parsed, dict) else None
    return " ".join(message.split()) if isinstance(message, str) else ""


def cause_text(exc: BaseException) -> str:
    """The failure as **one short, readable line** for an operator-facing message.

    The recorded detail becomes the env's ``status_reason`` and the reason the bot's failed alert
    gives, and the instruction the operator must act on sits *behind* this text — so it has to stay
    one readable sentence's worth, whatever was raised.

    Three classes, and only two contribute the exception's own words. A :class:`ProblemException`
    stringifies to its title (*"node node-1 is at its environment limit"*) — prose this controller
    wrote for the operator, and exactly what a start-refused message exists to embed. A
    ``kubernetes`` ``ApiException`` — what a failed pod delete raises — is reduced to the parts that
    identify the failure, **status, reason and the ``Status`` body's ``message``**: its ``__str__``
    is a transport dump (``(500)`` / ``Reason: …`` / ``HTTP response headers:
    HTTPHeaderDict({…})`` / ``HTTP response body: {…}`` — ``kubernetes/client/rest.py``), and merely
    collapsing its newlines would put a wall of HTTP headers in front of the actionable half of the
    error card. The ``message`` is the only text telling one 500 apart from another (*"etcd is
    unavailable: context deadline exceeded"*), so it rides behind the status and reason and is cut
    by the cap before they are. **Anything else is an internal fault**, whose ``str`` is an
    implementation repr naming nothing the operator can act on — a git/httpx sentence, an on-disk
    path — so it contributes no text of its own and yields :data:`CAUSE_UNKNOWN`. The two worded
    classes are capped at :data:`CAUSE_CAP`."""
    # The kubernetes client is otherwise confined to ``k8s.py``, which imports this exception type
    # at its use sites the same way.
    from kubernetes.client.rest import ApiException

    if isinstance(exc, ApiException):
        reason = " ".join(str(exc.reason).split()) if exc.reason else ""
        text = f"the Kubernetes API answered {exc.status} {reason}".strip()
        message = _status_message(exc.body)
        if message:
            text = f"{text}: {message}"
    elif isinstance(exc, ProblemException):
        text = " ".join(str(exc).split())
    else:
        return CAUSE_UNKNOWN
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


def unknown_env_problem(env_id: str, *, has_record: bool) -> ProblemException:
    """The refusal for an env whose record did not read: ``not-found`` when no record is on the
    share, and the retryable ``503 environment-unreadable`` when one is (``store.has_record``) and
    its read faulted — answering "no such env" to that invites a client to bury a live env."""
    if has_record:
        return ProblemException(
            503,
            ProblemType.environment_unreadable,
            f"environment {env_id!r} could not be read",
            detail=(
                "the environment is still there but the controller could not read its "
                "record; try again — the controller log holds the fault"
            ),
        )
    return ProblemException(404, ProblemType.not_found, f"environment {env_id!r} not found")


def unknown_node_problem() -> ProblemException:
    """The refusal of whatever needs the controller's own node (``Settings.node_name``) on a
    controller that was not told it: the gate, ``/capacity`` and composition."""
    return ProblemException(500, ProblemType.internal, "controller node name is not configured")


async def problem_exception_handler(_request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, ProblemException)
    return JSONResponse(
        status_code=exc.problem.status,
        content=exc.problem.model_dump(by_alias=True, exclude_none=True),
        media_type=PROBLEM_CONTENT_TYPE,
    )


async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """Render an exception no other handler maps as a ``500 internal`` problem+json.

    Without this, such a failure reaches Starlette's default handler and leaves as *plain text*
    ``Internal Server Error`` with no ``type`` slug, which every client's problem+json decode path
    fails on.

    Registering a handler for ``Exception`` puts it on ``ServerErrorMiddleware``, which sends this
    response and then **re-raises**: a ``TestClient`` therefore needs
    ``raise_server_exceptions=False`` to read the body. The re-raise is also why the traceback is
    logged here rather than left to the server — uvicorn's own record does not carry the request
    that produced it."""
    logger.exception("unhandled exception on %s %s", request.method, request.url.path, exc_info=exc)
    return await problem_exception_handler(
        request,
        ProblemException(500, ProblemType.internal, INTERNAL_TITLE, detail=INTERNAL_DETAIL),
    )


async def request_validation_exception_handler(request: Request, exc: Exception) -> JSONResponse:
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
