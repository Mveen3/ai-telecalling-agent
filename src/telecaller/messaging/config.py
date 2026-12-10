"""Limits and switches of the text message channel (outreach cadence, cooldown, idle limit, input bounds).

What this module owns: ``MessagingConfig``, one frozen object with every number the channel uses, read once when the
web app is built. Values come from three places, last one wins:

1. the defaults below (each with the reason it was chosen);
2. an optional ``messaging`` section in ``config/settings.yaml`` (read with ``getattr`` so the channel works before
   that section exists): ``outreach_enabled``, ``outreach_interval_min``, ``outreach_max_per_round``,
   ``outreach_cooldown_h``, ``idle_limit_h``, ``max_text_chars``, ``device_messages_per_minute``;
3. environment variables for operators and tests: ``MESSAGING_OUTREACH`` (``on``/``off``),
   ``MESSAGING_OUTREACH_INTERVAL_MIN`` and ``MESSAGING_OUTREACH_MAX_PER_ROUND`` (a short interval makes outreach
   visible in a live demo without editing files).

What it must never do: read secrets, or reach the network.
REQ: MSG-05 (proactive outreach cadence), MSG-06 (thread lifecycle limits).
"""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any

log = logging.getLogger("telecaller.messaging.config")

#: Environment switch for the outreach scheduler: "off", "0", "false" or "no" disables it (tests, rehearsals).
OUTREACH_ENV = "MESSAGING_OUTREACH"
#: Environment override of the outreach interval in minutes (e.g. ``2`` during a live demo).
INTERVAL_ENV = "MESSAGING_OUTREACH_INTERVAL_MIN"
#: Environment override of the most retailers messaged in one outreach round.
MAX_PER_ROUND_ENV = "MESSAGING_OUTREACH_MAX_PER_ROUND"
#: Values of ``MESSAGING_OUTREACH`` that switch the scheduler off.
OFF_VALUES = frozenset({"off", "0", "false", "no"})


@dataclass(frozen=True)
class MessagingConfig:
    """Every limit of the text message channel.

    Attributes:
        outreach_enabled: Whether the background outreach scheduler runs at all.
        outreach_interval_s: Seconds between outreach rounds; the first round runs one interval after start-up.
        outreach_max_per_round: Most retailers messaged in one round.
        outreach_cooldown_s: A retailer with any thread active in this period gets no new proactive message.
        idle_limit_s: A thread with no message for this long is closed; the next message starts a new thread.
        max_text_chars: Longest message a retailer (or the console, typing as the retailer) may send.
        device_messages_per_minute: Most messages one retailer phone may send per minute (cost guard).
        max_live_threads: Most threads whose engine session is kept in memory (closed ones are dropped first).
    """

    outreach_enabled: bool = True
    # Decision: every 30 minutes over a once-a-day batch, because "about to run out" changes during the day as orders
    # and stock move, while the per-round cap and the 24 h cooldown keep any retailer from being messaged often.
    outreach_interval_s: float = 30 * 60
    # Decision: three retailers per round over the whole plan at once, because each proactive message can start a
    # conversation that runs LLM turns; a small batch keeps cost and console activity steady (about 144 a day).
    outreach_max_per_round: int = 3
    # Decision: a 24 h cooldown over the planner's two-day call gap alone, because a text is lighter than a call but
    # two unsolicited messages in one day would still feel like spam to a shop owner.
    outreach_cooldown_s: float = 24 * 3600
    # Decision: a 24 h idle limit over a few minutes (a call's silence limit), because a shopkeeper answers a text
    # between customers, often hours later, and the conversation must still be the same one (cart, open question).
    idle_limit_s: float = 24 * 3600
    max_text_chars: int = 1000
    device_messages_per_minute: int = 20
    max_live_threads: int = 500

    @classmethod
    def load(cls, settings: Any = None, env: Mapping[str, str] | None = None) -> MessagingConfig:
        """Build the configuration from the defaults, the optional settings section and the environment.

        Args:
            settings: Project settings (``telecaller.config.Settings``); its ``messaging`` attribute is optional.
            env: Environment mapping (default ``os.environ``).

        Returns:
            The configuration.
        """
        env = os.environ if env is None else env
        cfg = cls()
        section = getattr(settings, "messaging", None) if settings is not None else None
        if section is not None:
            cfg = cfg._with_section(section)
        switch = env.get(OUTREACH_ENV, "").strip().lower()
        if switch:
            cfg = replace(cfg, outreach_enabled=switch not in OFF_VALUES)
        interval = _number(env.get(INTERVAL_ENV), INTERVAL_ENV)
        if interval is not None and interval > 0:
            cfg = replace(cfg, outreach_interval_s=interval * 60)
        per_round = _number(env.get(MAX_PER_ROUND_ENV), MAX_PER_ROUND_ENV)
        if per_round is not None and per_round >= 0:
            cfg = replace(cfg, outreach_max_per_round=int(per_round))
        return cfg

    def _with_section(self, section: Any) -> MessagingConfig:
        """Apply the fields present in a ``messaging`` settings section (missing fields keep their defaults).

        Args:
            section: An object or mapping with any of the documented keys.

        Returns:
            The updated configuration.
        """
        def get(name: str) -> Any:
            """One field of the section, or None when absent.

            Args:
                name: Field name.

            Returns:
                The value or None.
            """
            return section.get(name) if isinstance(section, Mapping) else getattr(section, name, None)

        changes: dict[str, Any] = {}
        if (value := get("outreach_enabled")) is not None:
            changes["outreach_enabled"] = bool(value)
        if (value := get("outreach_interval_min")) is not None:
            changes["outreach_interval_s"] = float(value) * 60
        if (value := get("outreach_max_per_round")) is not None:
            changes["outreach_max_per_round"] = int(value)
        if (value := get("outreach_cooldown_h")) is not None:
            changes["outreach_cooldown_s"] = float(value) * 3600
        if (value := get("idle_limit_h")) is not None:
            changes["idle_limit_s"] = float(value) * 3600
        if (value := get("max_text_chars")) is not None:
            changes["max_text_chars"] = int(value)
        if (value := get("device_messages_per_minute")) is not None:
            changes["device_messages_per_minute"] = int(value)
        return replace(self, **changes)


def _number(raw: str | None, name: str) -> float | None:
    """Parse a numeric environment value; a malformed one is logged and ignored (the default stays).

    Args:
        raw: The raw value, or None when unset.
        name: Variable name (for the log line).

    Returns:
        The number, or None.
    """
    if raw is None or not raw.strip():
        return None
    try:
        return float(raw)
    except ValueError:
        log.warning("ignoring %s=%r: not a number", name, raw)
        return None
