"""Errors the broker raises to its callers. The HTTP API maps each one to a status code."""


class BrokerError(Exception):
    pass


class InvalidJob(BrokerError, ValueError):
    """The request breaks the job contract, such as 3 GPUs (A6). HTTP 422."""


class IdempotencyConflict(BrokerError):
    """A key was reused with a different request (A1). HTTP 409."""


class JobNotFound(BrokerError, KeyError):
    """HTTP 404."""


class InvalidTransition(BrokerError):
    """For example, cancelling a job that has already finished. HTTP 409."""
