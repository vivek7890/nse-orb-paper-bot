"""Exception hierarchy shared by every layer."""


class TradingBotError(Exception):
    """Base class for all errors raised by this application."""


class DomainValidationError(TradingBotError, ValueError):
    """A domain object was constructed with invalid data."""


class InvalidOrderTransitionError(TradingBotError):
    """An order state change that the lifecycle state machine forbids."""


class ReconciliationRequiredError(TradingBotError):
    """An ambiguous (UNKNOWN) outcome may only be resolved through reconciliation."""


class DuplicateOrderError(TradingBotError):
    """An order request re-used an idempotency key that was already seen."""


class RiskApprovalRequiredError(TradingBotError):
    """An order was created without a matching, approved risk decision."""


class LiveTradingDisabledError(TradingBotError):
    """Live trading is not authorised in this milestone."""


class ConfigurationError(TradingBotError, ValueError):
    """Configuration is invalid or requests an unsupported capability."""
