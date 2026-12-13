"""
Environment system for mango's SimulationWorld.

Provides a spatial environment with pluggable space and behavior models.
"""

from __future__ import annotations

import math
import random
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from mango.util import tracing

if TYPE_CHECKING:
    from mango.util.clock import Clock


# Area2D cell keys pack (i, j) into one int: i * _CELL_STRIDE + j
_CELL_STRIDE = 1 << 32


class Position:
    """Marker base class for position types."""


@dataclass
class Position2D(Position):
    """A 2-D Cartesian position."""

    x: float
    y: float

    def __repr__(self) -> str:
        return f"Position2D(x={self.x}, y={self.y})"


def distance(pa: Position2D, pb: Position2D) -> float:
    """Return the Euclidean distance between two :class:`Position2D` points.

    :param pa: first position
    :param pb: second position
    :return: Euclidean distance

    Example::

        d = distance(Position2D(0, 0), Position2D(3, 4))  # → 5.0
    """
    return math.sqrt((pa.x - pb.x) ** 2 + (pa.y - pb.y) ** 2)


class Space(ABC):
    """Abstract space in which agents can be placed and moved."""

    @abstractmethod
    def move(self, agent, position: Position) -> None:
        """Move *agent* to *position*."""

    @abstractmethod
    def location(self, agent) -> Position:
        """Return the current position of *agent*."""

    @abstractmethod
    def has_position(self, agent) -> bool:
        """Return ``True`` if *agent* has a registered position."""

    def initialize(self, agents: list, clock: Clock) -> None:
        """Called once before the first simulation step."""

    def install(self, agent, **kwargs) -> None:
        """Install *agent* in the space (called when agent is added to env)."""

    def uninstall(self, agent) -> None:
        """Remove *agent* from the space (called when it leaves the world)."""


class Area2D(Space):
    """A rectangular 2-D space with continuous positions.

    Agents without a position receive a random location within
    [0, width] × [0, height] during :meth:`initialize`; to place an agent
    yourself pass ``position=`` to ``world.register`` or call :meth:`move`.

    With ``periodic=True`` the area wraps around at its borders (a torus):
    positions are kept within [0, width) × [0, height), and distances and
    offsets take the shortest way, across a border if that is shorter.

    :meth:`nearby_agents` and :meth:`nearby_with_offsets` look agents up in a
    grid of square cells of edge length *spacing* instead of checking every
    agent; a spacing close to the usual query radius is fastest.  The default
    is a twentieth of the shorter side.

    Example::

        space = Area2D(width=100.0, height=100.0)
        torus = Area2D(width=100.0, height=100.0, periodic=True, spacing=5.0)
    """

    def __init__(
        self,
        width: float = 10.0,
        height: float = 10.0,
        periodic: bool = False,
        spacing: float | None = None,
    ):
        self.width = width
        self.height = height
        self.periodic = periodic
        if spacing is None:
            spacing = min(width, height) / 20
        if spacing <= 0:
            raise ValueError("spacing must be positive")
        if periodic:
            # cells tile the torus exactly, so cell indices wrap like positions
            self._nx = max(1, int(width // spacing))
            self._ny = max(1, int(height // spacing))
            self._cw, self._ch = width / self._nx, height / self._ny
            # wrapped rows / columns per (cell index, reach in cells), see _wrapped_window
            self._rows: dict[tuple[int, int], list[int]] = {}
            self._cols: dict[tuple[int, int], list[int]] = {}
        else:
            self._cw = self._ch = spacing
        self._positions: dict[str, Position2D] = {}
        # spatial index: agent -> cell key, cell key -> {agent: position}
        self._cell_of: dict[Any, int] = {}
        self._cells: dict[int, dict[Any, Position2D]] = {}

    def _cell_key(self, x: float, y: float) -> int:
        i, j = int(x // self._cw), int(y // self._ch)
        if self.periodic:
            i, j = i % self._nx, j % self._ny
        return i * _CELL_STRIDE + j

    def _offset(self, pa: Position2D, pb: Position2D) -> tuple[float, float]:
        dx, dy = pb.x - pa.x, pb.y - pa.y
        if self.periodic:
            w, h = self.width, self.height
            if dx > w / 2:
                dx -= w
            elif dx < -w / 2:
                dx += w
            if dy > h / 2:
                dy -= h
            elif dy < -h / 2:
                dy += h
        return dx, dy

    def move(self, agent, position: Position2D) -> None:
        if self.periodic and not (
            0 <= position.x < self.width and 0 <= position.y < self.height
        ):
            position = Position2D(x=position.x % self.width, y=position.y % self.height)
        self._positions[agent.aid] = position
        key = self._cell_key(position.x, position.y)
        cells = self._cells
        old = self._cell_of.get(agent)
        if old is not None and old != key:
            bucket = cells[old]
            del bucket[agent]
            if not bucket:
                del cells[old]
        self._cell_of[agent] = key
        bucket = cells.get(key)
        if bucket is None:
            cells[key] = {agent: position}
        else:
            bucket[agent] = position

    def location(self, agent) -> Position2D:
        return self._positions[agent.aid]

    def has_position(self, agent) -> bool:
        return agent.aid in self._positions

    def initialize(self, agents: list, clock: Clock) -> None:
        for agent in agents:
            if agent.aid not in self._positions:
                self.move(
                    agent,
                    Position2D(
                        x=random.random() * self.width,
                        y=random.random() * self.height,
                    ),
                )

    def install(self, agent, position: Position2D | None = None, **kwargs) -> None:
        """Place *agent* at *position* if one is given (``world.register(agent, position=...)``)."""
        if position is not None:
            self.move(agent, position)

    def uninstall(self, agent) -> None:
        self._positions.pop(agent.aid, None)
        key = self._cell_of.pop(agent, None)
        if key is not None:
            bucket = self._cells[key]
            del bucket[agent]
            if not bucket:
                del self._cells[key]

    def distance(self, agent_a, agent_b) -> float:
        """Return the distance between two agents (across borders if periodic).

        Both agents must have a registered position.

        :param agent_a: first agent
        :param agent_b: second agent
        :return: Euclidean distance in space units

        Example::

            d = space.distance(agent1, agent2)
        """
        if not self.periodic:
            return distance(self.location(agent_a), self.location(agent_b))
        dx, dy = self._offset(self.location(agent_a), self.location(agent_b))
        return math.sqrt(dx * dx + dy * dy)

    def agents_within(self, center, radius: float, agents: list) -> list:
        """Return all agents from *agents* within *radius* of *center*.

        *center* itself is excluded from the result.  Only agents that have
        a registered position are considered.  To search all agents in the
        space, :meth:`nearby_agents` is faster.

        :param center: the reference agent
        :param radius: search radius in space units
        :param agents: candidate agents to search among
        :return: list of agents within *radius* of *center*

        Example::

            nearby = space.agents_within(my_agent, 5.0, world.agents.values())
        """
        result = []
        for agent in agents:
            if agent is center:
                continue
            if self.has_position(agent) and self.distance(center, agent) <= radius:
                result.append(agent)
        return result

    def nearby_with_offsets(
        self, agent, radius: float
    ) -> list[tuple[Any, float, float]]:
        """Return ``(other, dx, dy)`` for every other agent within *radius* of *agent*.

        ``(dx, dy)`` points from *agent* to *other* (the shortest way when
        periodic), so ``dx * dx + dy * dy <= radius ** 2``.  Only agents
        placed in this space are found.

        Example::

            for other, dx, dy in space.nearby_with_offsets(bird, 5.0):
                cohesion_x += dx
        """
        p = self._positions[agent.aid]
        px, py = p.x, p.y
        r2 = radius * radius
        cells = self._cells
        out = []
        append = out.append
        if not self.periodic:
            ci, cj = int(px // self._cw), int(py // self._ch)
            kx, ky = math.ceil(radius / self._cw), math.ceil(radius / self._ch)
            cols = range(cj - ky, cj + ky + 1)
            for i in range(ci - kx, ci + kx + 1):
                base = i * _CELL_STRIDE
                for j in cols:
                    bucket = cells.get(base + j)
                    if bucket is None:
                        continue
                    for other, q in bucket.items():
                        dx, dy = q.x - px, q.y - py
                        if dx * dx + dy * dy <= r2 and other is not agent:
                            append((other, dx, dy))
            return out
        rows, cols = self._wrapped_window(px, py, radius)
        w, h = self.width, self.height
        hw, hh = w / 2, h / 2
        for base in rows:
            for j in cols:
                bucket = cells.get(base + j)
                if bucket is None:
                    continue
                for other, q in bucket.items():
                    dx = q.x - px
                    if dx > hw:
                        dx -= w
                    elif dx < -hw:
                        dx += w
                    dy = q.y - py
                    if dy > hh:
                        dy -= h
                    elif dy < -hh:
                        dy += h
                    if dx * dx + dy * dy <= r2 and other is not agent:
                        append((other, dx, dy))
        return out

    def _wrapped_window(self, px: float, py: float, radius: float):
        """Row bases and columns of the cells a periodic query around (px, py) visits."""
        ci, kx = int(px // self._cw), math.ceil(radius / self._cw)
        rows = self._rows.get((ci, kx))
        if rows is None:
            nx = self._nx
            idx = (
                range(nx)
                if 2 * kx + 1 >= nx
                else [i % nx for i in range(ci - kx, ci + kx + 1)]
            )
            rows = self._rows[(ci, kx)] = [i * _CELL_STRIDE for i in idx]
        cj, ky = int(py // self._ch), math.ceil(radius / self._ch)
        cols = self._cols.get((cj, ky))
        if cols is None:
            ny = self._ny
            idx = (
                range(ny)
                if 2 * ky + 1 >= ny
                else [j % ny for j in range(cj - ky, cj + ky + 1)]
            )
            cols = self._cols[(cj, ky)] = list(idx)
        return rows, cols

    def nearby_agents(self, agent, radius: float) -> list:
        """Return every other agent in this space within *radius* of *agent*.

        Example::

            neighbours = space.nearby_agents(bird, 5.0)
        """
        return [other for other, _, _ in self.nearby_with_offsets(agent, radius)]

    def move_toward(
        self,
        agent,
        target: Position2D | object,
        max_step: float,
    ) -> None:
        """Move *agent* toward *target* by at most *max_step* units.

        *target* may be either another agent (with a registered position) or
        a :class:`Position2D` directly.  If the agent is already within
        *max_step* of the target, it is moved exactly to the target position.

        :param agent: the agent to move
        :param target: destination agent or :class:`Position2D`
        :param max_step: maximum distance to travel in one call

        Example::

            space.move_toward(rover, base_station, max_step=1.0)
        """
        pa = self.location(agent)
        pt = self.location(target) if hasattr(target, "aid") else target
        dx, dy = self._offset(pa, pt)
        dist = math.sqrt(dx * dx + dy * dy)
        if dist == 0.0 or dist <= max_step:
            if self.periodic:
                self.move(agent, Position2D(x=pa.x + dx, y=pa.y + dy))
            else:
                self.move(agent, Position2D(x=pt.x, y=pt.y))
        else:
            ratio = max_step / dist
            self.move(agent, Position2D(x=pa.x + dx * ratio, y=pa.y + dy * ratio))


class _Grid(Space):
    """Shared part of the grid spaces: a non-periodic width × height grid of
    cells addressed by integer ``(x, y)`` tuples, 0 <= x < width, 0 <= y < height."""

    def __init__(self, width: int, height: int, rng: random.Random | None = None):
        if width < 1 or height < 1:
            raise ValueError("a grid needs at least one cell")
        self.width = width
        self.height = height
        #: random source for placement and random moves; seed it for reproducible runs
        self.rng = rng if rng is not None else random.Random()
        self._cell_of: dict[Any, int] = {}
        self._neighbourhoods: dict[int, list[list[int] | None]] = {}

    def _index(self, position: tuple[int, int]) -> int:
        x, y = position
        if not (0 <= x < self.width and 0 <= y < self.height):
            raise ValueError(
                f"position {position} is outside the {self.width}x{self.height} grid"
            )
        return x * self.height + y

    def _neighbourhood(self, cell: int, radius: int) -> list[int]:
        """Cells within Chebyshev distance *radius* of *cell*, without *cell* (cached)."""
        cache = self._neighbourhoods.get(radius)
        if cache is None:
            cache = self._neighbourhoods[radius] = [None] * (self.width * self.height)
        cells = cache[cell]
        if cells is None:
            h = self.height
            x, y = divmod(cell, h)
            cells = [
                i * h + j
                for i in range(max(0, x - radius), min(self.width, x + radius + 1))
                for j in range(max(0, y - radius), min(h, y + radius + 1))
                if i != x or j != y
            ]
            cache[cell] = cells
        return cells

    def location(self, agent) -> tuple[int, int]:
        return divmod(self._cell_of[agent], self.height)

    def has_position(self, agent) -> bool:
        return agent in self._cell_of


class GridSpace(_Grid):
    """A 2-D grid in which any number of agents can share a cell.

    Positions are ``(x, y)`` integer tuples.  An agent is placed when it is
    registered: at the ``position`` passed to ``world.register``, otherwise
    in a random cell.  Neighbourhoods are square (Chebyshev distance), the
    grid does not wrap around.

    :param width: number of columns
    :param height: number of rows
    :param rng: random source for placement and :meth:`random_walk`

    Example::

        space = GridSpace(25, 25, rng=random.Random(42))
        env = DefaultEnvironment(space=space)
        sheep = world.register(Sheep(), position=(3, 4))
    """

    def __init__(self, width: int, height: int, rng: random.Random | None = None):
        super().__init__(width, height, rng)
        self._cells: list[dict[Any, None]] = [{} for _ in range(width * height)]

    def install(self, agent, position: tuple[int, int] | None = None, **kwargs) -> None:
        if position is None:
            cell = int(self.rng.random() * len(self._cells))
        else:
            cell = self._index(position)
        self._cells[cell][agent] = None
        self._cell_of[agent] = cell

    def uninstall(self, agent) -> None:
        cell = self._cell_of.pop(agent, None)
        if cell is not None:
            del self._cells[cell][agent]

    def _move_to(self, agent, cell: int) -> None:
        del self._cells[self._cell_of[agent]][agent]
        self._cells[cell][agent] = None
        self._cell_of[agent] = cell

    def move(self, agent, position: tuple[int, int]) -> None:
        self._move_to(agent, self._index(position))

    def agents_at(self, position: tuple[int, int]) -> list:
        """Return the agents in the cell at *position*."""
        return list(self._cells[self._index(position)])

    def nearby_agents(self, agent, radius: int = 1) -> list:
        """Return the other agents within *radius* cells of *agent*, its own cell included."""
        cell = self._cell_of[agent]
        cells = self._cells
        out = [other for other in cells[cell] if other is not agent]
        for c in self._neighbourhood(cell, radius):
            out.extend(cells[c])
        return out

    def random_walk(self, agent) -> None:
        """Move *agent* to a random one of the (up to 8) cells around it."""
        cell_of = self._cell_of
        cell = cell_of[agent]
        around = self._neighbourhood(cell, 1)
        if around:
            # _move_to inlined: this is the step of every animal in grid models
            new = around[int(self.rng.random() * len(around))]
            cells = self._cells
            del cells[cell][agent]
            cells[new][agent] = None
            cell_of[agent] = new


class GridSpaceSingle(_Grid):
    """A 2-D grid with at most one agent per cell.

    Positions are ``(x, y)`` integer tuples.  An agent is placed when it is
    registered: at the ``position`` passed to ``world.register``, otherwise
    in a random empty cell.  Neighbourhoods are square (Chebyshev distance),
    the grid does not wrap around.

    :param width: number of columns
    :param height: number of rows
    :param rng: random source for placement and :meth:`move_to_random_empty`

    Example::

        space = GridSpaceSingle(40, 40, rng=random.Random(42))
        env = DefaultEnvironment(space=space)
    """

    def __init__(self, width: int, height: int, rng: random.Random | None = None):
        super().__init__(width, height, rng)
        n = width * height
        self._cells: list[Any] = [None] * n
        # empty cells, and each cell's index in that list, for O(1) random picks
        self._empty: list[int] = list(range(n))
        self._empty_at: list[int] = list(range(n))

    def _take(self, cell: int, agent) -> None:
        last = self._empty.pop()
        if last != cell:
            k = self._empty_at[cell]
            self._empty[k] = last
            self._empty_at[last] = k
        self._cells[cell] = agent
        self._cell_of[agent] = cell

    def _free(self, cell: int) -> None:
        self._cells[cell] = None
        self._empty_at[cell] = len(self._empty)
        self._empty.append(cell)

    def _random_empty(self) -> int:
        return self._empty[int(self.rng.random() * len(self._empty))]

    def install(self, agent, position: tuple[int, int] | None = None, **kwargs) -> None:
        if position is None:
            if not self._empty:
                raise ValueError("the grid is full")
            cell = self._random_empty()
        else:
            cell = self._index(position)
            if self._cells[cell] is not None:
                raise ValueError(f"position {position} is already occupied")
        self._take(cell, agent)

    def uninstall(self, agent) -> None:
        cell = self._cell_of.pop(agent, None)
        if cell is not None:
            self._free(cell)

    def move(self, agent, position: tuple[int, int]) -> None:
        """Move *agent* to *position*, which must be empty."""
        cell = self._index(position)
        occupant = self._cells[cell]
        if occupant is agent:
            return
        if occupant is not None:
            raise ValueError(f"position {position} is already occupied")
        old = self._cell_of[agent]
        self._take(cell, agent)
        self._free(old)

    def agent_at(self, position: tuple[int, int]):
        """Return the agent at *position*, or ``None`` if the cell is empty."""
        return self._cells[self._index(position)]

    def nearby_agents(self, agent, radius: int = 1) -> list:
        """Return the agents within *radius* cells of *agent*."""
        cells = self._cells
        return [
            other
            for c in self._neighbourhood(self._cell_of[agent], radius)
            if (other := cells[c]) is not None
        ]

    def move_to_random_empty(self, agent) -> None:
        """Move *agent* to a random empty cell; does nothing if there is none."""
        if self._empty:
            old = self._cell_of[agent]
            self._take(self._random_empty(), agent)
            self._free(old)


class NoSpace(Space):
    """A space without spatial positioning.

    Use this when agents do not need positions.  Every agent reports no
    position, and attempts to :meth:`move` or :meth:`location` raise a
    :class:`RuntimeError`.  This is the default space for
    :class:`DefaultEnvironment`.

    Example::

        env = DefaultEnvironment()          # uses NoSpace by default
        env = DefaultEnvironment(space=NoSpace())
    """

    def move(self, agent, position: Position) -> None:
        raise RuntimeError(
            "NoSpace has no spatial positioning; use a space such as Area2D "
            "to move agents."
        )

    def location(self, agent) -> Position:
        raise RuntimeError(
            "NoSpace has no spatial positioning; use a space such as Area2D "
            "to locate agents."
        )

    def has_position(self, agent) -> bool:
        return False


class Behavior(ABC):
    """Abstract environment behavior.

    Override :meth:`on_step` to model environment dynamics and
    :meth:`initialize` for one-time setup.
    """

    def on_step(
        self,
        environment: Environment,
        clock: Clock,
        step_size_s: float,
    ) -> None:
        """Called on every simulation step."""

    def initialize(
        self,
        environment: Environment,
        clock: Clock,
    ) -> None:
        """Called once before the first simulation step."""

    def install(self, agent, **kwargs) -> None:
        """Called when an agent is installed in the environment."""

    def uninstall(self, agent) -> None:
        """Called when an agent leaves the environment."""


class WorldObserver(ABC):
    """Observer that can receive global events from the environment."""

    @abstractmethod
    def dispatch_global_event(self, clock: Clock, event: Any) -> None:
        """Dispatch a global event to observers."""


class Environment(ABC):
    """Abstract environment interface."""

    @abstractmethod
    def initialize(self, agents: list, clock: Clock) -> None:
        """Initialize the environment with the given agents."""

    @abstractmethod
    def initialized(self) -> bool:
        """Return whether the environment has been initialized."""

    @abstractmethod
    def step(self, clock: Clock, step_size_s: float) -> None:
        """Step the environment forward by *step_size_s* seconds."""

    @abstractmethod
    def emit_global_event(self, event: Any) -> None:
        """Broadcast *event* to all registered observers (and thus agents)."""

    @abstractmethod
    def emit_agent_event(self, event: Any, agent_id: Any) -> None:
        """Deliver *event* to a specific agent identified by *agent_id*."""


class DefaultEnvironment(Environment):
    """Full environment implementation with pluggable space and behavior.

    Example::

        env = DefaultEnvironment(space=Area2D(100, 100))
        world = create_world(start_time=0.0, environment=env)
    """

    def __init__(
        self,
        space: Space | None = None,
        behavior: Behavior | None = None,
    ):
        self._space: Space = space or NoSpace()
        self._behavior: Behavior = behavior or _NoBehavior()
        self._observers: list[WorldObserver] = []
        self._id_to_agent: dict[Any, Any] = {}
        self._initialized: bool = False

    @property
    def space(self) -> Space:
        return self._space

    @property
    def behavior(self) -> Behavior:
        return self._behavior

    def initialized(self) -> bool:
        return self._initialized

    def initialize(self, agents: list, clock: Clock) -> None:
        self._space.initialize(agents, clock)
        self._behavior.initialize(self, clock)
        self._initialized = True

    def step(self, clock: Clock, step_size_s: float) -> None:
        self._behavior.on_step(self, clock, step_size_s)

    def install(self, agent, agent_id: Any = None, **kwargs) -> None:
        """Register *agent* in the space and behavior.

        :param agent: the agent to install
        :param agent_id: identifier used to retrieve the agent later
        """
        key = agent_id if agent_id is not None else agent.aid
        self._space.install(agent, **kwargs)
        self._behavior.install(agent, **kwargs)
        self._id_to_agent[key] = agent

    def uninstall(self, agent, agent_id: Any = None) -> None:
        """Remove *agent* from the space, the behavior and the id lookup.

        Called when the agent is deregistered from the world.

        :param agent: the agent to remove
        :param agent_id: identifier it was installed under
        """
        key = agent_id if agent_id is not None else agent.aid
        self._space.uninstall(agent)
        self._behavior.uninstall(agent)
        self._id_to_agent.pop(key, None)

    def add_observer(self, observer: WorldObserver) -> None:
        """Register an observer to receive global events."""
        self._observers.append(observer)

    def emit_global_event(self, event: Any) -> None:
        """Broadcast *event* to all registered observers."""
        for observer in self._observers:
            observer.dispatch_global_event(None, event)

    def emit_agent_event(self, event: Any, agent_id: Any) -> None:
        """Deliver *event* to the agent registered under *agent_id*."""
        agent = self._id_to_agent.get(agent_id)
        event_id = tracing._event_emitted(event, target=str(agent_id))
        if agent is None:
            return
        with tracing._trigger(
            "agent_event",
            "event",
            agent=agent.aid,
            clock=agent.scheduler.clock,
            cause=event_id,
            content=event,
        ):
            for _cond, _handler in agent._behavior_agent_event_handlers:
                if _cond(event):
                    tracing._handler_called("event", _handler)
                    _handler(agent, event)
            agent.on_agent_event(event)
            if hasattr(agent, "roles"):
                for role in agent.roles:
                    for _cond, _handler in role._behavior_agent_event_handlers:
                        if _cond(event):
                            tracing._handler_called("event", _handler)
                            _handler(role, event)
                    role.on_agent_event(event)


class _NoBehavior(Behavior):
    """Null behavior: does nothing."""
