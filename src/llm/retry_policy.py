# -*- coding: utf-8 -*-
"""Transient-failure retry policy shared by every LiteLLM call site.

LiteLLM only retries a call when ``num_retries`` is passed explicitly - the
library default is ``None``, i.e. a single attempt. The Router instances built
in this project already pass ``num_retries=2``, but the direct
``litellm.completion`` fallbacks (analyzer, agent adapter, image extraction)
passed nothing, and the screening ranker pinned ``num_retries=0``. On a
transient failure (HTTP 429 rate limit, 5xx, connection reset, timeout) those
paths therefore failed the call outright instead of trying again.

Keeping the number here means every entry point retries the same way. LiteLLM
performs the backoff itself, so callers stay unaware of it.
"""

from __future__ import annotations

from typing import Any, MutableMapping

#: Extra attempts after the first failure, for transient errors only.
#: Matches ``num_retries=2`` already used by the Router setups, so Router and
#: direct calls behave identically. Set to 0 to disable retrying.
DEFAULT_LLM_TRANSIENT_RETRIES = 2


def apply_transient_retries(
    kwargs: MutableMapping[str, Any],
    *,
    default: int = DEFAULT_LLM_TRANSIENT_RETRIES,
) -> MutableMapping[str, Any]:
    """Add ``num_retries`` to LiteLLM call kwargs unless the caller set one.

    Returns the same mapping so it can be used inline::

        litellm.completion(**apply_transient_retries(kwargs))

    A caller that already decided (for example an explicit ``num_retries=0`` in
    a latency-sensitive probe) keeps its own value.
    """
    if "num_retries" not in kwargs:
        kwargs["num_retries"] = max(0, int(default))
    return kwargs
