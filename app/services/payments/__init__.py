from app.core.config import settings
from app.services.payments.base import (
    CheckoutResult,
    PaymentProvider,
    ProviderNotSupported,
    VerifiedEvent,
)
from app.services.payments.manual import ManualProvider

# name → provider. Stripe (1.31) adds one entry here.
_PROVIDERS: dict[str, PaymentProvider] = {"manual": ManualProvider()}


def get_provider(name: str | None = None) -> PaymentProvider:
    key = name or settings.payment_provider
    try:
        return _PROVIDERS[key]
    except KeyError:
        raise ProviderNotSupported(f"unknown payment provider {key!r}") from None


__all__ = [
    "CheckoutResult",
    "PaymentProvider",
    "ProviderNotSupported",
    "VerifiedEvent",
    "get_provider",
]
