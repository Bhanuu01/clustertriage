"""The incident lifecycle as an explicit state machine."""

from __future__ import annotations

from enum import StrEnum


class State(StrEnum):
    RECEIVED = "RECEIVED"
    PLANNING = "PLANNING"
    INVESTIGATING = "INVESTIGATING"
    SYNTHESIZING = "SYNTHESIZING"
    VERIFYING = "VERIFYING"
    PROPOSING = "PROPOSING"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    EXECUTING = "EXECUTING"
    CLOSED = "CLOSED"
    ESCALATED = "ESCALATED"


TRANSITIONS: dict[State, frozenset[State]] = {
    State.RECEIVED: frozenset({State.PLANNING, State.ESCALATED}),
    State.PLANNING: frozenset({State.INVESTIGATING, State.ESCALATED}),
    State.INVESTIGATING: frozenset({State.SYNTHESIZING, State.ESCALATED}),
    State.SYNTHESIZING: frozenset({State.VERIFYING, State.ESCALATED}),
    State.VERIFYING: frozenset({State.INVESTIGATING, State.PROPOSING, State.ESCALATED}),
    State.PROPOSING: frozenset({State.AWAITING_APPROVAL, State.ESCALATED}),
    State.AWAITING_APPROVAL: frozenset({State.EXECUTING, State.CLOSED, State.ESCALATED}),
    State.EXECUTING: frozenset({State.AWAITING_APPROVAL, State.CLOSED, State.ESCALATED}),
    State.CLOSED: frozenset(),
    # A human can still close an escalated incident once they have resolved it.
    State.ESCALATED: frozenset({State.CLOSED}),
}

# States a worker drives on its own. In every other state the incident waits for a human.
WORKER_STATES = frozenset(
    {
        State.RECEIVED,
        State.PLANNING,
        State.INVESTIGATING,
        State.SYNTHESIZING,
        State.VERIFYING,
        State.PROPOSING,
    }
)


class IllegalTransition(RuntimeError):
    pass


def check_transition(current: State, target: State) -> None:
    if target not in TRANSITIONS[current]:
        raise IllegalTransition(f"{current} -> {target}")


OPEN_ACTIONS = frozenset({"proposed", "approved", "executing"})


def after_actions(statuses: set[str]) -> State | None:
    """Where an incident goes once every action is decided, or None while some are still open.

    A failed action needs a person, so it escalates; anything else (executed, rejected, rolled back)
    closes the incident. The API and the executor both use this, so they cannot disagree."""
    if statuses & OPEN_ACTIONS:
        return None
    return State.ESCALATED if "failed" in statuses else State.CLOSED
