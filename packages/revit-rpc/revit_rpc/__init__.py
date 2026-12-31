"""
revit-rpc: Live Python RPC runner for Autodesk Revit (`revire` monorepo).

Executes plain Python scripts (`.py`), multi-file packages (`__main__.py`),
GitHub repositories, inline snippets (`-c`), and CLI modules (`-m pytest`)
inside a running Autodesk Revit session over HTTP/NDJSON with real-time
`stdout`/`stderr` streaming and incremental remote file staging.
"""

__version__ = "1.1.0"

try:
    from Autodesk.Revit.UI import ExternalEvent, IExternalEventHandler
    REVIT_API_AVAILABLE = True
except ImportError:
    REVIT_API_AVAILABLE = False
    IExternalEventHandler = object
    ExternalEvent = object

from revit_wire import (
    AmbiguousSessionError,
    PolicyViolationError,
    RemoteRevitError,
    RevitUIBusyError,
    SessionNotFoundError,
    SignatureVerificationError,
)

from .client import (
    HOST,
    PORT,
    HttpTransport,
    configure,
    discover_instances,
    exec_code,
    get_config_path,
    get_config_value,
    load_config,
    reset_config,
    resolve_target_instance,
    run,
    run_file,
    run_module,
    save_config,
)
from .hub import ConnectedRevitSession, RevitHub
from .server import (
    cancel_job,
    dispatch_rpc_request,
    get_session_state_snapshot,
    start_background_server,
)

__all__ = [
    "__version__",
    "REVIT_API_AVAILABLE",
    "AmbiguousSessionError",
    "ConnectedRevitSession",
    "HttpTransport",
    "PolicyViolationError",
    "RemoteRevitError",
    "RevitHub",
    "RevitUIBusyError",
    "SessionNotFoundError",
    "SignatureVerificationError",
    "cancel_job",
    "configure",
    "discover_instances",
    "dispatch_rpc_request",
    "exec_code",
    "get_config_path",
    "get_config_value",
    "get_session_state_snapshot",
    "load_config",
    "reset_config",
    "resolve_target_instance",
    "run",
    "run_file",
    "run_module",
    "save_config",
    "start_background_server",
]
