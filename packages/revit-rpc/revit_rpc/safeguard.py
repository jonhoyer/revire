"""
The RPC transaction safeguard.

Every RPC call runs inside a TransactionGroup. If the safeguard is armed, the
group is rolled back when the call finishes - including a clean commit, so the
live model can never be changed by a runaway or misbehaving remote call. If it
is disarmed, the group is assimilated so the call's changes persist as one
undo step.
"""

try:
    from Autodesk.Revit.DB import TransactionGroup
    from Autodesk.Revit.DB import FailureSeverity
    from Autodesk.Revit.DB import FailureProcessingResult
    REVIT_API_AVAILABLE = True
except ImportError:
    REVIT_API_AVAILABLE = False
    TransactionGroup = object
    FailureProcessingResult = object
    FailureSeverity = object

_in_rpc_call = False
_checker_fn = None


def set_checker(checker_fn):
    """Set the host callback (or static bool) used to check if the safeguard is enabled."""
    global _checker_fn
    _checker_fn = checker_fn


def is_enabled():
    """Read the safeguard state from the host callback or bool. Fails closed (True)."""
    if isinstance(_checker_fn, bool):
        return _checker_fn
    if callable(_checker_fn):
        try:
            return bool(_checker_fn())
        except Exception:
            pass
    return True


def run_guarded(doc, app, fn):
    """Run fn() inside a TransactionGroup; roll back if the safeguard is armed."""
    global _in_rpc_call

    if doc is None:
        return fn(), None

    armed = is_enabled()
    tg = TransactionGroup(doc, "revit-rpc call")
    tg.Start()
    _in_rpc_call = True
    warning = None

    try:
        result = fn()
    finally:
        _in_rpc_call = False
        try:
            if doc.IsModifiable:
                warning = "This call left a Transaction open; it was not rolled back cleanly."
            if armed:
                tg.RollBack()
            else:
                tg.Assimilate()
        except Exception:
            pass
        tg.Dispose()

    return result, warning


def _on_failures_processing(sender, args):
    """Auto-dismiss warnings during an RPC call so a modal dialog never blocks it."""
    if not _in_rpc_call:
        return
    try:
        accessor = args.GetFailuresAccessor()
        accessor.DeleteAllWarnings()
        if accessor.GetSeverity() == FailureSeverity.Error:
            args.SetProcessingResult(FailureProcessingResult.ProceedWithRollBack)
    except Exception:
        pass

