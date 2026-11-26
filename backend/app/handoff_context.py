from contextvars import ContextVar
from dataclasses import dataclass


@dataclass
class HandoffTurn:
    needs_sign_in: bool = False
    out_of_scope: bool = False


current_handoff: ContextVar[HandoffTurn | None] = ContextVar("handoff_turn", default=None)


def track_customer_status(status: int, token: str | None) -> None:
    turn = current_handoff.get()
    if turn is not None and token and status == 401:
        turn.needs_sign_in = True
