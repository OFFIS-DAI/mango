"""
SimulationContainer: the container implementation backing
:class:`~mango.simulation.world.SimulationWorld`.

Implements the mango container contract for a clock-driven simulation:
``send_message`` queues messages with a delivery time computed by the
communication simulation; the world delivers them while stepping.
"""

import heapq
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from ..agent.core import Agent, AgentAddress
from ..container.core import Container
from ..messages.codecs import JSON
from ..util.clock import ExternalClock
from .communication import (
    CommunicationSimulation,
    DelayProviderCommunicationSimulation,
    MessagePackage,
    SimpleCommunicationSimulation,
)

logger = logging.getLogger(__name__)

# Built-in simulations whose calculate_communication only applies _simulate
# per message; while one is used unchanged, the container calls _simulate
# directly and skips the package and the aggregate result.
_PER_MESSAGE_SIMULATIONS = (
    SimpleCommunicationSimulation,
    DelayProviderCommunicationSimulation,
)
_PER_MESSAGE_CALCULATIONS = tuple(
    cls.calculate_communication for cls in _PER_MESSAGE_SIMULATIONS
)

SIMULATION_ADDR = "simulation"


@dataclass
class MessageTransaction:
    """Records a message that was delivered during the simulation.

    ``content`` is ``None`` unless the world was created with
    ``record_message_content=True``.
    """

    sender_id: str | None
    receiver_id: str
    sent_time: float
    arriving_time: float
    content: Any = None


class SimulationContainer(Container):
    """Local container for agents living in a :class:`SimulationWorld`.

    Unlike networked containers there is no explicit ``start()`` phase:
    the container is running from construction on, and messages are held
    in a pending queue until the world steps the clock past their
    delivery time.
    """

    def __init__(
        self,
        clock: ExternalClock,
        communication_sim: CommunicationSimulation,
        on_agent_registered: Callable[..., None] | None = None,
        record_messages: bool = True,
        record_message_content: bool = False,
        on_agent_deregistered: Callable[[Agent, str], None] | None = None,
    ):
        super().__init__(
            addr=SIMULATION_ADDR,
            name=SIMULATION_ADDR,
            codec=JSON(),
            clock=clock,
        )
        self.communication_sim = communication_sim
        self._on_agent_registered = on_agent_registered
        self._on_agent_deregistered = on_agent_deregistered
        self.running = True

        # Pending message queue: heap of (delivery_time, seq, sent_time, content, meta).
        # seq is a monotonically increasing tie-breaker so the heap never needs
        # to compare content or meta (which may not be orderable), and equal
        # delivery times keep send order.
        self._pending_messages: list[tuple[float, int, float, Any, dict]] = []
        self._msg_seq: int = 0

        # Transaction log. It is never pruned, so by default entries leave out
        # the message content (the bulk of its memory); keeping it is opt-in via
        # ``record_message_content=True``, and long runs can drop the log
        # entirely via ``record_messages=False``. ``messages_delivered_count``
        # is maintained either way.
        self.record_messages: bool = record_messages
        self.record_message_content: bool = record_message_content
        self.recorded_messages: list[MessageTransaction] = []
        self.messages_delivered_count: int = 0

    def on_register(self, agent: Agent, aid: str, **kwargs) -> None:
        if self._on_agent_registered is not None:
            self._on_agent_registered(agent, aid, **kwargs)

    def deregister(self, aid: str) -> None:
        agent = self._agents.pop(aid, None)
        if agent is not None and self._on_agent_deregistered is not None:
            self._on_agent_deregistered(agent, aid)

    async def send_message(
        self,
        content: Any,
        receiver_addr: AgentAddress,
        sender_id: str | None = None,
        **kwargs,
    ) -> bool:
        """Send a message, applying communication simulation.

        Messages are queued with a delivery time determined by the
        communication simulation.  They are delivered during the next
        simulation step.
        """
        meta: dict[str, Any] = {
            "sender_id": sender_id,
            "sender_addr": self.addr,
            "receiver_id": receiver_addr.aid,
            "receiver_addr": self.addr,
            "network_protocol": "simulation",
        }
        meta.update(kwargs)

        sent_time = self.clock.time
        sim = self.communication_sim
        if (
            isinstance(sim, _PER_MESSAGE_SIMULATIONS)
            and type(sim).calculate_communication in _PER_MESSAGE_CALCULATIONS
        ):
            result = sim._simulate(sender_id, receiver_addr.aid)
        else:
            package = MessagePackage(
                sender_id=sender_id,
                receiver_id=receiver_addr.aid,
                sent_time=sent_time,
                content=(content, meta),
            )
            result = sim.calculate_communication(
                current_time=sent_time,
                messages=[package],
            ).package_results[0]

        if not result.reached:
            logger.debug(
                "Message from %s to %s dropped (loss simulation)",
                sender_id,
                receiver_addr.aid,
            )
            return False

        delivery_time = sent_time + result.delay_s
        seq = self._msg_seq
        self._msg_seq += 1
        heapq.heappush(
            self._pending_messages,
            (delivery_time, seq, sent_time, content, meta),
        )
        return True

    async def _deliver_messages_due(self, up_to_time: float) -> int:
        """Deliver all pending messages with delivery_time <= up_to_time.

        Returns the number of messages delivered.
        """
        delivered = 0
        pending = self._pending_messages
        agents = self._agents
        record = self.record_messages
        while pending and pending[0][0] <= up_to_time:
            delivery_time, _, sent_time, content, meta = heapq.heappop(pending)
            receiver_id = meta.get("receiver_id")
            agent = agents.get(receiver_id)
            if agent is not None:
                # agent inboxes are unbounded, so put() would never wait
                agent.inbox.put_nowait((0, content, meta))
                if record:
                    self.recorded_messages.append(
                        MessageTransaction(
                            sender_id=meta.get("sender_id"),
                            receiver_id=receiver_id,
                            sent_time=sent_time,
                            arriving_time=delivery_time,
                            content=content if self.record_message_content else None,
                        )
                    )
                delivered += 1
            else:
                logger.warning("Unknown receiver '%s'; dropping message", receiver_id)

        self.messages_delivered_count += delivered
        return delivered

    def _determine_next_step_size(self) -> float | None:
        """Return seconds to the next scheduled event, or None if none."""
        candidates: list[float] = []

        if self._pending_messages:
            next_msg_arrival = self._pending_messages[0][0]
            candidates.append(max(0.0, next_msg_arrival - self.clock.time))

        next_task = self.clock.get_next_activity()
        if next_task is not None:
            candidates.append(max(0.0, next_task - self.clock.time))

        if not candidates:
            return None
        return min(candidates)

    async def as_agent_process(self, agent_creator, mirror_container_creator=None):
        raise NotImplementedError(
            "Agent subprocesses are not supported in a simulation container"
        )

    def as_agent_process_lazy(self, agent_creator, mirror_container_creator=None):
        raise NotImplementedError(
            "Agent subprocesses are not supported in a simulation container"
        )

    async def shutdown(self) -> None:
        """Shut down all agents."""
        self.running = False
        for agent in list(self._agents.values()):
            try:
                await agent.shutdown()
            except Exception:
                logger.exception("Error shutting down agent '%s'", agent.aid)
