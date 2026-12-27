"""Multi-tier Soulseek P2P search resolver with early bailout and PUT buffer flush."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field

from cadence_gateway.soulseek.client import SlskdClient
from cadence_gateway.soulseek.matcher import (
    MatchCriteria,
    ScoredSoulseekFile,
    SoulseekFile,
    score_and_filter_results,
)
from cadence_gateway.soulseek.sanitizer import extract_collaborators, generate_query_tiers

logger = logging.getLogger(__name__)

MAX_POLLS = 14
POLL_INTERVAL_SEC = 0.6
EARLY_DROP_POLL = 4    # ~2.4s -> escalate immediately when responseCount == 0
FINALIZE_POLL = 5      # ~3.0s -> PUT /searches/{id} flushes buffered peer files


@dataclass
class EscalationStep:
    tier: int
    tier_name: str
    query: str
    duration_ms: float
    reason: str


@dataclass
class ResolveResult:
    tier_used: int
    tier_name: str
    search_query: str
    files: list[SoulseekFile]
    total_responses: int
    duration_ms: float
    escalations: list[EscalationStep] = field(default_factory=list)


class SoulseekResolver:
    """Runs 5-tier cascading searches against slskd and returns ranked candidates."""

    def __init__(
        self,
        client: SlskdClient,
        *,
        poll_interval_sec: float = POLL_INTERVAL_SEC,
        early_drop_poll: int = EARLY_DROP_POLL,
        finalize_poll: int = FINALIZE_POLL,
        max_polls: int = MAX_POLLS,
    ) -> None:
        self.client = client
        self.poll_interval_sec = poll_interval_sec
        self.early_drop_poll = early_drop_poll
        self.finalize_poll = finalize_poll
        self.max_polls = max_polls

    async def resolve_track(
        self,
        *,
        artist: str,
        title: str,
        album: str | None = None,
        duration_seconds: int | None = None,
    ) -> ResolveResult:
        t0 = time.perf_counter()
        criteria = MatchCriteria(
            artist=artist,
            title=title,
            album=album,
            duration_seconds=duration_seconds,
            collaborators=extract_collaborators(title, artist),
        )
        tiers = generate_query_tiers(artist=artist, title=title, album=album)
        escalations: list[EscalationStep] = []

        for tier in tiers:
            tier_t0 = time.perf_counter()
            search_id: str | None = None
            try:
                search_id = await self.client.start_search(tier.query)
            except Exception as exc:
                escalations.append(
                    EscalationStep(
                        tier=tier.tier,
                        tier_name=tier.name,
                        query=tier.query,
                        duration_ms=(time.perf_counter() - tier_t0) * 1000.0,
                        reason=f"start_search failed: {exc}",
                    )
                )
                continue

            qualifying: list[ScoredSoulseekFile] = []
            last_responses = 0
            last_files_len = 0
            finalized = False

            try:
                for poll in range(self.max_polls):
                    await asyncio.sleep(self.poll_interval_sec)
                    try:
                        state = await self.client.get_search_state(search_id)
                        last_responses = state.response_count
                        last_files_len = len(state.files)

                        # Early bailout after ~2.4s when Soulseek server returns 0 peer responses
                        if poll >= self.early_drop_poll and state.response_count == 0:
                            break

                        if state.files:
                            qualifying = score_and_filter_results(state.files, criteria, tier.tier)
                            if (
                                any(item.file.is_lossless for item in qualifying)
                                or len(qualifying) >= 4
                                or state.is_complete
                            ):
                                break
                        elif not finalized and poll >= self.finalize_poll and state.response_count > 0:
                            # PUT finalizes search and flushes buffered peer files into /responses
                            finalized = True
                            await self.client.finalize_search(search_id)
                            await asyncio.sleep(min(self.poll_interval_sec, 0.55))
                            flushed = await self.client.get_search_state(search_id)
                            last_responses = flushed.response_count
                            last_files_len = len(flushed.files)
                            if flushed.files:
                                qualifying = score_and_filter_results(flushed.files, criteria, tier.tier)
                                if qualifying:
                                    break
                    except Exception as exc:
                        logger.debug("slskd poll error on tier %s: %s", tier.tier, exc)
            finally:
                if search_id:
                    await self.client.stop_search(search_id)

            if qualifying:
                return ResolveResult(
                    tier_used=tier.tier,
                    tier_name=tier.name,
                    search_query=tier.query,
                    files=[item.file for item in qualifying],
                    total_responses=last_responses or len(qualifying),
                    duration_ms=(time.perf_counter() - t0) * 1000.0,
                    escalations=escalations,
                )

            reason = (
                "0 peer responses"
                if last_responses == 0
                else f"Received {last_files_len} files; none met relevance/duration rules"
            )
            escalations.append(
                EscalationStep(
                    tier=tier.tier,
                    tier_name=tier.name,
                    query=tier.query,
                    duration_ms=(time.perf_counter() - tier_t0) * 1000.0,
                    reason=reason,
                )
            )

        return ResolveResult(
            tier_used=-1,
            tier_name="Exhausted",
            search_query="",
            files=[],
            total_responses=0,
            duration_ms=(time.perf_counter() - t0) * 1000.0,
            escalations=escalations,
        )
