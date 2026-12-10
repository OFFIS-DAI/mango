"""Declarative dispatch for :class:`mango.agent.role.Role` and
:class:`mango.agent.core.Agent`.

Three decorators that move the mechanical parts of ``setup()`` out of
hand-written boilerplate and into class-level metadata:

* :func:`on_message`: subscribe to a message type with an optional filter.
* :func:`on_event`: subscribe to a co-located event type.
* :func:`periodic`: schedule a periodic task at role-attach time.

A role that uses these decorators does not need to implement
``setup()`` at all unless it has other initialisation logic.  When
``setup()`` is implemented, the decorator wiring runs first; the
explicit ``setup`` body can then *add* further subscriptions.  There is
no unsubscribe, so ``setup`` extends the declarative wiring; it cannot
remove or replace it.

The decorators are pure annotations: they stash configuration on the
decorated method via the attribute name :data:`_MANGO_DISPATCH_META`.
The registrations are replayed in two steps when the role is attached to
an agent.  Message and event subscriptions go through
:meth:`RoleContext.subscribe_message` / :meth:`RoleContext.subscribe_event`
as soon as the role is bound (before ``setup``).  Periodic tasks are
started through :meth:`RoleContext.schedule_periodic_task` when the role
reaches ``on_ready``: the agent's scheduler only exists once the agent is
registered in a container, and ``on_ready`` is the first point at which
sending messages from the task body is safe.  A role added to an agent
that is already running is caught up immediately.

On an :class:`~mango.Agent` the agent replays the registrations itself.
Message handlers join its behavior subscriptions in ``__init__``, where
``_check_inbox`` evaluates them before ``handle_message``, and
``@periodic`` tasks start in ``_do_ready``.  ``@on_event`` is the
exception: its bus belongs to the role handler, so it needs a
:class:`~mango.RoleAgent` and raises :class:`TypeError` on a plain agent
instead of silently never firing.

Async coroutine handlers for ``on_message`` are scheduled as instant
tasks automatically, because the underlying ``handle_message`` callback is
synchronous, so an async handler would otherwise raise
``RuntimeWarning: coroutine was never awaited``.  This removes the
repeated ``def _wrap(coro_fn): ...`` shim every existing role declares.

Example::

    class Echo(Role):
        @on_message(str, where=lambda self, c, m: c.startswith("ping"))
        async def on_ping(self, content, meta):
            await self.context.send_message("pong", receiver_addr=sender_addr(meta))

        @on_event(MyEvent)
        def on_event(self, event, src):
            ...

        @periodic(every=1.0)
        async def heartbeat(self):
            ...
"""

from __future__ import annotations

import inspect
import weakref
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

#: Attribute name on a decorated method that carries the dispatch metadata.
_MANGO_DISPATCH_META = "_mango_dispatch_meta"


@dataclass
class _Dispatch:
    """Per-method dispatch metadata collected by the decorators.

    A single method may carry multiple subscriptions (e.g. one
    ``@on_message`` and one ``@on_event``) by stacking decorators;
    each adds an entry to the corresponding list.
    """

    message_subs: list[dict[str, Any]] = field(default_factory=list)
    event_subs: list[dict[str, Any]] = field(default_factory=list)
    periodic: list[dict[str, Any]] = field(default_factory=list)


def _get_or_create_meta(method: Callable) -> _Dispatch:
    meta = getattr(method, _MANGO_DISPATCH_META, None)
    if meta is None:
        meta = _Dispatch()
        try:
            setattr(method, _MANGO_DISPATCH_META, meta)
        except (AttributeError, TypeError):
            # Bound methods and some descriptors are read-only; the
            # decorators below are intended for regular functions on
            # class bodies, where setattr always succeeds.
            raise TypeError(
                "mango dispatch decorators must be applied to plain "
                "functions defined in a class body, not "
                f"{type(method).__name__}"
            ) from None
    return meta


def on_message(
    message_type: type,
    *,
    where: Callable[..., bool] | None = None,
    priority: int = 0,
) -> Callable:
    """Subscribe the decorated method to *message_type*.

    Works on a :class:`~mango.agent.role.Role` and on an
    :class:`~mango.Agent`.  The handler is called as
    ``handler(self, content, meta)``.  Async handlers are scheduled as
    instant tasks automatically.

    :param message_type: only deliver messages where
        ``isinstance(content, message_type)`` is true.
    :param where: optional extra filter.  Called as
        ``where(self, content, meta) -> bool``, which receives ``self``
        so the filter can read role or agent state (e.g. a sector tag)
        without capturing it in a closure at class-define time.  If
        ``None`` any message of *message_type* is accepted.
    :param priority: forwarded to :meth:`RoleContext.subscribe_message`
        (lower runs first).  On an agent it orders the decorated
        handlers among themselves; they all run before
        :meth:`mango.Agent.handle_message`.
    """

    def decorator(method: Callable) -> Callable:
        meta = _get_or_create_meta(method)
        meta.message_subs.append(
            {
                "message_type": message_type,
                "where": where,
                "priority": priority,
            }
        )
        return method

    return decorator


def on_event(event_type: type) -> Callable:
    """Subscribe the decorated method to a co-located event type.

    The handler is called as ``handler(self, event, source)`` and runs
    synchronously inside :meth:`RoleContext.emit_event`.  Async handlers
    are rejected: ``emit_event`` does not await, so an ``async def`` would
    silently never run.

    On an agent this needs a :class:`~mango.RoleAgent`, whose roles own
    the event bus; a plain :class:`~mango.Agent` raises
    :class:`TypeError` when constructed.
    """

    def decorator(method: Callable) -> Callable:
        if inspect.iscoroutinefunction(method):
            raise TypeError(
                f"@on_event must decorate a synchronous method; "
                f"{method.__qualname__} is a coroutine (emit_event does not "
                f"await handlers)"
            )
        meta = _get_or_create_meta(method)
        meta.event_subs.append({"event_type": event_type})
        return method

    return decorator


def periodic(
    every: float | str,
    *,
    only_if: Callable[..., bool] | None = None,
) -> Callable:
    """Schedule the decorated coroutine method as a periodic task.

    Works on a :class:`~mango.agent.role.Role` and on an
    :class:`~mango.Agent`; in both cases the task starts at ``on_ready``.

    :param every: period in seconds, or a string key looked up on the
        role (or agent) instance when the task is started (e.g.
        ``"poll_period_s"`` reads ``role.poll_period_s``), useful for
        periods configured per instance.  The period is measured on the
        agent's scheduler clock, so it is simulation time under an
        ``ExternalClock``.
    :param only_if: optional predicate ``only_if(self) -> bool`` evaluated
        at every firing.  When false the task body is skipped: the
        scheduler still runs but the handler returns early.  This
        replaces a hand-written ``if not leader: return`` guard at the
        top of the coroutine.
    """

    def decorator(method: Callable) -> Callable:
        if not inspect.iscoroutinefunction(method):
            raise TypeError(
                f"@periodic must decorate an async coroutine function; "
                f"{method.__qualname__} is not a coroutine"
            )
        meta = _get_or_create_meta(method)
        meta.periodic.append({"every": every, "only_if": only_if})
        return method

    return decorator


#: collect_dispatch results per class: decorators run when a class body is
#: executed, so a class's dispatch table is fixed once it exists.
_DISPATCH_CACHE: weakref.WeakKeyDictionary[type, dict[str, _Dispatch]] = (
    weakref.WeakKeyDictionary()
)


def collect_dispatch(cls: type) -> dict[str, _Dispatch]:
    """Walk ``cls`` (and bases) and collect every dispatch-decorated method.

    Returns a dict keyed by method name; the same method name can carry
    multiple subscriptions because :class:`_Dispatch` is a list of
    each kind.  Subclass methods *replace* base-class entries with the
    same name (standard MRO), but unrelated method names from a base
    class are still collected, so a base role that declares
    ``@periodic`` decorated methods is inherited by subclasses
    transparently.

    The result is computed once per class and shared: do not mutate it.
    """
    out = _DISPATCH_CACHE.get(cls)
    if out is not None:
        return out
    out = {}
    for klass in reversed(cls.__mro__):
        for name, attr in klass.__dict__.items():
            meta = getattr(attr, _MANGO_DISPATCH_META, None)
            if isinstance(meta, _Dispatch):
                out[name] = meta
    _DISPATCH_CACHE[cls] = out
    return out


def _bind_async(method: Callable, role: Any, host: Any) -> Callable:
    """Return a sync callback that schedules *method* as an instant task.

    Used to bridge async ``@on_message`` handlers to the synchronous
    ``subscribe_message`` callback contract.  Mirrors the
    ``def _wrap(coro_fn): ...`` shim every legacy role declares.
    """

    def _sync(content: Any, meta: dict) -> None:
        host.schedule_instant_task(method(role, content, meta))

    _sync.__wrapped__ = method  # names the user's handler in traces
    return _sync


def _bind_sync(method: Callable, role: Any) -> Callable:
    """Return a sync callback that calls *method* directly (for sync handlers)."""

    def _sync(content: Any, meta: dict) -> None:
        method(role, content, meta)

    _sync.__wrapped__ = method  # names the user's handler in traces
    return _sync


def _bind_agent_async(method: Callable) -> Callable:
    """Same bridge for agents, whose behavior callbacks receive the agent.

    The agent is not known at decoration time and the behavior
    subscription passes it in, so the callback stays unbound.
    """

    def _sync(agent: Any, content: Any, meta: dict) -> None:
        agent.schedule_instant_task(method(agent, content, meta))

    _sync.__wrapped__ = method  # names the user's handler in traces
    return _sync


def apply_dispatch(role: Any) -> None:
    """Apply every collected dispatch entry on ``role`` in one go.

    Equivalent to :func:`apply_subscriptions` followed by
    :func:`apply_periodic`.  Requires a context that can already
    schedule tasks; the :class:`mango.agent.role.Role` lifecycle calls
    the two halves separately instead.
    """
    apply_subscriptions(role)
    apply_periodic(role)


def _message_condition(mtype: type, where: Callable | None, owner: Any) -> Callable:
    """Build the ``condition(content, meta)`` predicate for one subscription."""
    if where is None:

        def condition(content: Any, _meta: dict) -> bool:
            return isinstance(content, mtype)
    else:

        def condition(content: Any, _meta: dict) -> bool:
            return isinstance(content, mtype) and where(owner, content, _meta)

    return condition


def apply_subscriptions(role: Any) -> None:
    """Register the ``@on_message`` / ``@on_event`` handlers of ``role``.

    Called by :meth:`Role._bind` after the role context is wired but
    before user-defined ``setup()``.  Splitting this out keeps the
    decoration mechanism orthogonal from the Role base class, so tests
    can call it against a mock context.
    """
    dispatch = collect_dispatch(type(role))
    ctx = role.context
    for name, meta in dispatch.items():
        method = getattr(type(role), name)  # unbound function
        for sub in meta.message_subs:
            condition = _message_condition(sub["message_type"], sub["where"], role)
            if inspect.iscoroutinefunction(method):
                callback = _bind_async(method, role, role.context)
            else:
                callback = _bind_sync(method, role)
            ctx.subscribe_message(role, callback, condition, priority=sub["priority"])
        for sub in meta.event_subs:
            etype = sub["event_type"]
            handler = getattr(role, name)
            ctx.subscribe_event(role, etype, handler)


def apply_agent_subscriptions(agent: Any) -> None:
    """Register the ``@on_message`` handlers of ``agent``.

    Called by :meth:`mango.Agent.__init__`.  Handlers are added to the
    agent's behavior subscriptions, which ``_check_inbox`` evaluates
    before :meth:`mango.Agent.handle_message`.  ``priority`` orders the
    decorated handlers among themselves; handlers attached later through
    :func:`mango.behavior_in` always run after them.

    ``@on_event`` is only checked here and wired by
    :func:`apply_agent_events`, because its bus belongs to the role
    handler, which a :class:`mango.RoleAgent` builds after this
    constructor has run.
    """
    dispatch = collect_dispatch(type(agent))
    collected: list[tuple[int, tuple]] = []
    for name, meta in dispatch.items():
        method = getattr(type(agent), name)  # unbound function
        for sub in meta.message_subs:
            condition = _message_condition(sub["message_type"], sub["where"], agent)
            if inspect.iscoroutinefunction(method):
                callback = _bind_agent_async(method)
            else:
                callback = method
            collected.append((sub["priority"], (condition, callback, None)))
        if meta.event_subs and not agent._has_event_bus:
            raise TypeError(
                f"@on_event on {type(agent).__name__}.{name} needs the "
                "co-located event bus, which only a RoleAgent has; derive the "
                "agent from RoleAgent or move the handler into a Role"
            )

    # Stable sort: equal priorities keep declaration order.
    collected.sort(key=lambda entry: entry[0])
    agent._behavior_message_subs.extend(entry for _, entry in collected)


def apply_agent_events(agent: Any, bus: Any) -> None:
    """Subscribe the ``@on_event`` handlers of ``agent`` on ``bus``.

    Called by :meth:`mango.RoleAgent.__init__` once the role handler
    exists, so an agent-level handler sees the same events its roles
    emit, including those emitted from a role's ``setup``.
    """
    for name, meta in collect_dispatch(type(agent)).items():
        for sub in meta.event_subs:
            bus.subscribe_event(agent, sub["event_type"], getattr(agent, name))


def _start_periodic(owner: Any, host: Any) -> None:
    """Schedule every ``@periodic`` method of ``owner`` on ``host``."""
    dispatch = collect_dispatch(type(owner))
    for name, meta in dispatch.items():
        for sub in meta.periodic:
            every = sub["every"]
            only_if = sub["only_if"]
            if isinstance(every, str):
                delay = getattr(owner, every)
            else:
                delay = float(every)
            coro_method = getattr(owner, name)
            if only_if is None:
                schedule = coro_method
            else:

                def _gated(_owner=owner, _coro=coro_method, _gate=only_if):
                    async def _run():
                        if not _gate(_owner):
                            return
                        await _coro()

                    return _run()

                schedule = _gated
            host.schedule_periodic_task(schedule, delay=delay, src=owner)


def apply_periodic(role: Any) -> None:
    """Start the ``@periodic`` tasks of ``role`` on its context.

    Called by the role handler when the role reaches ``on_ready`` (or
    immediately, if the role is added to an agent that is already
    ready).  Tasks are scheduled with ``src=role`` so that
    :meth:`RoleContext.deactivate` suspends them together with the
    role's other tasks.
    """
    _start_periodic(role, role.context)


def apply_agent_periodic(agent: Any) -> None:
    """Start the ``@periodic`` tasks of ``agent`` on its own scheduler.

    Called by :meth:`mango.Agent._do_ready`.  The scheduler exists from
    registration on, but ``on_ready`` is the first point at which
    sending messages from a task body is safe, so the agent starts its
    tasks at the same lifecycle phase a role does.
    """
    _start_periodic(agent, agent)
