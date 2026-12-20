"""Provider selection, bundling, and shared broker sessions for AutoTick."""

from autotick.providers.brokers.simulated import (
    SimulatedAccountProvider,
    SimulatedExecutionProvider,
    SimulatedMarketDataProvider,
    SimulatedSession,
)
from autotick.providers.factory import ModeMapping, ProviderBundle, ProviderFactory
from autotick.providers.historical import HistoricalProvider
from autotick.providers.session_pool import (
    BrokerAuthenticationError,
    BrokerConnectionError,
    BrokerError,
    BrokerSession,
    BrokerWriteUncertainError,
    SessionPool,
)

__all__ = [
    "BrokerAuthenticationError",
    "BrokerConnectionError",
    "BrokerError",
    "BrokerSession",
    "BrokerWriteUncertainError",
    "HistoricalProvider",
    "ModeMapping",
    "ProviderBundle",
    "ProviderFactory",
    "SessionPool",
    "SimulatedAccountProvider",
    "SimulatedExecutionProvider",
    "SimulatedMarketDataProvider",
    "SimulatedSession",
]
