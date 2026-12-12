"""PaymentProvider interface (1.36).

Every way of taking money for a block pack implements this. Today the only
implementation is ManualProvider (an admin marks the order paid after the
money arrived off-platform). Stripe (1.31) is one more class here plus a
webhook route that calls handle_webhook() and then the same
app.services.payments.orders.mark_order_paid() the admin route uses — the
ledger write never lives in a provider.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal, Protocol

from app.models.pack import PackOrder


@dataclass(frozen=True)
class CheckoutResult:
    # The provider's own id for this checkout (Stripe: the session id).
    provider_ref: str | None
    # Where to send the buyer to pay. None = no hosted checkout (manual).
    redirect_url: str | None


@dataclass(frozen=True)
class VerifiedEvent:
    """A provider event whose signature/authenticity has been checked."""

    provider_ref: str
    kind: Literal["paid", "failed", "refunded"]


class ProviderNotSupported(Exception):
    """The provider has no such capability (e.g. manual has no webhooks)."""


class PaymentProvider(Protocol):
    name: str

    async def create_checkout(self, order: PackOrder) -> CheckoutResult: ...

    async def handle_webhook(self, headers: Mapping[str, str], body: bytes) -> VerifiedEvent:
        """Verify and parse an inbound provider event. Must raise on a bad
        signature — never return an unverified event."""
        ...

    async def refund(self, order: PackOrder) -> None:
        """Return the money at the provider. Called before the ledger reversal
        is written; raising aborts the refund."""
        ...
