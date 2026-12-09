"""What the instruction a frame stopped at says about an event (SPEC.md §5b.12).

sys.settrace reports a return, a yield and an unwind alike, as "return", and a resumption like
a fresh call, so format 2's recorder reads the frame's instruction: the one at f_lasti, stepping
back over CACHE entries. The same instruction says whether a StopIteration is the internal one
that ends a loop, a `yield from` or an await, and whether an exception came out of a call.
"""

from __future__ import annotations

import dis
import sys
from types import CodeType, FrameType

# Before 3.11 there are no CACHE entries or RESUME, and f_lasti is -1 until the first instruction.
_OLD = sys.version_info < (3, 11)
_CACHE = dis.opmap.get("CACHE", -1)
_RESUME = dis.opmap.get("RESUME", -1)
_YIELD_FROM = dis.opmap.get("YIELD_FROM", -1)


def _ops(*names: str) -> frozenset[int]:
    return frozenset(dis.opmap[name] for name in names if name in dis.opmap)


_RETURNS = _ops("RETURN_VALUE", "RETURN_CONST")
# A yield leaves f_lasti at YIELD_VALUE, or from 3.12 at the RESUME after it.
_YIELDS = _ops("YIELD_VALUE", "RESUME")
# Where the StopIteration or StopAsyncIteration that ends a loop or an await is seen.
_INTERNAL = _ops(
    "FOR_ITER", "SEND", "YIELD_FROM", "END_FOR", "END_ASYNC_FOR", "CLEANUP_THROW", "END_SEND"
)
_CALLS = _ops(
    "CALL",
    "CALL_FUNCTION",
    "CALL_FUNCTION_KW",
    "CALL_FUNCTION_EX",
    "CALL_KW",
    "CALL_METHOD",
    "PRECALL",
)


class Instructions:
    """Reads frames' instructions. Each code object's bytes are read once, and found again by
    id(code); the code object is kept, so the id isn't reused while the run is recorded."""

    def __init__(self) -> None:
        self._codes: dict[int, tuple[CodeType, bytes, int]] = {}  # (code, its bytes, first RESUME)

    def op(self, frame: FrameType) -> int:
        """The opcode frame is at, or -1 before its first instruction."""
        raw = self._read(frame.f_code)[1]
        at = frame.f_lasti
        while at > 0 and raw[at] == _CACHE:
            at -= 2
        return raw[at] if 0 <= at < len(raw) else -1

    def started(self, frame: FrameType) -> bool:
        """Whether a generator's or coroutine's frame has begun to run: on 3.11+, whether it's
        past its code's first RESUME. A throw() into a generator that never ran isn't."""
        if _OLD:
            return frame.f_lasti >= 0
        return frame.f_lasti > self._read(frame.f_code)[2]

    def left(self, frame: FrameType, resumable: bool, after_exception: bool, value: object) -> str:
        """How frame left at a sys.settrace return event: "return", "yield" or "unwind".
        resumable is for a generator's or coroutine's frame, and after_exception says that the
        frame's last event was an exception at this same instruction."""
        op = self.op(frame)
        if not resumable:
            return "return" if op in _RETURNS else "unwind"
        if after_exception and value is None:
            return "unwind"
        if op in _RETURNS:
            return "return"
        if op in _YIELDS or (_OLD and self._next(frame) == _YIELD_FROM):
            return "yield"  # 3.10 leaves a waiting `yield from` just before its YIELD_FROM
        return "unwind"

    def internal(self, frame: FrameType) -> bool:
        """Whether frame is at an instruction where a StopIteration only ends a loop or an
        await."""
        return self.op(frame) in _INTERNAL

    def at_call(self, frame: FrameType) -> bool:
        return self.op(frame) in _CALLS

    def _next(self, frame: FrameType) -> int:
        raw = self._read(frame.f_code)[1]
        at = frame.f_lasti + 2
        return raw[at] if 0 <= at < len(raw) else -1

    def _read(self, code: CodeType) -> tuple[CodeType, bytes, int]:
        known = self._codes.get(id(code))
        if known is None or known[0] is not code:
            raw = code.co_code
            first = next((at for at in range(0, len(raw), 2) if raw[at] == _RESUME), -1)
            known = self._codes[id(code)] = (code, raw, first)
        return known
