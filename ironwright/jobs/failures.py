"""Why a job failed, as one word from a closed list, for the people who run the server.

The full message is the org's: a parser error can quote a cell. So the log line and the
metric get this code and the exception's type, and nothing that came from a file.
"""
from __future__ import annotations

import duckdb
from pyiceberg.io.pyarrow import UnsupportedPyArrowTypeException

from .. import workspaces_tenant as wt
from ..config import UnsafePath
from ..durable import Busy, DurableError, Elsewhere, Forgotten, Tampered
from ..ingest.silver_draft import DraftError
from ..legacy import IngestError
from ..sqlguard import SqlRejected
from ..tenancy.service import Forbidden, NotDeleting
from .handlers import JobError

# code: what it means. docs/operations.md has the same list, and a test compares them.
CODES = {
    "drift_blocked": "a new version of a file does not fit the spec, so the run stopped before it loaded anything",
    "needs_approval": "a source is read another way than its live model was approved for",
    "bad_spec": "the workspace's spec, draft or a model's SQL is not one I accept, so nothing ran",
    "parse_failed": "an uploaded file could not be read the way the spec says, or lacks a column it declares",
    "model_failed": "SQL did not run, or gave a table I cannot store",
    "refused": "the job asked for something that is not there or not allowed",
    "storage_failed": "a disk or the object store did not answer",
    "worker_died": "the worker died on every attempt",
    "internal": "anything else. Read `error_type`",
}

# The first match wins, so a subclass comes before its parent.
_BY_TYPE: tuple[tuple[type[BaseException] | tuple[type[BaseException], ...], str], ...] = (
    (wt.StorageError, "storage_failed"),
    (wt.FileUnreadable, "parse_failed"),
    (wt.DriftBlocked, "drift_blocked"),
    (wt.NotApproved, "needs_approval"),
    ((wt.WorkspaceError, DraftError), "bad_spec"),
    (IngestError, "parse_failed"),
    ((duckdb.ProgrammingError, duckdb.DataError, SqlRejected), "model_failed"),
    ((UnsafePath, Forbidden, NotDeleting), "refused"),
    ((Busy, Tampered, Elsewhere, Forgotten), "internal"),  # the store answered, and what it said is the problem
    ((DurableError, OSError), "storage_failed"),
    ((duckdb.OperationalError, duckdb.InternalError, duckdb.FatalException, MemoryError), "internal"),  # also in a model
)
# What a model's SQL can raise while it runs or its table is stored. A list, because the catalog
# is written there too, and its outage is ours.
_MODELS_FAULT = (duckdb.Error, UnsupportedPyArrowTypeException, ValueError, TypeError)


def code_of(e: BaseException) -> str:
    """A JobError carries its message to the org, so the reason is in what it was raised from."""
    if isinstance(e, JobError):
        cause = e.__cause__
        if cause is None or isinstance(cause, FileNotFoundError):
            return "refused"  # "no such upload"
        known = code_of(cause)
        return known if known != "internal" else "refused"
    if isinstance(e, (IngestError, wt.WorkspaceError)) and isinstance(e.__cause__, OSError):
        return "storage_failed"  # the bytes are gone or unreadable, whatever is in them
    unnamed = "model_failed" if getattr(e, "in_model", False) and isinstance(e, _MODELS_FAULT) else "internal"
    return next((code for types, code in _BY_TYPE if isinstance(e, types)), unnamed)
