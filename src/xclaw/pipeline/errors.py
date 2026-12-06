"""Errors shared by the document ingestion pipeline."""


class IngestError(ValueError):
    """An ingest validation or fetch error safe to report to the user."""
