"""Speech-provider failover for a live call: when the primary STT fails, the backup takes over (E45).

Pipecat's ``ServiceSwitcher`` routes frames only to its active service and hands every error of that service to a
strategy. This module owns the strategy used for the speech-to-text switcher (Sarvam realtime first, Gemini
segmented second): which errors are worth leaving the primary for, and in which order to try the rest.

Decision: a custom strategy over Pipecat's ``ServiceSwitcherStrategyFailover``, because that one switches only when
the service is marked unusable, while a Sarvam socket that cannot connect stays "usable" (it keeps retrying in the
background, and audio sent meanwhile is lost); the backup must take over on the first sign the provider itself is
failing. It also never wraps around: a failed backup does not send the call back to the provider that just failed.

TTS failover is not done here: the dialogue processor, which TTS errors pass through on their way upstream, switches
the TTS itself because it must also say the interrupted line again (see ``channels/dialogue_processor.py``).
Must never: decide what the agent says, or switch on errors that say nothing about the provider's health.
REQ: E45.
"""

from __future__ import annotations

from loguru import logger
from pipecat.frames.frames import ErrorFrame
from pipecat.pipeline.service_switcher import ServiceSwitcherStrategyManual
from pipecat.processors.frame_processor import FrameProcessor
from pipecat.utils.errors import ErrorCategory

#: Error categories that say the provider itself is failing: unreachable, failing internally, out of quota, throttled,
#: or refusing the key or the request. ``UNKNOWN``, ``APPLICATION`` and ``CONTENT_FILTERED`` say nothing about its
#: health (e.g. one malformed message), so they never cost a failover unless the service also stops working.
FAILOVER_CATEGORIES = frozenset({
    ErrorCategory.CONNECTIVITY, ErrorCategory.SERVER, ErrorCategory.QUOTA, ErrorCategory.RATE_LIMIT,
    ErrorCategory.AUTHENTICATION, ErrorCategory.AUTHORIZATION, ErrorCategory.INVALID_REQUEST,
})


def warrants_failover(error: ErrorFrame, service: FrameProcessor) -> bool:
    """Whether an error from the active service should hand the call to the next provider.

    Args:
        error: The error the service reported (its category is set by Pipecat before it travels).
        service: The service that reported it.

    Returns:
        True when the service can no longer work, or the error's category is a provider-health category.
    """
    return (not service.is_usable) or error.category in FAILOVER_CATEGORIES


class SpeechFailoverStrategy(ServiceSwitcherStrategyManual):
    """Switch from the active speech service to the next usable one after a provider-health error; never back.

    The services keep the order given to the ``ServiceSwitcher`` (primary first). Manual switching
    (``ManuallySwitchServiceFrame``) still works, inherited from ``ServiceSwitcherStrategyManual``; listeners hear
    about every switch through the ``on_service_switched`` event, which the voice channel uses to flag the call for
    review and tell the console. REQ: E45.
    """

    async def handle_error(self, error: ErrorFrame) -> FrameProcessor | None:
        """Fail over from the active service when the error warrants it.

        Args:
            error: The error frame pushed by the active service.

        Returns:
            The newly active service, or None when the error does not warrant a switch or no later service can work
            (the error then travels on as usual).
        """
        failed = error.processor or self._active_service
        if failed is not self._active_service or not warrants_failover(error, failed):
            return None
        position = self._services.index(failed)
        for candidate in self._services[position + 1:]:
            if candidate.is_usable:
                logger.warning(f"speech failover: {failed.name} -> {candidate.name} after: {error.error}")
                return await self._set_active_if_available(candidate)
        logger.error(f"speech failover: no backup left after {failed.name} failed: {error.error}")
        return None
