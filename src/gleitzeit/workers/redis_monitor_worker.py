"""
Redis monitor - looks at Redis and Gleitzeit's queues in it every
`redis.monitoring.interval_seconds` (30), keeps the samples for
`keep_hours` (48) and logs conditions that need attention when they start
and when they end (core/redis_health.py; docs/features/monitoring.md).

One monitor works at a time (leader election) - `serve` starts one on every
machine; the others stand by. On by default (`redis.monitoring.enabled`).

While Redis cannot be reached nothing can be written to it: the monitor says
so in its own log (once), and records the outage in Redis when it is back.

    python -m gleitzeit.workers.redis_monitor_worker --redis-url redis://localhost:6379
"""

import argparse
import asyncio
import logging
import signal
import sys
import time
from datetime import datetime
from typing import Any, Dict, Optional

import redis.asyncio as aioredis
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError

from ..core import redis_health
from ..core.config_manager import ConfigurationManager
from ..core.leader_election import LeaderElection, LeaderStatus
from ..core.sharding import default_sharding
from ..core import worker_registry

logger = logging.getLogger(__name__)

UNREACHABLE = (RedisConnectionError, RedisTimeoutError, ConnectionError, OSError, asyncio.TimeoutError)


def monitoring_settings(config_manager: Optional[ConfigurationManager] = None) -> Dict[str, Any]:
    """redis.monitoring from gleitzeit.yaml, with the defaults."""
    try:
        cm = config_manager or ConfigurationManager(config_file="gleitzeit.yaml")
        m = (cm.get_all_config().get("redis") or {}).get("monitoring") or {}
    except Exception:
        m = {}
    return {"enabled": m.get("enabled", True),
            "interval_seconds": float(m.get("interval_seconds") or m.get("check_interval") or 30),
            "keep_hours": float(m.get("keep_hours") or 48),
            "limits": {**redis_health.DEFAULT_LIMITS, **(m.get("limits") or {})}}


class RedisMonitorWorker:
    """Samples Redis health, keeps the samples, logs what starts and ends."""

    def __init__(self, redis_url: str = None, interval_seconds: float = None, keep_hours: float = None,
                 worker_id: Optional[str] = None, config_manager: ConfigurationManager = None,
                 limits: Optional[Dict[str, Any]] = None, **_ignored):
        self.config_manager = config_manager or ConfigurationManager(config_file="gleitzeit.yaml")
        settings = monitoring_settings(self.config_manager)
        self.interval = float(interval_seconds or settings["interval_seconds"])
        self.keep_hours = float(keep_hours or settings["keep_hours"])
        self.limits = {**settings["limits"], **(limits or {})}
        self.redis_url = redis_url or self.config_manager.get_redis_url()
        # one per machine: the id names the machine (leader election compares it -
        # a shared "redis-monitor" made every machine's monitor the leader)
        self.worker_id = worker_id or worker_registry.make_worker_id("redis_monitor", 0)
        self.started_at = datetime.utcnow().isoformat()
        self.redis: Optional[aioredis.Redis] = None
        self.running = False
        self.leader_election: Optional[LeaderElection] = None
        self.leader_ttl = 30
        self.heartbeat_interval = 30
        self.previous: Optional[Dict[str, Any]] = None
        self.unreachable_since: Optional[float] = None

    @property
    def keep_samples(self) -> int:
        return max(10, int(self.keep_hours * 3600 / self.interval))

    async def initialize(self):
        self.redis = aioredis.from_url(self.redis_url)
        self.leader_election = LeaderElection(self.redis, default_sharding.get_global_key("redis_monitor:leader"),
                                              self.worker_id, self.leader_ttl)
        logger.info(f"Redis monitor: every {self.interval:.0f} s, samples kept {self.keep_hours:.0f} h")

    async def run_once(self) -> Optional[Dict[str, Any]]:
        """One look: sample, assess, record. None while Redis cannot be reached."""
        try:
            s = await redis_health.sample(self.redis)
        except UNREACHABLE as e:
            if self.unreachable_since is None:
                self.unreachable_since = time.time()
                logger.error(f"Redis unreachable: {e} - will record the outage once it is back")
            return None
        if self.unreachable_since is not None:
            gone = time.time() - self.unreachable_since
            since = datetime.utcfromtimestamp(self.unreachable_since).isoformat(timespec="seconds")
            self.unreachable_since = None
            logger.warning(f"Redis reachable again after {gone:.0f} s")
            await redis_health.log(self.redis, "ERROR",
                                   f"Redis was unreachable for {gone:.0f} s (since {since}, seen by the Redis monitor)",
                                   {"condition": "unreachable", "seconds": round(gone)})
        found = redis_health.assess(s, self.previous, self.limits)
        changes = await redis_health.record(self.redis, s, found, keep=self.keep_samples)
        self.previous = s
        if changes["started"] or changes["ended"]:
            logger.info(f"Redis conditions started {changes['started']}, ended {changes['ended']}")
        return s

    async def monitor_loop(self):
        while self.running:
            try:
                if self.leader_election and self.leader_election.is_leader:
                    await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"Redis monitor: {e}", exc_info=True)
            await asyncio.sleep(self.interval)

    async def heartbeat_loop(self):
        while self.running:
            try:
                await worker_registry.heartbeat(self.redis, "redis_monitor", self.worker_id, self.started_at)
            except asyncio.CancelledError:
                raise
            except UNREACHABLE:
                pass                                  # run_once reports the outage
            except Exception as e:
                logger.error(f"Heartbeat: {e}")
            await asyncio.sleep(self.heartbeat_interval)

    async def leader_election_loop(self):
        while self.running:
            try:
                status = await self.leader_election.try_elect()
                if status == LeaderStatus.BECAME_LEADER:
                    logger.info(f"Redis monitor {self.worker_id} leads")
                elif status == LeaderStatus.LOST_LEADERSHIP:
                    logger.warning(f"Redis monitor {self.worker_id} no longer leads")
            except asyncio.CancelledError:
                raise
            except UNREACHABLE:
                pass
            except Exception as e:
                logger.error(f"Leader election: {e}")
            await asyncio.sleep(self.leader_ttl // 3)

    async def start(self):
        self.running = True
        try:
            await self.initialize()
            await asyncio.gather(self.leader_election_loop(), self.monitor_loop(), self.heartbeat_loop())
        except asyncio.CancelledError:
            pass
        finally:
            await self.cleanup()

    async def cleanup(self):
        self.running = False
        try:
            if self.leader_election and self.leader_election.is_leader:
                await self.leader_election.release()
        except Exception:
            pass
        if self.redis:
            try:
                await worker_registry.unregister(self.redis, "redis_monitor", self.worker_id)
            except Exception:
                pass
            await self.redis.aclose()

    async def stop(self):
        self.running = False


async def main():
    parser = argparse.ArgumentParser(description="Gleitzeit Redis monitor")
    parser.add_argument("--redis-url", default=None, help="Redis URL (default: REDIS_URL / gleitzeit.yaml)")
    parser.add_argument("--interval", "--check-interval", dest="interval", type=float, default=None,
                        help="seconds between looks (default: redis.monitoring.interval_seconds, 30)")
    parser.add_argument("--keep-hours", type=float, default=None,
                        help="hours of samples kept (default: redis.monitoring.keep_hours, 48)")
    parser.add_argument("--retention", type=int, default=None, help=argparse.SUPPRESS)   # before 0.5.3
    parser.add_argument("--worker-id", default=None, help="default: redis_monitor-0@<this machine>")
    parser.add_argument("--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    parser.add_argument("--config", default="gleitzeit.yaml")
    args = parser.parse_args()
    logging.basicConfig(level=getattr(logging, args.log_level),
                        format='%(asctime)s - %(name)s - %(levelname)s - %(message)s')
    worker = RedisMonitorWorker(redis_url=args.redis_url, interval_seconds=args.interval,
                                keep_hours=args.keep_hours, worker_id=args.worker_id,
                                config_manager=ConfigurationManager(config_file=args.config))

    def on_signal(sig, frame):
        asyncio.get_event_loop().create_task(worker.stop())
    signal.signal(signal.SIGINT, on_signal)
    signal.signal(signal.SIGTERM, on_signal)
    try:
        await worker.start()
    except Exception as e:
        logger.error(f"Redis monitor failed: {e}", exc_info=True)
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())
