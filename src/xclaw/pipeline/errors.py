"""Errors shared by the pipeline."""


class IngestError(ValueError):
    """An ingest validation or fetch error safe to report to the user."""


class HeartbeatBusy(RuntimeError):
    """Another heartbeat or digest process owns the workspace lock."""
