"""
revit-rpc: Live Python RPC runner for Autodesk Revit (`revire` monorepo).

Executes plain Python scripts (`.py`), multi-file packages (`__main__.py`),
GitHub repositories, inline snippets (`-c`), and CLI modules (`-m pytest`)
inside a running Autodesk Revit session over HTTP/NDJSON with real-time
`stdout`/`stderr` streaming and incremental remote file staging.
"""

__version__ = "1.0.0"

try:
    from Autodesk.Revit.UI import IExternalEventHandler, ExternalEvent
    REVIT_API_AVAILABLE = True
except ImportError:
    REVIT_API_AVAILABLE = False
    IExternalEventHandler = object
    ExternalEvent = object

from .utils import setup_excepthook
setup_excepthook()

from revit_wire import RemoteRevitError
from .client import (
    HOST,
    PORT,
    configure,
    discover_instances,
    exec_code,
    get_config_path,
    load_config,
    reset_config,
    resolve_target_instance,
    run,
    run_file,
    run_module,
    save_config,
)
from .server import start_background_server

__all__ = [
    "__version__",
    "HOST",
    "PORT",
    "REVIT_API_AVAILABLE",
    "RemoteRevitError",
    "configure",
    "discover_instances",
    "exec_code",
    "get_config_path",
    "load_config",
    "reset_config",
    "resolve_target_instance",
    "run",
    "run_file",
    "run_module",
    "save_config",
    "start_background_server",
]

