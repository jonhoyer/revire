"""
The RPC transaction safeguard.

Every RPC call runs inside a TransactionGroup. If the safeguard is armed, the
group is rolled back when the call finishes - including a clean commit, so the
live model can never be changed by a runaway or misbehaving remote call. If it
is disarmed, the group is assimilated only after a clean script return, validated
JSON result, and closed inner transactions.
"""
import sys

try:
    from Autodesk.Revit.DB import (
        FailureProcessingResult,
        FailureSeverity,
        TransactionGroup,
        TransactionStatus,
    )
    REVIT_API_AVAILABLE = True
except ImportError:
    REVIT_API_AVAILABLE = False
    TransactionGroup = object
    FailureProcessingResult = object
    FailureSeverity = object

    class TransactionStatus:
        Uninitialized = "Uninitialized"
        Started = "Started"
        RolledBack = "RolledBack"
        Committed = "Committed"
        Pending = "Pending"
        Error = "Error"
        Proceed = "Proceed"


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


def _status_matches(actual, expected_name):
    expected_obj = getattr(TransactionStatus, expected_name, expected_name)
    if actual == expected_obj:
        return True
    if getattr(actual, "name", None) == expected_name:
        return True
    if str(actual) == expected_name or str(actual) == f"TransactionStatus.{expected_name}":
        return True
    return False


def _record_cleanup_diagnostic(msg, primary_exc, pending_error):
    if primary_exc is not None or pending_error is not None:
        sys.stderr.write(f"\n[revit-rpc] {msg}\n")
        return pending_error
    return RuntimeError(msg)


def run_guarded(doc, app, fn):
    """
    Run `fn()` inside an outer `TransactionGroup`:
      - Verifies `tg.Start()` returns `TransactionStatus.Started`.
      - Assimilates (`TransactionStatus.Committed`) only when `fn()` returns normally,
        `doc.IsModifiable` is False, and the safeguard is disarmed (`armed == False`).
      - Treats an unclosed inner `Transaction` (`doc.IsModifiable == True`) as an error,
        attempting `tg.RollBack()` and reporting explicitly whether rollback was confirmed.
      - Rolls back (`TransactionStatus.RolledBack`) whenever the safeguard is armed or `fn()` raised.
      - Disposes `tg` on every path, preserving any original script exception while recording
        cleanup failures alongside it (or raising cleanup error when it is the sole failure).
    """
    global _in_rpc_call

    if doc is None:
        return fn(), None

    armed = is_enabled()
    tg = TransactionGroup(doc, "revit-rpc call")
    warning = None
    succeeded = False
    primary_exc = None
    cleanup_error = None

    try:
        try:
            start_status = tg.Start()
        except Exception as start_exc:
            raise RuntimeError(
                f"Failed to start Revit TransactionGroup: {start_exc}"
            ) from start_exc

        if not _status_matches(start_status, "Started"):
            raise RuntimeError(
                f"Failed to start Revit TransactionGroup (status: {start_status})."
            )

        _in_rpc_call = True
        try:
            result = fn()
            succeeded = True
        except BaseException as exc:
            primary_exc = exc
            raise
        finally:
            _in_rpc_call = False
            try:
                left_open = bool(getattr(doc, "IsModifiable", False))
            except Exception as mod_exc:
                left_open = False
                cleanup_error = _record_cleanup_diagnostic(
                    f"Failed to inspect doc.IsModifiable: {mod_exc}",
                    primary_exc,
                    cleanup_error,
                )

            if left_open:
                rb_confirmed = False
                rb_detail = ""
                try:
                    rb_status = tg.RollBack()
                    rb_confirmed = _status_matches(rb_status, "RolledBack")
                    if not rb_confirmed:
                        rb_detail = f"status={rb_status}"
                except Exception as rb_exc:
                    rb_detail = str(rb_exc)

                open_msg = (
                    "Script left a Revit Transaction open; transaction group rollback was confirmed."
                    if rb_confirmed
                    else f"Script left a Revit Transaction open; transaction group rollback could NOT be confirmed ({rb_detail})."
                )
                cleanup_error = _record_cleanup_diagnostic(open_msg, primary_exc, cleanup_error)

            elif succeeded and not armed and cleanup_error is None:
                try:
                    assim_status = tg.Assimilate()
                    if not _status_matches(assim_status, "Committed"):
                        cleanup_error = _record_cleanup_diagnostic(
                            f"TransactionGroup.Assimilate() returned unexpected status: {assim_status}.",
                            primary_exc,
                            cleanup_error,
                        )
                except Exception as assim_exc:
                    cleanup_error = _record_cleanup_diagnostic(
                        f"TransactionGroup.Assimilate() failed: {assim_exc}",
                        primary_exc,
                        cleanup_error,
                    )
                    try:
                        tg.RollBack()
                    except Exception as rb_exc:
                        sys.stderr.write(
                            f"\n[revit-rpc] Subsequent TransactionGroup.RollBack() failed: {rb_exc}\n"
                        )
            else:
                try:
                    rb_status = tg.RollBack()
                    if not _status_matches(rb_status, "RolledBack"):
                        cleanup_error = _record_cleanup_diagnostic(
                            f"TransactionGroup.RollBack() returned unexpected status: {rb_status}.",
                            primary_exc,
                            cleanup_error,
                        )
                except Exception as rb_exc:
                    cleanup_error = _record_cleanup_diagnostic(
                        f"TransactionGroup.RollBack() failed: {rb_exc}",
                        primary_exc,
                        cleanup_error,
                    )
    finally:
        try:
            tg.Dispose()
        except Exception as disp_exc:
            cleanup_error = _record_cleanup_diagnostic(
                f"TransactionGroup.Dispose() failed: {disp_exc}",
                primary_exc,
                cleanup_error,
            )

    if cleanup_error is not None and primary_exc is None:
        raise cleanup_error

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
