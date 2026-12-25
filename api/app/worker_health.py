"""Container health check for the worker: exit 0 if this host's worker is registered.

RQ drops a worker's registration when its heartbeat lapses, so presence means alive.
"""

import socket
import sys

from redis import Redis
from rq import Worker

from app.config import settings


def main() -> int:
    workers = Worker.all(connection=Redis.from_url(settings.redis_url))
    return 0 if any(w.hostname == socket.gethostname() for w in workers) else 1


if __name__ == "__main__":
    sys.exit(main())
