"""Durable waits for work an executor answered busy.

Workflow code only: deterministic and Temporal-sandbox safe.

One ``RunAdmission`` serves one run and one resource. After a not-admitted answer the
run is *blocked*: one dispatch holds the probe token and waits on a durable
timer before dispatching again; the run's other dispatches wait for the token
instead of probing on their own timers. A probe that gets in hands the token to
the next waiter, which probes at once. A probe that is still busy restarts the
timer with a longer backoff. Because not admitting is the activity's result, the
workflow can't see admission directly: a probe carries ``ack_admission`` and the
executor signals the run when it admits it, so the token passes on then rather
than when the action finishes. A lost signal costs only time: the token also
passes on when the probe completes. When nobody is waiting, the run is unblocked.

With ``wake_enabled``, a not-admitted dispatch also queues the run at the org's
limit, once per run, and an executor that frees units signals the oldest queued
run. The wake ends the token holder's backoff early so it probes now. A wake that
lands while a dispatch is still in flight is kept for the backoff that follows;
the timer stays as the fallback for a lost wake.

There is no wait limit: accepted work never fails for capacity. Only the run's
own timeout or a cancellation ends a wait.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any, Final

from temporalio import workflow

from tracecat.admission.types import ConcurrencyResource, parse_not_admitted
from tracecat.dsl.workflow_logging import WorkflowRuntimeLogger
from tracecat.temporal.patches import WorkflowPatch

BACKOFF_BASE_SECONDS: Final = 2.0
BACKOFF_MAX_SECONDS: Final = 60.0
QUEUED_FALLBACK_SECONDS: Final = 60.0
"""Fallback timer ceiling for a run queued at the org's limit for a wake."""
LONG_WAIT_SECONDS: Final = 15 * 60.0
"""A dispatch that has waited this long logs ``concurrency.long_wait`` once."""


class _BackoffEnd(StrEnum):
    """What ended a probe's backoff wait."""

    TIMER = "timer"
    WAKE = "wake"
    INTERRUPT = "interrupt"


class _ProbeTrigger(StrEnum):
    """Why a probe was dispatched."""

    TIMER = "timer"
    WAKE = "wake"
    INTERRUPT = "interrupt"
    HANDOFF = "handoff"


type Dispatch = Callable[[int, str | None], Awaitable[Any]]
"""Dispatches one activity, given the user's remaining attempts (0 = unlimited) and,
for a probe that wants an admission signal, the activity ID to use."""


def remaining_attempts_after_busy(remaining: int, busy_attempt: int) -> int:
    """User attempts left after an activity came back busy on ``busy_attempt``.

    Attempts before the busy one executed and count; the busy one executed
    nothing and doesn't.
    """
    if remaining == 0:
        return 0
    return max(1, remaining - (busy_attempt - 1))


class RunAdmission:
    """Per-run wait state for one resource."""

    def __init__(
        self,
        *,
        resource: ConcurrencyResource,
        logger: WorkflowRuntimeLogger,
        acks_enabled: bool = False,
        wake_enabled: bool = False,
    ) -> None:
        self.resource = resource
        self.acks_enabled = acks_enabled
        """Whether probes ask for an admission signal (off for pre-patch histories)."""
        self.wake_enabled = wake_enabled
        """Whether a wake can end a backoff early (off for pre-patch histories)."""
        self._logger = logger
        self._in_flight_probes: set[str] = set()
        self._acked: set[str] = set()
        self._blocked = False
        self._token_held = False
        self._token_generation = 0
        self._waiters = 0
        self._needs_timer = False
        self._backoff_step = 0
        self._active = 0
        """Dispatches in ``execute``, admitted or not."""
        self._woken = False
        self._run_queued = False
        """Whether this run is believed to be queued at the org's limit."""
        self._progress_count = 0
        """Probe admissions recorded on this run (observability only)."""
        self._queued_fallback_enabled: bool | None = None
        """Lazily evaluated on the first queued refusal so under-limit runs record nothing."""

    def _use_queued_fallback(self) -> bool:
        if self._queued_fallback_enabled is None:
            self._queued_fallback_enabled = workflow.patched(
                WorkflowPatch.ADMISSION_QUEUED_FALLBACK
            )
        return self._queued_fallback_enabled

    def _next_backoff(self, *, queued: bool = False) -> timedelta:
        if queued:
            capped = QUEUED_FALLBACK_SECONDS
        else:
            exponential = BACKOFF_BASE_SECONDS * (2 ** min(self._backoff_step, 10))
            capped = min(exponential, BACKOFF_MAX_SECONDS)
        return timedelta(seconds=capped * workflow.random().uniform(0.8, 1.0))

    async def _take_token(self) -> int | None:
        """Wait until this dispatch holds the probe token or the run unblocks.

        Returns:
            The token's generation if it was taken, ``None`` if the run unblocked.
        """
        self._waiters += 1
        try:
            # Several waiters can wake in one pass; re-check after each wake.
            while self._blocked and self._token_held:
                await workflow.wait_condition(
                    lambda: not self._blocked or not self._token_held
                )
        finally:
            self._waiters -= 1
        if not self._blocked:
            return None
        self._token_held = True
        self._token_generation += 1
        return self._token_generation

    def _release_token(self, generation: int) -> None:
        """Release the token only if this holder still has it (not after a hand-off)."""
        if self._token_held and self._token_generation == generation:
            self._token_held = False

    def _on_progress(self) -> None:
        """An attempt was admitted: the next waiter probes without a timer."""
        # Keeps any wake: another dispatch may still be about to come back busy.
        self._needs_timer = False
        self._backoff_step = 0
        self._run_queued = False
        self._progress_count += 1
        if self._waiters == 0:
            self._blocked = False

    def _on_busy(self, *, queued: bool = False) -> None:
        """An attempt came back busy: the next probe waits on a timer."""
        if not self._blocked:
            self._blocked = True
            self._backoff_step = 0
        if queued:
            self._run_queued = True
        self._needs_timer = True

    async def _wait_backoff(
        self, delay: timedelta, interrupt: Callable[[], bool] | None
    ) -> _BackoffEnd:
        """Wait out a backoff on a durable timer, until ``interrupt`` is true, or,
        with ``wake_enabled``, until a wake.

        Returns:
            What ended the backoff wait.
        """
        if not self.wake_enabled:
            if interrupt is None:
                await workflow.sleep(delay)
                return _BackoffEnd.TIMER
            try:
                await workflow.wait_condition(interrupt, timeout=delay)
            except TimeoutError:
                return _BackoffEnd.TIMER
            return _BackoffEnd.INTERRUPT

        if self._woken:
            # Woken while the busy dispatch was in flight: probe without a timer.
            self._woken = False
            self._run_queued = False
            return _BackoffEnd.WAKE
        interrupted = False

        def done() -> bool:
            nonlocal interrupted
            if interrupt is not None and interrupt():
                interrupted = True
            return interrupted or self._woken

        try:
            await workflow.wait_condition(done, timeout=delay)
        except TimeoutError:
            pass
        # A wake in the same activation as the timer is spent on this one probe.
        woken = self._woken
        if woken:
            self._woken = False
            self._run_queued = False
        if interrupted:
            return _BackoffEnd.INTERRUPT
        if woken:
            return _BackoffEnd.WAKE
        return _BackoffEnd.TIMER

    def wake(self) -> None:
        """A release at the org freed units: the waiting probe should go now.

        Kept while any dispatch of the run is in ``execute`` (in flight or
        waiting), so a wake that beats the busy result still cuts the backoff
        that follows. Ignored when no dispatch is in ``execute``. A wake kept for
        a dispatch that is then admitted costs at most one extra probe later.
        """
        if self._active > 0:
            self._woken = True

    def acknowledge(self, activity_id: str) -> None:
        """Record an executor's admission signal for a probe still in flight."""
        if activity_id in self._in_flight_probes:
            self._acked.add(activity_id)

    async def _probe(
        self, dispatch: Dispatch, remaining: int, generation: int
    ) -> tuple[Any, bool]:
        """Dispatch while holding the token; hand it on once the probe is admitted.

        Returns:
            The result, and whether the probe's admission was already recorded
            (an admission signal arrived before the result).
        """
        if not self.acks_enabled:
            probe_id = None
            pending = asyncio.ensure_future(dispatch(remaining, None))
        else:
            probe_id = f"admission-probe-{workflow.uuid4()}"
            self._in_flight_probes.add(probe_id)
            pending = asyncio.ensure_future(dispatch(remaining, probe_id))
        acked = False
        try:
            if probe_id is not None:
                await workflow.wait_condition(
                    lambda: pending.done() or probe_id in self._acked
                )
                acked = probe_id in self._acked and not pending.done()
                if acked:
                    # Admitted and running: let the next waiter probe now.
                    self._on_progress()
                    self._release_token(generation)
            return await pending, acked
        except Exception:
            # Busy is a result, never an error: a failed probe was admitted.
            if not acked:
                self._on_progress()
            raise
        except BaseException:
            pending.cancel()
            raise
        finally:
            if probe_id is not None:
                self._in_flight_probes.discard(probe_id)
                self._acked.discard(probe_id)

    async def execute(
        self,
        dispatch: Dispatch,
        *,
        max_attempts: int,
        interrupt: Callable[[], bool] | None = None,
    ) -> Any:
        """Dispatch until an attempt is admitted; return its result.

        Only probes change the run's shared wait state, and each probe records
        its admission once. A dispatch sent before the run was blocked never
        unblocks it: its completion says nothing about newer not-admitted answers.

        Args:
            dispatch: Starts the activity with the remaining user attempts.
            max_attempts: The user's attempt budget (0 = unlimited).
            interrupt: Ends a backoff early when it returns true, so the next
                probe dispatches at once (for example on a user cancel, which
                the dispatch then handles). It ends one backoff per call; later
                backoffs are plain timers, so a dispatch that ignores it can't
                spin. ``None`` keeps a plain timer.

        Returns:
            The first result that isn't a not-admitted answer.

        Raises:
            Whatever ``dispatch`` raises for an admitted attempt.
        """
        self._active += 1
        try:
            return await self._execute(
                dispatch, max_attempts=max_attempts, interrupt=interrupt
            )
        finally:
            self._active -= 1
            if self._active == 0:
                self._woken = False

    async def _execute(
        self,
        dispatch: Dispatch,
        *,
        max_attempts: int,
        interrupt: Callable[[], bool] | None,
    ) -> Any:
        remaining = max_attempts
        waited_since: datetime | None = None
        bounces = 0
        timer_probes = 0
        wake_probes = 0
        wake_refusals = 0
        branch_queued = False
        long_wait_logged = False
        interrupted = False

        while True:
            token: int | None = None
            probe_trigger: _ProbeTrigger | None = None
            if self._blocked:
                waited_since = waited_since or workflow.now()
                token = await self._take_token()
            # True when this result must not change the shared wait state.
            progress_recorded = True
            progress_before = self._progress_count
            try:
                if token is not None:
                    if self._needs_timer:
                        # Only a branch whose own refusal was queued uses the
                        # slow fallback, and only while the run is still queued.
                        # An unqueued sibling (for_each, overload) keeps its ramp.
                        use_queued_fallback = branch_queued and self._run_queued
                        delay = self._next_backoff(queued=use_queued_fallback)
                        if not use_queued_fallback:
                            self._backoff_step += 1
                        ended = await self._wait_backoff(
                            delay, None if interrupted else interrupt
                        )
                        match ended:
                            case _BackoffEnd.TIMER:
                                probe_trigger = _ProbeTrigger.TIMER
                                timer_probes += 1
                            case _BackoffEnd.WAKE:
                                probe_trigger = _ProbeTrigger.WAKE
                                wake_probes += 1
                            case _BackoffEnd.INTERRUPT:
                                probe_trigger = _ProbeTrigger.INTERRUPT
                                interrupted = True
                    else:
                        probe_trigger = _ProbeTrigger.HANDOFF
                    result, progress_recorded = await self._probe(
                        dispatch, remaining, token
                    )
                else:
                    result = await dispatch(remaining, None)
            finally:
                if token is not None:
                    self._release_token(token)
            not_admitted = parse_not_admitted(result)
            if not_admitted is None:
                if not progress_recorded:
                    self._on_progress()
                if waited_since is not None:
                    self._logger.info(
                        "concurrency.admitted_after_wait",
                        resource=self.resource.value,
                        wait_seconds=(workflow.now() - waited_since).total_seconds(),
                        bounces=bounces,
                        timer_probes=timer_probes,
                        wake_probes=wake_probes,
                        wake_refusals=wake_refusals,
                        queued=branch_queued,
                        admitted_by=(
                            probe_trigger.value
                            if probe_trigger is not None
                            else "unblocked"
                        ),
                    )
                return result

            queued = (
                self.wake_enabled
                and not_admitted.queued
                and self._use_queued_fallback()
            )
            branch_queued = queued
            self._on_busy(queued=queued)
            bounces += 1
            if probe_trigger is _ProbeTrigger.WAKE:
                wake_refusals += 1
            remaining = remaining_attempts_after_busy(remaining, not_admitted.attempt)
            waited_since = waited_since or workflow.now()
            waited = (workflow.now() - waited_since).total_seconds()
            if token is not None and probe_trigger is not None:
                self._logger.info(
                    "concurrency.probe_refused",
                    resource=self.resource.value,
                    trigger=probe_trigger.value,
                    queued=queued,
                    reason=not_admitted.reason,
                    wait_seconds=waited,
                    bounces=bounces,
                )
            elif token is None and queued and self._progress_count != progress_before:
                self._logger.info(
                    "concurrency.stale_queued_refusal_candidate",
                    resource=self.resource.value,
                    reason=not_admitted.reason,
                    bounces=bounces,
                )
            if not long_wait_logged and waited >= LONG_WAIT_SECONDS:
                long_wait_logged = True
                self._logger.warning(
                    "concurrency.long_wait",
                    resource=self.resource.value,
                    in_use=not_admitted.in_use,
                    limit=not_admitted.limit,
                    reason=not_admitted.reason,
                    wait_seconds=waited,
                    bounces=bounces,
                )
