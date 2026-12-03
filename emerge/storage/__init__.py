"""Persistence: the SQLite database, the workspace layout, and the shapes stored values take.

`base.Storage` is what the rest of the package depends on; `sqlite.SqliteStorage` is the one
implementation, one database per conversation. `artifacts` owns the workspace paths, so nothing
else builds one by hand.
"""

from emerge.storage.artifacts import (
    code_dir,
    code_path,
    ensure_node_dir,
    ensure_run_dir,
    graph_file,
    list_generated_names,
    list_generated_versions,
    node_dir,
    node_log_file,
    process_output_file,
    read_generated_code,
    ref_dir,
    run_dir,
    runs_dir,
    session_dir,
    sessions_dir,
    state_db_path,
    trace_file,
    write_generated_code,
)
from emerge.storage.base import (
    AskRecord,
    NodeState,
    PendingInput,
    QueuedNodeMessage,
    RunRecord,
    RunState,
    SessionRecord,
    SessionSummary,
    Storage,
    StoredMessage,
    open_storage,
    read_session,
)
from emerge.storage.sqlite import SCHEMA_VERSION, SqliteStorage

__all__ = [
    "SCHEMA_VERSION",
    "AskRecord",
    "NodeState",
    "PendingInput",
    "QueuedNodeMessage",
    "RunRecord",
    "RunState",
    "SessionRecord",
    "SessionSummary",
    "SqliteStorage",
    "Storage",
    "StoredMessage",
    "code_dir",
    "code_path",
    "ensure_node_dir",
    "ensure_run_dir",
    "graph_file",
    "list_generated_names",
    "list_generated_versions",
    "node_dir",
    "node_log_file",
    "open_storage",
    "process_output_file",
    "read_generated_code",
    "read_session",
    "ref_dir",
    "run_dir",
    "runs_dir",
    "session_dir",
    "sessions_dir",
    "state_db_path",
    "trace_file",
    "write_generated_code",
]
