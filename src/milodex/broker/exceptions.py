"""Custom exceptions for the broker layer.

These exceptions are broker-agnostic -- the rest of the system catches
these without knowing which broker implementation raised them.
"""


class BrokerError(Exception):
    """Base exception for all broker errors."""


class BrokerConnectionError(BrokerError):
    """Cannot reach the broker API."""


class BrokerAuthError(BrokerError):
    """Authentication failed (bad or expired credentials)."""


class OrderNotFoundError(BrokerError):
    """The broker answered that it has no such order.

    Only this answer proves an order is gone. Any other ``BrokerError`` from an order
    lookup (server error, rate limit, bad credentials) says nothing about the order.
    """


class InsufficientFundsError(BrokerError):
    """Not enough buying power to execute the order."""


class OrderRejectedError(BrokerError):
    """Broker rejected the order.

    Attributes:
        reason: Human-readable rejection reason from the broker.
    """

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"Order rejected: {reason}")
