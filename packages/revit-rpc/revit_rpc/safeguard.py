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


from revit_wire.protocol import PolicyViolationError


_in_rpc_call = False
_checker_fn = None
_checker_locked = False
_active_call_mode = None
_captured_warnings = []

VALID_EXECUTION_MODES = ("read", "write", "dry_run")


def normalize_execution_mode(mode):
    """Normalize an optional execution mode (`'read'`, `'write'`, `'dry_run'` / `'dry-run'`)."""
    if mode is None:
        return None
    norm = str(mode).strip().lower().replace("-", "_")
    if norm not in VALID_EXECUTION_MODES:
        raise ValueError(
            f"Invalid execution mode {mode!r}; expected one of: 'read', 'write', 'dry_run'."
        )
    return norm


def lock_checker(locked=True):
    """Lock or unlock `set_checker` (used by enterprise security policy to prevent script tampering)."""
    global _checker_locked
    _checker_locked = bool(locked)


def set_checker(checker_fn, *, lock=False):
    """Set the host callback (or static bool) used to check if the safeguard is enabled."""
    global _checker_fn, _checker_locked
    if _checker_locked:
        raise PolicyViolationError("Safeguard checker is locked by workstation security policy.")
    _checker_fn = checker_fn
    if lock:
        _checker_locked = True


def _reset_for_tests():
    """Reset safeguard state and policy lock in unit tests."""
    global _checker_fn, _checker_locked, _in_rpc_call, _active_call_mode
    _checker_locked = False
    _checker_fn = None
    _in_rpc_call = False
    _active_call_mode = None
    _captured_warnings.clear()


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


def _extract_element_id_int(el_id):
    val = getattr(el_id, "Value", None)
    if val is None:
        val = getattr(el_id, "IntegerValue", None)
    try:
        return int(val)
    except Exception:
        return str(el_id)


def run_guarded(doc, app, fn, mode=None, label=None, return_meta=False):
    """
    Run `fn()` inside an outer `TransactionGroup`:
      - Verifies `tg.Start()` returns `TransactionStatus.Started`.
      - Forces rollback when `mode` is `'read'` or `'dry_run'`.
      - Assimilates (`TransactionStatus.Committed`) only when `fn()` returns normally,
        `doc.IsModifiable` is False, `mode` is not `'read'`/`'dry_run'`, and the safeguard
        is disarmed (`armed == False`).
      - Treats an unclosed inner `Transaction` (`doc.IsModifiable == True`) as an error,
        attempting `tg.RollBack()` and reporting explicitly whether rollback was confirmed.
      - Rolls back (`TransactionStatus.RolledBack`) whenever `must_rollback` is True or `fn()` raised.
      - Disposes `tg` on every path, preserving any original script exception while recording
        cleanup failures alongside it (or raising cleanup error when it is the sole failure).
    """
    global _in_rpc_call, _active_call_mode

    norm_mode = normalize_execution_mode(mode)

    if doc is None:
        res = fn()
        if return_meta:
            return {
                "result": res,
                "warning": None,
                "committed": False,
                "rolled_back_by_safeguard": False,
                "warnings": [],
            }
        return res, None

    armed = is_enabled()
    must_rollback = True if norm_mode in ("read", "dry_run") else armed
    tg_name = f"revit-rpc: {label}" if label else "revit-rpc call"
    tg = TransactionGroup(doc, tg_name)
    warning = None
    succeeded = False
    committed = False
    primary_exc = None
    cleanup_error = None
    _captured_warnings.clear()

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
        _active_call_mode = norm_mode
        try:
            result = fn()
            succeeded = True
        except BaseException as exc:
            primary_exc = exc
            raise
        finally:
            _in_rpc_call = False
            _active_call_mode = None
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

            elif succeeded and not must_rollback and cleanup_error is None:
                try:
                    assim_status = tg.Assimilate()
                    if _status_matches(assim_status, "Committed"):
                        committed = True
                    else:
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
        captured = list(_captured_warnings)
        _captured_warnings.clear()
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

    if return_meta:
        rolled_back_by_safeguard = bool(
            succeeded and armed and norm_mode not in ("read", "dry_run")
        )
        return {
            "result": result,
            "warning": warning,
            "committed": committed,
            "rolled_back_by_safeguard": rolled_back_by_safeguard,
            "warnings": captured,
        }

    return result, warning


def _on_failures_processing(sender, args):
    """Auto-dismiss (and capture in write/dry_run modes) warnings during an RPC call so modal dialogs never block."""
    if not _in_rpc_call:
        return
    try:
        accessor = args.GetFailuresAccessor()
        if accessor is None:
            return
        if hasattr(accessor, "IsValidObject") and not accessor.IsValidObject:
            return
        if hasattr(accessor, "IsActive") and not accessor.IsActive():
            return

        if _active_call_mode in ("write", "dry_run") and hasattr(accessor, "GetFailureMessages"):
            for msg in list(accessor.GetFailureMessages()):
                sev = msg.GetSeverity()
                if sev == FailureSeverity.Warning:
                    try:
                        desc = str(msg.GetDescriptionText() or "")
                    except Exception:
                        desc = ""
                    try:
                        el_ids = [_extract_element_id_int(eid) for eid in msg.GetFailingElementIds()]
                    except Exception:
                        el_ids = []
                    _captured_warnings.append({"description": desc, "element_ids": el_ids})
                    accessor.DeleteWarning(msg)
        else:
            accessor.DeleteAllWarnings()

        if accessor.GetSeverity() == FailureSeverity.Error:
            args.SetProcessingResult(FailureProcessingResult.ProceedWithRollBack)
    except Exception:
        pass
