"""
SimulationWorld: a self-contained simulation world for mango.

Agents registered in a SimulationWorld share an
:class:`~mango.util.clock.ExternalClock` and can be stepped forward in
discrete or fixed-size time increments.

The world is a facade: agent registration and message transport are
handled by a :class:`~mango.simulation.container.SimulationContainer`
subcomponent, while the world drives the simulation loop, the
environment, and the recording infrastructure.

Typical usage::

    async def run():
        world = create_world(start_time=0.0)
        agent = world.register(MyAgent())

        async with world:
            await world.step(step_size_s=1.0)
            await world.step(step_size_s=1.0)

    asyncio.run(run())

Or for a fully automated discrete-event run::

    async def run():
        world = create_world(start_time=0.0)
        agent = world.register(MyAgent())
        async with world:
            await world.step_until(max_advance_time_s=60.0)

    asyncio.run(run())

The module-level :func:`step_simulation` and :func:`discrete_step_until`
are thin aliases for :meth:`SimulationWorld.step` and
:meth:`SimulationWorld.step_until`.
"""

import asyncio
import logging
import types
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from mango.agent.core import Agent, AgentAddress
from mango.messages.codecs import Codec
from mango.util import tracing
from mango.util.clock import ExternalClock
from mango.util.termination_detection import tasks_complete_or_sleeping

from .communication import CommunicationSimulation, SimpleCommunicationSimulation
from .container import MessageTransaction, SimulationContainer
from .environment import DefaultEnvironment, Environment, WorldObserver
from .recording import (
    AgentsRecording,
    WorldRecording,
    collect_agent_data,
    collect_data,
    position_history,
    record_agent,
    record_agent_having,
    record_position,
    record_world,
)

logger = logging.getLogger(__name__)

DISCRETE_EVENT: float = -1.0
AGENT_PREFIX: str = "agent"

__all__ = [
    "AGENT_PREFIX",
    "AgentsRecording",
    "DISCRETE_EVENT",
    "MessageTransaction",
    "SimulationContainer",
    "SimulationResult",
    "SimulationWorld",
    "WorldRecording",
    "collect_agent_data",
    "collect_data",
    "create_world",
    "discrete_step_until",
    "position_history",
    "record_agent",
    "record_agent_having",
    "record_position",
    "record_world",
    "step_simulation",
]


@dataclass
class SimulationResult:
    """Return value of :meth:`SimulationWorld.step`."""

    time_elapsed_s: float
    step_size_s: float
    messages_delivered: int


_MAX_DRAIN_TURNS = 1000


@types.coroutine
def _yield_once():
    """One event-loop turn: ``asyncio.sleep(0)`` without its call overhead."""
    yield


def _first_blocker(container, except_sources=("no_wait",)):
    """Return an awaitable for the first unsettled agent work, or ``None``.

    Unsettled means the same as in :func:`tasks_complete_or_sleeping`: a
    container or agent inbox with unprocessed messages, or a tracked task
    that is neither sleeping nor done.
    """
    if container.inbox is not None and container.inbox._unfinished_tasks:
        return container.inbox.join()
    for agent in container._agents.values():
        inbox = agent.inbox
        if inbox._unfinished_tasks:
            return inbox.join()
        scheduler = agent.scheduler
        # runs for every agent twice per step: most have no tracked task
        if not (scheduler._scheduled_tasks or scheduler._scheduled_process_tasks):
            continue
        for tasks in (scheduler._scheduled_tasks, scheduler._scheduled_process_tasks):
            for scheduled_task, _, _, src in tasks:
                if (
                    not scheduled_task._is_sleeping.done()
                    and not scheduled_task._is_done.done()
                    and src not in except_sources
                ):
                    return asyncio.wait(
                        [scheduled_task._is_sleeping, scheduled_task._is_done],
                        return_when=asyncio.FIRST_COMPLETED,
                    )
    return None


class _AgentDispatchObserver(WorldObserver):
    """Forwards global events to every agent in the world."""

    def __init__(self, world: "SimulationWorld"):
        self._world = world

    def dispatch_global_event(self, clock, event: Any) -> None:
        event_id = tracing._event_emitted(event)
        for agent in self._world.agents.values():
            if tracing._categories is None:
                # _trigger is a no-op then, but entering it costs more than the handlers
                _deliver_global_event(agent, event)
                continue
            with tracing._trigger(
                "global_event",
                "event",
                agent=agent.aid,
                clock=agent.scheduler.clock,
                cause=event_id,
                content=event,
            ):
                _deliver_global_event(agent, event)


def _deliver_global_event(agent, event: Any) -> None:
    for _cond, _handler in agent._behavior_global_event_handlers:
        if _cond(event):
            if tracing._categories is not None:
                tracing._handler_called("event", _handler)
            _handler(agent, event)
    agent.on_global_event(event)
    if hasattr(agent, "roles"):
        for role in agent.roles:
            for _cond, _handler in role._behavior_global_event_handlers:
                if _cond(event):
                    if tracing._categories is not None:
                        tracing._handler_called("event", _handler)
                    _handler(role, event)
            role.on_global_event(event)


class SimulationWorld:
    """A local, clock-driven simulation world.

    Do not instantiate directly; use :func:`create_world` instead.

    The world is a facade over a
    :class:`~mango.simulation.container.SimulationContainer` (which agents
    register against and which handles message transport), the
    :class:`~mango.simulation.environment.Environment`, and the recording
    infrastructure.  Stepping the simulation is done via :meth:`step` and
    :meth:`step_until`.
    """

    def __init__(
        self,
        clock: ExternalClock,
        communication_sim: CommunicationSimulation,
        environment: Environment | None = None,
        trace: Any = None,
        record_messages: bool = True,
        record_message_content: bool = False,
    ):
        self.environment: Environment = environment or DefaultEnvironment()
        self._container = SimulationContainer(
            clock=clock,
            communication_sim=communication_sim,
            on_agent_registered=self._install_in_environment,
            record_messages=record_messages,
            record_message_content=record_message_content,
            on_agent_deregistered=self._uninstall_from_environment,
        )

        # Recording infrastructure
        self.data_collections: dict[str, WorldRecording] = {}
        self.data_agent_collections: dict[str, AgentsRecording] = {}
        self._data_collectors: list[Callable] = []

        self._initialized: bool = False
        self._trace = tracing._TracedRun(trace, simulated=True)

        # Wire environment to agent dispatcher
        self.environment.add_observer(_AgentDispatchObserver(self))

    # ------------------------------------------------------------------
    # Container facade
    # ------------------------------------------------------------------

    @property
    def container(self) -> SimulationContainer:
        return self._container

    @property
    def clock(self) -> ExternalClock:
        return self._container.clock

    @property
    def communication_sim(self) -> CommunicationSimulation:
        return self._container.communication_sim

    @communication_sim.setter
    def communication_sim(self, value: CommunicationSimulation) -> None:
        self._container.communication_sim = value

    @property
    def addr(self) -> str:
        return self._container.addr

    @property
    def name(self) -> str:
        return self._container.name

    @property
    def codec(self) -> Codec:
        return self._container.codec

    @property
    def agents(self) -> dict[str, Agent]:
        return self._container._agents

    @property
    def running(self) -> bool:
        return self._container.running

    @running.setter
    def running(self, value: bool) -> None:
        self._container.running = value

    @property
    def ready(self) -> bool:
        return self._container.ready

    @property
    def recorded_messages(self) -> list[MessageTransaction]:
        return self._container.recorded_messages

    @recorded_messages.setter
    def recorded_messages(self, value: list[MessageTransaction]) -> None:
        self._container.recorded_messages = value

    @property
    def record_messages(self) -> bool:
        return self._container.record_messages

    @record_messages.setter
    def record_messages(self, value: bool) -> None:
        self._container.record_messages = value

    @property
    def record_message_content(self) -> bool:
        return self._container.record_message_content

    @record_message_content.setter
    def record_message_content(self, value: bool) -> None:
        self._container.record_message_content = value

    @property
    def messages_delivered_count(self) -> int:
        return self._container.messages_delivered_count

    def register(
        self, agent: Agent, suggested_aid: str | None = None, **install_kwargs
    ) -> Agent:
        """Register *agent* with the world and return it.

        :param agent: agent instance to register
        :param suggested_aid: optional preferred agent ID
        :param install_kwargs: forwarded to the environment's ``install`` hook
        :return: the registered agent (same object)
        """
        return self._container.register(
            agent, suggested_aid=suggested_aid, **install_kwargs
        )

    def deregister(self, aid: str) -> None:
        """Remove the agent *aid* from the world and from the environment.

        :meth:`~mango.Agent.shutdown` deregisters an agent as well; call this
        directly to take an agent out of the world (and its space) at once,
        e.g. from ``on_step``.
        """
        self._container.deregister(aid)

    def is_aid_available(self, aid: str) -> bool:
        return self._container.is_aid_available(aid)

    async def send_message(
        self,
        content: Any,
        receiver_addr: AgentAddress,
        sender_id: str | None = None,
        **kwargs,
    ) -> bool:
        """Send a message, applying communication simulation.

        Messages are queued with a delivery time determined by the
        communication simulation.  They are delivered during the next call
        to :meth:`step`.
        """
        return await self._container.send_message(
            content, receiver_addr=receiver_addr, sender_id=sender_id, **kwargs
        )

    async def shutdown(self) -> None:
        """Shut down all agents, and finish the trace if the world is traced."""
        try:
            await self._container.shutdown()
        finally:
            self._trace.finish()

    def __getitem__(self, key: str | int) -> Agent:
        if isinstance(key, int):
            return list(self.agents.values())[key]
        return self.agents[key]

    def _install_in_environment(self, agent: Agent, aid: str, **install_kwargs) -> None:
        install = getattr(self.environment, "install", None)
        if callable(install):
            install(agent, agent_id=aid, **install_kwargs)

    def _uninstall_from_environment(self, agent: Agent, aid: str) -> None:
        uninstall = getattr(self.environment, "uninstall", None)
        if callable(uninstall):
            uninstall(agent, agent_id=aid)

    # ------------------------------------------------------------------
    # Recording
    # ------------------------------------------------------------------

    def new_world_recording(self, key: str) -> WorldRecording:
        if key in self.data_collections:
            raise ValueError(
                f"A recording is already registered for key '{key}'; "
                "use a distinct key per recording."
            )
        recording = WorldRecording()
        self.data_collections[key] = recording
        return recording

    def new_agents_recording(self, key: str) -> AgentsRecording:
        if key in self.data_agent_collections:
            raise ValueError(
                f"A recording is already registered for key '{key}'; "
                "use a distinct key per recording."
            )
        recording = AgentsRecording()
        self.data_agent_collections[key] = recording
        return recording

    def add_data_collector(
        self, collector: Callable[["SimulationWorld"], None]
    ) -> None:
        self._data_collectors.append(collector)

    def _do_recordings(self) -> None:
        for collector in self._data_collectors:
            collector(self)

    # ------------------------------------------------------------------
    # Simulation loop
    # ------------------------------------------------------------------

    def _initialize_if_needed(self) -> None:
        if not self._initialized:
            self._trace.start()
            tracing._emit(
                "world.started",
                "run",
                self.clock,
                environment=type(self.environment).__name__,
                communication_sim=type(self._container.communication_sim).__name__,
                agents=sorted(self.agents),
            )
            self._container.on_ready()
            self.environment.initialize(list(self.agents.values()), self.clock)
            self._initialized = True
            self._do_recordings()

    async def _wait_for_agents(self) -> None:
        """Let every agent run until nothing can progress without a clock step
        or a message delivery.

        Equivalent to :func:`tasks_complete_or_sleeping`, which polls each
        task with two event-loop turns per pass (O(tasks) turns per settle
        even when idle). Here the world yields only while the loop has
        runnable callbacks, then waits on whatever tracked work is blocked
        outside the loop (real-time timers, executors). Agent callbacks run
        in the same FIFO order either way; the world acts only after settling.
        """
        ready = getattr(asyncio.get_running_loop(), "_ready", None)
        if ready is None:
            # loops without asyncio's ready queue (e.g. uvloop) use the polling settle
            await tasks_complete_or_sleeping(self._container)
            return
        container = self._container
        while True:
            # shortcut: an untracked task that never stops yielding gets
            # _MAX_DRAIN_TURNS turns per round instead of hanging the world.
            for _ in range(_MAX_DRAIN_TURNS):
                if not ready:
                    break
                await _yield_once()
            blocker = _first_blocker(container)
            if blocker is None:
                return
            await blocker

    async def step(
        self,
        step_size_s: float = DISCRETE_EVENT,
        max_advance_time_s: float = -1.0,
    ) -> SimulationResult | None:
        """Advance the simulation by *step_size_s* seconds.

        When *step_size_s* is ``DISCRETE_EVENT`` (the default), the step size
        is determined automatically as the time until the next scheduled
        event (message arrival or agent task wakeup).

        :param step_size_s: step size in seconds, or ``DISCRETE_EVENT``
        :param max_advance_time_s: abort if the determined discrete step would
            exceed this value; ``-1`` means no limit
        :return: :class:`SimulationResult`, or ``None`` if there is nothing to do

        Example::

            result = await world.step(step_size_s=1.0)
            result = await world.step()  # discrete-event
        """
        self._initialize_if_needed()

        # Allow freshly scheduled tasks (e.g. from on_ready / on_start) to reach
        # their first sleeping or done point.  This is necessary so that periodic
        # tasks register their first wakeup with the ExternalClock before we
        # determine the discrete step size.
        await self._wait_for_agents()

        actual_step = step_size_s

        if actual_step == DISCRETE_EVENT:
            actual_step = self._container._determine_next_step_size()
            if actual_step is None:
                return None
            if max_advance_time_s >= 0 and actual_step > max_advance_time_s:
                return None

        new_time = self.clock.time + actual_step

        # ---- call on_step hooks ----
        for agent in list(self.agents.values()):
            agent.on_step(self.environment, self.clock, actual_step)
            if hasattr(agent, "roles"):
                for role in agent.roles:
                    role.on_step(self.environment, self.clock, actual_step)

        # ---- step environment ----
        self.environment.step(self.clock, actual_step)

        # ---- advance clock (wakes up sleeping tasks) ----
        self.clock.set_time(new_time)

        # ---- convergence loop: process messages and tasks ----
        total_delivered = 0
        state_changed = True
        while state_changed:
            # Wait for agents to settle
            await self._wait_for_agents()

            # Deliver messages whose delivery_time has now arrived
            delivered = await self._container._deliver_messages_due(new_time)
            total_delivered += delivered
            state_changed = delivered > 0

            # Yield control so delivered messages are processed
            if state_changed:
                await asyncio.sleep(0)

        self._do_recordings()

        return SimulationResult(
            time_elapsed_s=actual_step,
            step_size_s=actual_step,
            messages_delivered=total_delivered,
        )

    async def step_until(self, max_advance_time_s: float) -> list[SimulationResult]:
        """Run a discrete-event simulation until *max_advance_time_s* has elapsed.

        The simulation stops when the world clock has advanced by
        *max_advance_time_s* from its current position, or when there are no
        more events to process.

        :param max_advance_time_s: maximum total time to simulate in seconds
        :return: list of :class:`SimulationResult` from each step

        Example::

            results = await world.step_until(max_advance_time_s=3600.0)
        """
        self._initialize_if_needed()
        start_time = self.clock.time
        max_time = start_time + max_advance_time_s
        results: list[SimulationResult] = []

        while self.clock.time < max_time:
            remaining = max_time - self.clock.time
            result = await self.step(
                step_size_s=DISCRETE_EVENT,
                max_advance_time_s=remaining,
            )
            if result is None:
                break
            results.append(result)

        return results

    async def __aenter__(self) -> "SimulationWorld":
        self._initialize_if_needed()
        # Allow all freshly scheduled tasks (e.g. from on_ready) to start and
        # reach their first sleeping/done point before the caller proceeds.
        await self._wait_for_agents()
        return self

    async def __aexit__(self, *_) -> None:
        await self.shutdown()


def create_world(
    start_time: float = 0.0,
    communication_sim: CommunicationSimulation | None = None,
    environment: Environment | None = None,
    trace: Any = None,
    record_messages: bool = True,
    record_message_content: bool = False,
) -> SimulationWorld:
    """Create a :class:`SimulationWorld`.

    :param start_time: initial simulation time in seconds (default 0)
    :param communication_sim: communication simulation to use; defaults to
        :class:`~mango.simulation.communication.SimpleCommunicationSimulation`
        with zero delay and no loss
    :param environment: environment to use; defaults to
        :class:`~mango.simulation.environment.DefaultEnvironment`
    :param trace: trace the run (see :ref:`tracing-docs`): ``True`` for the
        defaults, a path for the trace file, or a
        :class:`~mango.util.tracing.TraceConfig`. Tracing starts when the
        world starts and ends when it shuts down; then the viewer is written
        next to the trace.
    :param record_messages: keep a :class:`MessageTransaction` (sender,
        receiver, send and arrival time) for every delivered message in
        ``world.recorded_messages``. The log is never pruned, so memory grows
        with the number of messages; pass ``False`` for long or message-heavy
        runs. ``world.messages_delivered_count`` is kept either way.
    :param record_message_content: also store each message's content in its
        :class:`MessageTransaction`. Off by default because the content is the
        bulk of the log's memory; when off, ``content`` is ``None``. Has no
        effect if ``record_messages`` is ``False``.
    :return: a ready-to-use :class:`SimulationWorld`

    Example::

        world = create_world(
            start_time=0.0,
            communication_sim=SimpleCommunicationSimulation(default_delay_s=0.1),
        )

        # writes mango_trace.jsonl and the viewer mango_trace.html
        async with create_world(trace=True) as world:
            ...
    """
    clock = ExternalClock(start_time=start_time)
    sim = communication_sim or SimpleCommunicationSimulation()
    return SimulationWorld(
        clock=clock,
        communication_sim=sim,
        environment=environment,
        trace=trace,
        record_messages=record_messages,
        record_message_content=record_message_content,
    )


async def step_simulation(
    world: SimulationWorld,
    step_size_s: float = DISCRETE_EVENT,
    max_advance_time_s: float = -1.0,
) -> SimulationResult | None:
    """Alias for :meth:`SimulationWorld.step` (which is preferred)."""
    return await world.step(
        step_size_s=step_size_s, max_advance_time_s=max_advance_time_s
    )


async def discrete_step_until(
    world: SimulationWorld,
    max_advance_time_s: float,
) -> list[SimulationResult]:
    """Alias for :meth:`SimulationWorld.step_until` (which is preferred)."""
    return await world.step_until(max_advance_time_s)
