"""Bound incoming traffic before opening a database session or responding via Telegram."""

from collections import OrderedDict, deque
from time import monotonic

WINDOW = 10
MAX_SENDERS = 4096


class UpdateThrottle:
    def __init__(self) -> None:
        self.recent: OrderedDict[tuple[int, bool], deque[float]] = OrderedDict()

    def allow(self, update: dict) -> bool:
        callback = isinstance(update.get("callback_query"), dict)
        event = update.get("callback_query" if callback else "message")
        sender = event.get("from") if isinstance(event, dict) else None
        if not isinstance(sender, dict) or type(sender.get("id")) is not int:
            return False
        key = (sender["id"], callback)
        now = monotonic()
        times = self.recent.setdefault(key, deque())
        self.recent.move_to_end(key)
        if len(self.recent) > MAX_SENDERS:
            self.recent.popitem(last=False)
        while times and times[0] <= now - WINDOW:
            times.popleft()
        if len(times) >= (12 if callback else 6):
            return False
        times.append(now)
        return True
