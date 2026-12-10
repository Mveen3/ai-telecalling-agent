"""The asynchronous text message channel (SMS/WhatsApp style) between Marico's AI assistant and retailers.

Modules:
* ``config``: limits and switches (outreach interval, per-round cap, cooldown, idle limit, input bounds);
* ``store``: every message persisted as a ``TextMessage`` record; threads rebuilt from the database;
* ``service``: threads driven by one dialogue-engine session each (same rules as a call), replies at once with the
  thread's context, the channel-level STOP keyword, idle closing and one outreach round;
* ``outreach``: the planner-ranked candidate list and the background scheduler.

The web layer (``telecaller.web.messages``) exposes it as console and phone endpoints and pushes every new message
to the consoles and the retailer's phone. See docs/design/MESSAGING.md and docs/adr/0025-text-message-channel.md.
"""

from telecaller.messaging.config import MessagingConfig
from telecaller.messaging.outreach import OutreachScheduler, rank_candidates
from telecaller.messaging.service import MessagingError, MessagingService, TurnResult, is_stop_keyword

__all__ = ["MessagingConfig", "MessagingError", "MessagingService", "OutreachScheduler", "TurnResult",
           "is_stop_keyword", "rank_candidates"]
