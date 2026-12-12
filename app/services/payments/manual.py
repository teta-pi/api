"""ManualProvider — the only PaymentProvider until Stripe (1.31).

No hosted checkout and no money handling: an order stays `pending` until an
admin confirms the payment arrived off-platform and calls
POST /admin/orders/{id}/mark-paid. No keys, no network calls.
"""

from collections.abc import Mapping

from app.models.pack import PackOrder
from app.services.payments.base import CheckoutResult, ProviderNotSupported, VerifiedEvent


class ManualProvider:
    name = "manual"

    async def create_checkout(self, order: PackOrder) -> CheckoutResult:
        return CheckoutResult(provider_ref=f"manual:{order.id}", redirect_url=None)

    async def handle_webhook(self, headers: Mapping[str, str], body: bytes) -> VerifiedEvent:
        raise ProviderNotSupported("manual provider has no webhooks — orders are marked paid by an admin")

    async def refund(self, order: PackOrder) -> None:
        # The money goes back off-platform, the same way it came in.
        return None
