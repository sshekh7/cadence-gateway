"""Optional Soulseek (slskd) add-on, P2P resolver, mutagen ingestor, and watchdog."""

from cadence_gateway.soulseek.client import SlskdClient
from cadence_gateway.soulseek.ingestor import LibraryIngestor
from cadence_gateway.soulseek.manager import SlskdProcessManager
from cadence_gateway.soulseek.matcher import MatchCriteria, SoulseekFile, score_and_filter_results
from cadence_gateway.soulseek.resolver import SoulseekResolver
from cadence_gateway.soulseek.sanitizer import generate_query_tiers
from cadence_gateway.soulseek.watchdog import AcquisitionWatchdog

__all__ = [
    "AcquisitionWatchdog",
    "LibraryIngestor",
    "MatchCriteria",
    "SlskdClient",
    "SlskdProcessManager",
    "SoulseekFile",
    "SoulseekResolver",
    "generate_query_tiers",
    "score_and_filter_results",
]
