import asyncio
import heapq
import time
from abc import ABC, abstractmethod


class Clock(ABC):
    """
    Abstract class for clocks that can be used in mango
    """

    @property
    def time(self) -> float:
        """
        Returns the current time of the clock
        """
        raise NotImplementedError

    @abstractmethod
    def sleep(self, t: float) -> asyncio.Future:
        raise NotImplementedError


class AsyncioClock(Clock):
    """
    The AsyncioClock
    """

    def __init__(self):
        pass

    @property
    def time(self) -> float:
        """
        Current time using the time module
        """
        return time.time()

    def sleep(self, t) -> asyncio.Future:
        """
        Sleeping via asyncio sleep
        """
        return asyncio.sleep(t)


class ExternalClock(Clock):
    """
    An external clock that proceeds only when set_time is called
    """

    def __init__(self, start_time: float = 0):
        self._time: float = start_time
        # heap of (time, seq, future) to be triggered; seq keeps equal times in
        # insertion order and spares comparing Futures, which do not support it
        self._futures: list[tuple[float, int, asyncio.Future]] = []
        self._seq = 0

    @property
    def time(self) -> float:
        """
        Current time of the external clock
        """
        return self._time

    def set_time(self, t: float):
        """
        New time is set
        """
        if t < self._time:
            raise ValueError(f"Time must be > {self._time} but is {t}.")
        self._time = t
        futures = self._futures
        # trigger every future due by t, earliest first
        while futures and futures[0][0] <= t:
            future = heapq.heappop(futures)[2]
            if not future.done():
                future.set_result(True)

    def sleep(self, t: float) -> asyncio.Future:
        """
        Sleeps for t based on the external clock
        """
        f = asyncio.Future()
        if t <= 0:
            # trigger directly if time is <= 0
            f.set_result(None)
            return f
        self._seq += 1
        heapq.heappush(self._futures, (self._time + t, self._seq, f))
        return f

    def get_next_activity(self) -> float:
        # a cancelled sleep is no activity: drop it instead of stepping to its time
        while self._futures and self._futures[0][1].done():
            self._futures.pop(0)
        return None if len(self._futures) == 0 else self._futures[0][0]
