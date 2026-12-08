"""
Loki Exporter Worker

Reads logs from Redis and exports them to Grafana Loki for long-term storage.
This creates a hybrid logging architecture:
- Redis: Fast, in-memory, short-term (24-48 hours)
- Loki: Persistent, compressed, long-term storage

Architecture:
1. Polls Redis for new logs every few seconds
2. Batches logs and pushes to Loki
3. Tracks last processed timestamp to avoid duplicates
4. Handles backpressure and retries
5. Uses leader election to prevent duplicate exports (multiple instances safe)
"""

import asyncio
import json
import logging
import time
from typing import Dict, Any, List, Optional
from datetime import datetime, timedelta
import aiohttp
import redis.asyncio as aioredis

from ..core.config_manager import ConfigurationManager
from ..core.logging_mixin import LoggingMixin
from ..core.leader_election import LeaderElection, LeaderStatus
from ..core.sharding import default_sharding

logger = logging.getLogger(__name__)


class LokiExporterWorker:
    """
    Worker that exports logs from Redis to Loki.

    Runs continuously, polling Redis for new logs and pushing them to Loki
    in batches for efficient storage and retrieval.

    Features leader election to ensure only one instance exports logs,
    preventing duplicates in multi-instance deployments.
    """

    def __init__(
        self,
        redis_url: str,
        loki_url: str = "http://localhost:3100",
        batch_size: int = 100,
        poll_interval: int = 5,
        worker_id: str = "loki-exporter"
    ):
        self.redis_url = redis_url
        self.loki_url = loki_url.rstrip('/')
        self.batch_size = batch_size
        self.poll_interval = poll_interval
        self.worker_id = worker_id
        self.redis: Optional[aioredis.Redis] = None
        self.session: Optional[aiohttp.ClientSession] = None
        self.running = False

        # Leader election for multi-instance coordination
        self.leader_election: Optional[LeaderElection] = None
        self.leader_key = ""  # Will be set in initialize()
        self.leader_ttl = 30  # 30 second TTL with 10s heartbeat

        # Service registry heartbeat
        self.heartbeat_interval = 30  # Refresh every 30s (TTL is 60s)

        # Set up logging with standard Python logger
        self.logger = logging.getLogger(f"LokiExporter.{worker_id}")

    async def initialize(self):
        """Initialize Redis, HTTP connections, and leader election"""
        self.redis = await aioredis.from_url(
            self.redis_url,
            encoding="utf-8",
            decode_responses=True
        )
        self.session = aiohttp.ClientSession()

        # Initialize leader election using global key
        self.leader_key = default_sharding.get_global_key("loki_exporter:leader")
        self.leader_election = LeaderElection(
            self.redis,
            self.leader_key,
            self.worker_id,
            self.leader_ttl
        )

        self.logger.info(
            f"Loki exporter worker initialized "
            f"(loki_url={self.loki_url}, batch_size={self.batch_size}, "
            f"poll_interval={self.poll_interval}, leader_key={self.leader_key})"
        )

    async def shutdown(self):
        """Clean shutdown"""
        self.running = False

        # Release leadership if we have it
        if self.leader_election and self.leader_election.is_leader:
            await self.leader_election.release()
            self.logger.info(f"Released leadership for {self.worker_id}")

        if self.session:
            await self.session.close()
        if self.redis:
            await self.redis.close()

        self.logger.info("Loki exporter worker shutdown complete")

    async def _heartbeat_loop(self):
        """Service registry heartbeat loop to maintain registration"""
        self.logger.info(f"Starting service registry heartbeat for {self.worker_id}")

        while self.running:
            try:
                # Re-register in service registry to refresh TTL
                from datetime import datetime
                service_key = f"service:registry:{self.worker_id}"
                service_info = {
                    "worker_id": self.worker_id,
                    "worker_type": "loki_exporter",
                    "started_at": datetime.utcnow().isoformat(),
                    "mode": "native",
                    "last_heartbeat": datetime.utcnow().isoformat()
                }

                await self.redis.hset(service_key, mapping=service_info)
                await self.redis.expire(service_key, 60)  # 60s TTL

                self.logger.debug(f"Service registry heartbeat sent for {self.worker_id}")
                await asyncio.sleep(self.heartbeat_interval)

            except asyncio.CancelledError:
                self.logger.info("Heartbeat loop cancelled")
                raise
            except Exception as e:
                self.logger.error(f"Heartbeat error: {e}", exc_info=True)
                await asyncio.sleep(5)

    async def _leader_election_loop(self):
        """
        Participate in leader election for log export coordination.

        Only one Loki exporter across all instances will be the leader
        and perform actual log exports.
        """
        self.logger.info(f"Starting leader election loop for {self.worker_id}")

        while self.running:
            try:
                # Try to become/remain leader
                status = await self.leader_election.try_elect()

                if status == LeaderStatus.BECAME_LEADER:
                    self.logger.info(f"🎖️  LokiExporter {self.worker_id} BECAME LEADER")
                elif status == LeaderStatus.LOST_LEADERSHIP:
                    self.logger.warning(f"👥 LokiExporter {self.worker_id} LOST LEADERSHIP")
                elif status == LeaderStatus.STILL_LEADER:
                    self.logger.debug(f"LokiExporter {self.worker_id} still leader")
                else:  # NOT_LEADER
                    current_leader = await self.leader_election.get_current_leader()
                    self.logger.debug(
                        f"LokiExporter {self.worker_id} not leader "
                        f"(current leader: {current_leader})"
                    )

                # Heartbeat every 1/3 of TTL for safety
                await asyncio.sleep(self.leader_ttl // 3)

            except asyncio.CancelledError:
                self.logger.info("Leader election loop cancelled")
                raise
            except Exception as e:
                self.logger.error(f"Leader election error: {e}", exc_info=True)
                await asyncio.sleep(5)

    async def export_logs_to_loki(self, logs: List[Dict[str, Any]]) -> bool:
        """
        Export a batch of logs to Loki using the Push API.

        Loki expects logs in this format:
        {
          "streams": [
            {
              "stream": {"label1": "value1", "label2": "value2"},
              "values": [
                ["<unix_timestamp_ns>", "<log_line>"]
              ]
            }
          ]
        }
        """
        if not logs:
            return True

        # Group logs by label set (level, component, workflow_id)
        streams: Dict[str, Dict[str, Any]] = {}

        for log in logs:
            # Create label set for this log
            labels = {
                "level": log.get("level", "INFO").lower(),
                "component": log.get("component", "unknown"),
                "job": "gleitzeit",
            }

            # Add optional labels if present
            if log.get("workflow_id"):
                labels["workflow_id"] = log["workflow_id"]
            if log.get("task_id"):
                labels["task_id"] = log["task_id"]
            if log.get("operation"):
                labels["operation"] = log["operation"]

            # Create label string as key
            label_key = json.dumps(labels, sort_keys=True)

            # Initialize stream if needed
            if label_key not in streams:
                streams[label_key] = {
                    "stream": labels,
                    "values": []
                }

            # Convert timestamp to nanoseconds (Loki requirement)
            timestamp_ms = log.get("timestamp", int(time.time() * 1000))
            timestamp_ns = str(timestamp_ms * 1_000_000)  # ms to ns

            # Create log line with full context
            log_line = json.dumps({
                "message": log.get("message", ""),
                "log_id": log.get("log_id", ""),
                "metadata": log.get("metadata", {}),
                "error_type": log.get("error_type"),
                "stack_trace": log.get("stack_trace")
            })

            streams[label_key]["values"].append([timestamp_ns, log_line])

        # Prepare Loki payload
        payload = {
            "streams": list(streams.values())
        }

        # Push to Loki
        try:
            async with self.session.post(
                f"{self.loki_url}/loki/api/v1/push",
                json=payload,
                headers={"Content-Type": "application/json"},
                timeout=aiohttp.ClientTimeout(total=10)
            ) as resp:
                if resp.status == 204:
                    self.logger.debug(f"Successfully exported {len(logs)} logs to Loki")
                    return True
                else:
                    error_text = await resp.text()
                    self.logger.warning(f"Loki returned status {resp.status}: {error_text}")
                    return False
        except Exception as e:
            self.logger.error(f"Failed to export logs to Loki: {e}", exc_info=True)
            return False

    # The exporter reads the log streams (core/stateless_log_service.py) through
    # a consumer group: Redis keeps its position, a line is acknowledged only
    # after Loki accepted it, and a new leader (the same consumer name) takes
    # over what the previous one read but did not acknowledge. (It used to
    # keep a timestamp in memory - lost on restart - and fetched only the
    # newest batch after it: more new lines than a batch were skipped.)
    GROUP = "loki"
    CONSUMER = "exporter"

    async def _read_stream(self, key: str) -> List[tuple]:
        """Entries of one stream to export: first those read but not
        acknowledged (a failed push, a previous leader), then new ones."""
        from redis.exceptions import ResponseError
        try:
            for start in ("0", ">"):
                reply = await self.redis.xreadgroup(self.GROUP, self.CONSUMER, {key: start},
                                                    count=self.batch_size)
                read = [e for _, batch in (reply or []) for e in batch]
                gone = [entry_id for entry_id, fields in read if not fields]
                if gone:
                    # trimmed (older than the retention) before they were exported:
                    # lost to Loki - acknowledged, so they leave the pending list
                    await self.redis.xack(key, self.GROUP, *gone)
                    self.logger.warning(f"{len(gone)} log lines of {key} were trimmed before export")
                entries = [e for e in read if e[1]]
                if entries:
                    return entries
            return []
        except ResponseError as e:
            if "NOGROUP" not in str(e):
                raise
            # the stream is new or expired: export what it holds from the start
            await self.redis.xgroup_create(key, self.GROUP, id="0", mkstream=True)
            return []

    async def export_stream(self, key: str) -> int:
        """Export one stream's pending and new lines; returns how many."""
        from ..core.stateless_log_service import _entry
        entries = await self._read_stream(key)
        if not entries:
            return 0
        logs = [_entry(fields) for _, fields in entries]
        if not await self.export_logs_to_loki(logs):
            return 0                                   # not acknowledged: read again next time
        await self.redis.xack(key, self.GROUP, *[entry_id for entry_id, _ in entries])
        return len(logs)

    async def export_level(self, level: str):
        """Export every shard's stream of a level."""
        from ..core.stateless_log_service import level_key
        try:
            exported = 0
            for shard in range(default_sharding.num_shards):
                exported += await self.export_stream(level_key(shard, level))
            if exported:
                self.logger.info(f"Exported {exported} {level} log lines to Loki")
        except Exception as e:
            self.logger.error(f"Error exporting {level} logs: {e}", exc_info=True)

    async def run(self):
        """
        Main worker loop with leader election.

        Only the leader instance will export logs to prevent duplicates.
        Follower instances will wait and be ready for failover.
        """
        await self.initialize()
        self.running = True

        self.logger.info(f"Loki exporter worker started (worker_id={self.worker_id})")

        levels = ["DEBUG", "INFO", "WARNING", "ERROR"]

        # Start leader election and heartbeat tasks
        election_task = asyncio.create_task(self._leader_election_loop())
        heartbeat_task = asyncio.create_task(self._heartbeat_loop())

        try:
            while self.running:
                try:
                    # Only export if we're the leader
                    if self.leader_election and self.leader_election.is_leader:
                        # Export each level
                        for level in levels:
                            await self.export_level(level)
                    else:
                        # Not leader - just wait and be ready for failover
                        current_leader = await self.leader_election.get_current_leader() if self.leader_election else "unknown"
                        self.logger.debug(
                            f"Standby mode - not leader. Current leader: {current_leader}"
                        )

                    # Wait before next poll
                    await asyncio.sleep(self.poll_interval)

                except asyncio.CancelledError:
                    self.logger.info("Loki exporter received cancellation signal")
                    break
                except Exception as e:
                    self.logger.error(f"Unexpected error in Loki exporter loop: {e}", exc_info=True)
                    await asyncio.sleep(self.poll_interval)

        finally:
            # Cleanup
            election_task.cancel()
            heartbeat_task.cancel()
            try:
                await asyncio.gather(election_task, heartbeat_task, return_exceptions=True)
            except asyncio.CancelledError:
                pass

            await self.shutdown()


async def main():
    """Entry point for running the Loki exporter as a standalone worker"""
    import argparse

    parser = argparse.ArgumentParser(description="Gleitzeit Loki Exporter Worker")
    parser.add_argument("--redis-url", default="redis://localhost:6379", help="Redis URL")
    parser.add_argument("--loki-url", default="http://localhost:3100", help="Loki URL")
    parser.add_argument("--batch-size", type=int, default=100, help="Batch size for export")
    parser.add_argument("--poll-interval", type=int, default=5, help="Polling interval in seconds")
    parser.add_argument("--worker-id", default="loki-exporter", help="Worker ID")

    args = parser.parse_args()

    # Configure logging
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
    )

    # Create and run worker
    worker = LokiExporterWorker(
        redis_url=args.redis_url,
        loki_url=args.loki_url,
        batch_size=args.batch_size,
        poll_interval=args.poll_interval,
        worker_id=args.worker_id
    )

    try:
        await worker.run()
    except KeyboardInterrupt:
        logger.info("Received interrupt signal, shutting down...")
        await worker.shutdown()


if __name__ == "__main__":
    asyncio.run(main())
