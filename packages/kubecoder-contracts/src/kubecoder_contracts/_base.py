"""Shared pydantic base for KubeCoder wire models.

The JSON surfaces are camelCase (`envId`, `loadBalancerIP`, …); the Python fields
are snake_case. `CamelModel` bridges the two: fields are declared snake_case, parsed
from either form (`populate_by_name`), and serialised camelCase (`by_alias`). FastAPI
serialises response models `by_alias` by default, so the wire stays camelCase.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict
from pydantic.alias_generators import to_camel


class CamelModel(BaseModel):
    """Base for wire models: snake_case fields ↔ camelCase JSON, strict on input."""

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        extra="forbid",
    )
