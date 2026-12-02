"""Voice Call Session and Concurrency Manager.

Tracks:
- In-memory active call state (history, stream SID, agent/org IDs)
- Redis live concurrent call slots per organization
- Max 8-turn conversation sliding window
"""

import json
import logging
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional
from redis.asyncio import Redis

logger = logging.getLogger(__name__)


@dataclass
class CallSession:
    call_id: str
    org_id: str
    agent_id: str
    stream_sid: Optional[str] = None
    system_prompt: str = "You are a helpful and polite voice assistant."
    history: List[Dict[str, str]] = field(default_factory=list)
    metadata: Dict[str, Any] = field(default_factory=dict)

    def add_user_message(self, text: str, max_turns: int = 8) -> None:
        """Append user speech and trim history window."""
        self.history.append({"role": "user", "content": text})
        self._trim_history(max_turns)

    def add_assistant_message(self, text: str, max_turns: int = 8) -> None:
        """Append assistant speech and trim history window."""
        self.history.append({"role": "assistant", "content": text})
        self._trim_history(max_turns)

    def _trim_history(self, max_turns: int) -> None:
        # Keep at most max_turns * 2 messages (user + assistant pairs)
        max_messages = max_turns * 2
        if len(self.history) > max_messages:
            self.history = self.history[-max_messages:]


class SessionManager:
    """Manages Redis concurrency slots and call TTL."""

    @staticmethod
    def _slot_key(org_id: str) -> str:
        return f"org:{org_id}:live_calls"

    @classmethod
    async def acquire_slot(
        cls,
        redis: Redis,
        org_id: str,
        call_id: str,
        max_concurrent: int = 40,
        ttl_seconds: int = 7200,
    ) -> bool:
        """Acquire a concurrent call slot using a Redis Set.
        
        Returns True if acquired within limit, False if quota exceeded.
        """
        key = cls._slot_key(org_id)
        current_count = await redis.scard(key)
        if current_count >= max_concurrent:
            logger.warning(
                "Org %s exceeded max concurrent calls (%d/%d)",
                org_id,
                current_count,
                max_concurrent,
            )
            return False

        await redis.sadd(key, call_id)
        # Keep TTL refreshed so orphaned calls expire if server restarts
        await redis.expire(key, ttl_seconds)
        return True

    @classmethod
    async def release_slot(
        cls,
        redis: Redis,
        org_id: str,
        call_id: str,
    ) -> None:
        """Release the call slot upon call termination."""
        key = cls._slot_key(org_id)
        await redis.srem(key, call_id)
