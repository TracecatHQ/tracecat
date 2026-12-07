"""Peer group budget defaults and limits."""

from datetime import timedelta

# A message chain A -> B -> A -> ... is refused once its hop count reaches this, so
# it delivers at most this many hops minus one.
DEFAULT_PEER_MAX_HOPS = 6
# The group may deliver this many peer messages per budget window.
DEFAULT_PEER_MAX_TURNS = 30
PEER_MAX_HOPS_LIMIT = 50
PEER_MAX_TURNS_LIMIT = 1_000
# Both budgets count peer messages delivered within this rolling window, so a
# quiet group regains its budget without anyone resetting it.
PEER_BUDGET_WINDOW = timedelta(hours=1)
# Longest peer message an agent may send.
PEER_MESSAGE_MAX_LENGTH = 50_000
