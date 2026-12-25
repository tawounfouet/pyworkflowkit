"""Detection of async handlers called by synchronous executors, V1 and V2."""

from __future__ import annotations

from inspect import isasyncgen, isawaitable, iscoroutine

ASYNC_HANDLER_ERROR_CODE = "PWK-ASYNC-HANDLER-UNSUPPORTED"
ASYNC_HANDLER_SUMMARY = (
    "handler returned an awaitable that this executor cannot run; "
    "use AsyncExecutor for async def handlers"
)


def discard_async_result(raw: object) -> bool:
    """Tell whether a synchronous call returned un-awaited async work, and close it.

    ``async def`` handlers only build a coroutine when called: reporting it as an output
    would mark a task that never ran as successful.
    """

    if isawaitable(raw):
        close = getattr(raw, "close", None)
        if iscoroutine(raw) and callable(close):
            close()
        return True
    return isasyncgen(raw)


__all__ = ["ASYNC_HANDLER_ERROR_CODE", "ASYNC_HANDLER_SUMMARY", "discard_async_result"]
