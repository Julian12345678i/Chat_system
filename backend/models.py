"""Plain data containers shared by the database and chat layers."""
from dataclasses import dataclass, asdict


@dataclass
class ChatMessage:
    id: str
    sender: str
    recipient: str
    text: str
    timestamp: str  # ISO-8601 UTC

    def to_dict(self):
        return asdict(self)
