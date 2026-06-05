"""Lightweight in-process bus so agents can pass structured payloads to each other."""

from __future__ import annotations

from typing import Any


class AgentBus:
    def __init__(self) -> None:
        self._topics: dict[str, Any] = {}

    def publish(self, topic: str, payload: Any) -> None:
        self._topics[topic] = payload

    def get(self, topic: str) -> Any:
        return self._topics.get(topic)

    def require(self, topic: str) -> Any:
        if topic not in self._topics:
            raise KeyError(f"Missing bus topic '{topic}' — upstream agent did not publish.")
        return self._topics[topic]
