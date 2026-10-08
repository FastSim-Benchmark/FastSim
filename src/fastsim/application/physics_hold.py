"""Scoped hold grant. Only admitted chunks owned by this plugin may run."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from uuid import uuid4

from fastsim.api.physics_hold import PHYSICS_HOLD_SERVICE_ID, PhysicsHold


class PhysicsHoldGrant:
    service_id = PHYSICS_HOLD_SERVICE_ID

    def __init__(self, runtime, token, control, channels=()):
        self.runtime = runtime
        self.token = token
        self.control = control
        self.channels = frozenset(channels)
        self.holds = {}

    def _value(self, key, snapshot):
        return PhysicsHold(key, snapshot.run_id, snapshot.generation, snapshot.tick, snapshot.sim_time_seconds)

    async def _wait(self, ticket):
        # Runtime remains responsive even while physics is held.
        return await asyncio.to_thread(ticket.result, 5.0)

    async def acquire(self, channels=()):
        self.token.require_active(self.service_id)
        key = uuid4().hex
        # Retain ownership before awaiting: revocation/cancellation must not leak
        # an acquisition that completes after its caller is cancelled.
        generation = self.runtime.snapshot.generation
        self.holds[key] = generation
        requested = frozenset(channels)
        if not requested <= self.channels:
            self.holds.pop(key, None)
            raise ValueError("physics hold observation demand exceeds authorized channels")

        def ready():
            snapshot = self.runtime.observations.latest_snapshot()
            return all(
                name in snapshot.values
                and snapshot.values[name].value is not None
                and snapshot.values[name].freshness.value == "fresh"
                for name in requested
            )

        ticket = self.runtime.request_physics_hold(key, ready if requested else None, generation=generation)
        try:
            await self._wait(ticket)
            deadline = asyncio.get_running_loop().time() + 30
            while True:
                snapshot = await self._wait(self.runtime.request_hold_snapshot(key, generation))
                if snapshot is not None:
                    return self._value(key, snapshot)
                if asyncio.get_running_loop().time() >= deadline:
                    raise TimeoutError("physics hold could not find a complete observation boundary")
                await asyncio.sleep(0.005)
        except BaseException:
            with suppress(Exception):
                await self._wait(self.runtime.request_hold_abort(key, generation))
            self.holds.pop(key, None)
            raise

    def _check(self, hold):
        self.token.require_active(self.service_id)
        if not isinstance(hold, PhysicsHold) or self.holds.get(hold.token) != hold.generation:
            raise ValueError("physics hold is not owned by this plugin")
        if hold.run_id != self.runtime.snapshot.run_id:
            raise ValueError("physics hold belongs to another Run")

    async def snapshot(self, hold):
        self._check(hold)
        snapshot = await self._wait(self.runtime.request_hold_snapshot(hold.token, hold.generation))
        if snapshot is None:
            raise ValueError("physics hold is executing an admitted chunk")
        return self._value(hold.token, snapshot)

    async def execute(self, hold, session_id, chunk_id):
        self._check(hold)
        sessions = tuple(self.control._sessions)
        submission = next(
            (session._executions.get(chunk_id) for session in sessions if session.session_id == session_id), None
        )
        if submission is None:
            raise ValueError("physics hold cannot execute another plugin's chunk")
        admission = submission.wait_admitted(0)
        if admission.generation != hold.generation:
            raise ValueError("physics hold and chunk generations differ")
        return self._value(
            hold.token,
            await self._wait(
                self.runtime.request_hold_execution(hold.token, hold.generation, lambda: submission.execution.done)
            ),
        )

    async def abort(self, hold):
        if self.holds.get(hold.token) != hold.generation:
            return
        try:
            await self._wait(self.runtime.request_hold_abort(hold.token, hold.generation))
        finally:
            self.holds.pop(hold.token, None)

    async def _revoke(self, deadline):
        for key, generation in tuple(self.holds.items()):
            with suppress(Exception):
                await self._wait(self.runtime.request_hold_abort(key, generation))
        self.holds.clear()
