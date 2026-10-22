"""Exception hierarchy. Each layer raises its own type so callers can decide
what is retryable and what becomes a per-file failure vs. a failed task."""

from __future__ import annotations


class InvoiceAgentsError(Exception):
    """Base class for all errors raised by this package."""


class ConfigurationError(InvoiceAgentsError):
    """Misconfiguration detected at startup (missing credentials, unknown tool...)."""


class BoxMCPError(InvoiceAgentsError):
    """The Box MCP server failed or returned something unusable."""


class LLMExtractionError(InvoiceAgentsError):
    """The LLM call failed or its output could not be parsed into an invoice."""


class RemoteAgentError(InvoiceAgentsError):
    """A downstream A2A agent was unreachable or reported a failed task."""


class InvalidRequestError(InvoiceAgentsError):
    """The incoming A2A request is malformed; not retryable."""
