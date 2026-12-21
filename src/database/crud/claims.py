"""Errors raised when a worker loses authority over claimed research work."""


class ClaimLostError(ValueError):
    """The caller's claim expired or was superseded, so it cannot write results."""


class ResearchJobInactiveError(ValueError):
    """A terminal ResearchJob stops claimed work without recording a failure."""
