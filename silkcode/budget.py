"""Spending caps for one conversation.

Config (all optional; 0 or missing means no cap):

    "budget": {"session_tokens": 500000, "session_usd": 2.0},
    "providers": {"deepseek": {"price": {"input": 0.27, "output": 1.10}}}

`price` is US dollars per million prompt (input) and completion (output)
tokens. Silk Code ships no prices: they change, and a wrong built-in price
would make the cap lie. Without a price the dollar cap cannot be checked, so
only the token cap applies.

Idea from PraisonAI's ExecutionConfig(max_budget=...) (MIT); no code copied.
"""

from __future__ import annotations

from dataclasses import dataclass

from .providers.base import Usage


def _number(value) -> float:
    try:
        number = float(value or 0)
    except (TypeError, ValueError):
        return 0.0
    return number if number > 0 else 0.0


@dataclass
class Budget:
    tokens: int = 0
    usd: float = 0.0
    price_input: float = 0.0   # USD per million prompt tokens
    price_output: float = 0.0  # USD per million completion tokens

    @classmethod
    def from_config(cls, config_data: dict, provider_cfg: dict) -> "Budget | None":
        caps = config_data.get("budget") or {}
        price = provider_cfg.get("price") or {}
        budget = cls(tokens=int(_number(caps.get("session_tokens"))),
                     usd=_number(caps.get("session_usd")),
                     price_input=_number(price.get("input")),
                     price_output=_number(price.get("output")))
        return budget if budget.tokens or budget.usd else None

    def cost(self, usage: Usage) -> float | None:
        if not (self.price_input or self.price_output):
            return None
        return (usage.prompt_tokens * self.price_input
                + usage.completion_tokens * self.price_output) / 1_000_000

    def exceeded(self, usage: Usage) -> str | None:
        """A sentence naming the cap that is used up, or None."""
        if self.tokens and usage.total_tokens >= self.tokens:
            return f"this conversation has used {usage.total_tokens:,} of its {self.tokens:,}-token budget"
        cost = self.cost(usage)
        if self.usd and cost is not None and cost >= self.usd:
            return f"this conversation has spent about ${cost:.2f} of its ${self.usd:.2f} budget"
        return None
