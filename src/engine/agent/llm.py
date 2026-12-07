from __future__ import annotations

import json
import logging

import anthropic

from engine.agent.brief import BriefFacts, ungrounded_numbers
from engine.agent.fallback import RuleBasedBriefWriter
from engine.agent.models import DispatchBrief

logger = logging.getLogger(__name__)

_SYSTEM = """You write operational dispatch briefs for a freight network control centre.
You receive a JSON object of facts computed by an optimisation solver. Rules:
- Use only figures that appear in the facts. Do not calculate, round differently,
  estimate or infer any number.
- Output plain text, no markdown, no emojis.
- First line: a headline under 110 characters.
- Then one paragraph of at most four sentences for the duty manager.
- Then a line containing only ACTIONS, followed by one action per line, each starting
  with a waybill number or fleet unit identifier from the facts."""


class ClaudeBriefWriter:
    """Narrates solver facts with Claude; falls back to the rule engine on any failure.

    The model never sees a request to compute anything. Drafts that cite a number
    absent from the facts payload are rejected.
    """

    name = "claude"

    def __init__(
        self,
        api_key: str,
        model: str,
        timeout_seconds: float,
        fallback: RuleBasedBriefWriter | None = None,
    ) -> None:
        self._client = anthropic.AsyncAnthropic(
            api_key=api_key, timeout=timeout_seconds, max_retries=1
        )
        self._model = model
        self._fallback = fallback or RuleBasedBriefWriter()

    async def write(self, facts: BriefFacts) -> DispatchBrief:
        try:
            text = await self._complete(facts)
        except anthropic.APIConnectionError as exc:
            logger.warning("brief model unreachable, using rule engine: %s", exc)
            return self._fallback.compose(facts)
        except anthropic.APIStatusError as exc:
            logger.warning("brief model returned HTTP %s, using rule engine", exc.status_code)
            return self._fallback.compose(facts)
        if text is None:
            return self._fallback.compose(facts)

        stray = ungrounded_numbers(text, facts)
        if stray:
            logger.warning("brief draft cited ungrounded figures %s, using rule engine", stray)
            return self._fallback.compose(facts)
        return _parse(text, f"{self.name}:{self._model}")

    async def _complete(self, facts: BriefFacts) -> str | None:
        response = await self._client.beta.messages.create(
            model=self._model,
            max_tokens=1500,
            system=_SYSTEM,
            messages=[{"role": "user", "content": json.dumps(facts.model_dump(), default=str)}],
            output_config={"effort": "low"},
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        )
        if response.stop_reason == "refusal":
            logger.warning("brief model declined the request, using rule engine")
            return None
        text = "".join(block.text for block in response.content if block.type == "text").strip()
        return text or None


def _parse(text: str, generated_by: str) -> DispatchBrief:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    headline = lines[0][:160]
    body_lines: list[str] = []
    actions: list[str] = []
    in_actions = False
    for line in lines[1:]:
        if line.upper().rstrip(":") == "ACTIONS":
            in_actions = True
            continue
        (actions if in_actions else body_lines).append(line.lstrip("-* ").strip())
    return DispatchBrief(
        headline=headline, body=" ".join(body_lines), actions=actions, generated_by=generated_by
    )
