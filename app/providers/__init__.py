from .base import DataProvider, MarketSnapshot, SymbolData, IndexData, OptionChain  # noqa: F401

import logging

log = logging.getLogger(__name__)


class FallbackProvider(DataProvider):
    """Upstox first; on a whole-refresh failure, synthetic mock data clearly labelled `mock_fallback`.
    Only used when UPSTOX_FALLBACK_TO_MOCK=true. Per-symbol Upstox failures are never filled with mock
    data (the symbol is reported as errored instead), so live and synthetic data never mix."""
    name = "upstox"

    def __init__(self, primary: DataProvider, fallback: DataProvider):
        self.primary, self.fallback = primary, fallback
        self.fallback_reason = None

    def get_snapshot(self) -> MarketSnapshot:
        try:
            snap = self.primary.get_snapshot()
            self.fallback_reason = None
            return snap
        except Exception as exc:  # noqa: BLE001
            self.fallback_reason = f"{type(exc).__name__}: {exc}"
            log.warning("Upstox refresh failed, serving MOCK fallback data: %s", self.fallback_reason)
            snap = self.fallback.get_snapshot()
            snap.source = "mock_fallback"
            snap.meta.update({"market_status": "fallback", "fallback_reason": self.fallback_reason,
                              "data_label": "MOCK FALLBACK — synthetic data, Upstox failed: " + self.fallback_reason[:160]})
            return snap

    def status(self):
        st = dict(self.primary.status())
        st["fallback_to_mock"] = True
        st["fallback_active"] = self.fallback_reason is not None
        st["fallback_reason"] = self.fallback_reason
        return st

    def close(self):
        self.primary.close()


def make_provider(settings, **upstox_kwargs):
    """Factory: pick the provider from DATA_PROVIDER (DATA_MODE is an alias)."""
    if settings.provider == "upstox":
        from .upstox import UpstoxProvider
        up = UpstoxProvider(settings, **upstox_kwargs)
        if settings.UPSTOX_FALLBACK_TO_MOCK:
            from .mock import MockProvider
            return FallbackProvider(up, MockProvider(settings))
        return up
    from .mock import MockProvider
    return MockProvider(settings)
