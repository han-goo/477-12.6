"""Payment-provider boundary. Disabled by default; no simulated payment success."""

from .errors import APIError


class DisabledPaymentProvider:
    name = "disabled"
    configured = False

    def create_checkout(self, order, plan):
        raise APIError(
            503,
            "支付服务尚未配置。订单已保留为待支付，不会自动扣款或开通权益。",
            "payment_not_configured",
        )


def payment_provider():
    # Real providers must implement signature verification, amount checks,
    # idempotent webhook settlement and HTTPS callback handling before launch.
    return DisabledPaymentProvider()
