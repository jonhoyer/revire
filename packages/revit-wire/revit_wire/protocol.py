"""
Canonical result/error envelope schema, RemoteRevitError, traceback formatting,
and strict JSON-serialisability validation for the Revit Script Runtime Contract (SPEC.md).
"""
import io
import json
import sys
import traceback


class RemoteRevitError(Exception):
    """Exception raised when an error occurs during remote execution in Revit (live RPC or Design Automation)."""

    def __init__(self, message, error_type="Exception", remote_traceback="", candidates=None):
        super().__init__(message)
        self.error_type = error_type or "Exception"
        self.remote_traceback = remote_traceback or ""
        self.candidates = list(candidates) if candidates is not None else None

    def __str__(self):
        if self.remote_traceback:
            clean_tb = self.remote_traceback.replace("Traceback (most recent call last):\n", "")
            return f"\n{clean_tb.strip()}"
        return super().__str__()


class RevitUIBusyError(RemoteRevitError):
    """Raised when Revit's main UI thread does not start a queued job within `start_timeout` (e.g. open modal dialog)."""

    def __init__(self, message, remote_traceback=""):
        super().__init__(message, error_type="RevitUIBusyError", remote_traceback=remote_traceback)


class PolicyViolationError(RemoteRevitError):
    """Raised when an operation is blocked by workstation security policy (e.g. ad-hoc `/exec` or disallowed packages)."""

    def __init__(self, message, remote_traceback=""):
        super().__init__(message, error_type="PolicyViolationError", remote_traceback=remote_traceback)


class SignatureVerificationError(RemoteRevitError):
    """Raised when a staged bundle or dependency archive fails SHA-256 or ES256 signature verification."""

    def __init__(self, message, remote_traceback=""):
        super().__init__(message, error_type="SignatureVerificationError", remote_traceback=remote_traceback)


class SessionNotFoundError(RemoteRevitError):
    """Raised by `RevitHub` when no connected Revit session matches the requested user or filter."""

    def __init__(self, message, remote_traceback=""):
        super().__init__(message, error_type="SessionNotFoundError", remote_traceback=remote_traceback)


class AmbiguousSessionError(RemoteRevitError):
    """Raised by `RevitHub` when multiple distinct machines or sessions match without an explicit selector."""

    def __init__(self, message, candidates=None, remote_traceback=""):
        super().__init__(
            message,
            error_type="AmbiguousSessionError",
            remote_traceback=remote_traceback,
            candidates=candidates,
        )


_TYPED_ERRORS = {
    "RevitUIBusyError": RevitUIBusyError,
    "PolicyViolationError": PolicyViolationError,
    "SignatureVerificationError": SignatureVerificationError,
    "SessionNotFoundError": SessionNotFoundError,
}


def reject_non_json(obj):
    """Raise TypeError when `result` contains a non-JSON-serialisable object (e.g., a Revit Element)."""
    raise TypeError(
        "Cannot return <{}> in `result` - it is not JSON-serialisable. "
        "Return plain data instead (e.g. element.Id.Value or a dict/list of primitives).".format(
            type(obj).__name__
        )
    )


_reject_non_json = reject_non_json


def validate_json_result(result):
    """Verify `result` is strictly JSON-serialisable according to SPEC.md, raising TypeError otherwise."""
    json.dumps(result, default=reject_non_json)
    return result


def get_clean_traceback(drop_Substrings=("revit_rpc", "revit_wire", "revit_da_runner")):
    """Format the active exception traceback while filtering out internal runner frames."""
    exc_type, exc_value, exc_tb = sys.exc_info()
    if exc_type is None:
        return ""

    if isinstance(drop_Substrings, str):
        drop_Substrings = (drop_Substrings,)

    tb_summary = traceback.extract_tb(exc_tb)
    filtered_summary = [
        frame
        for frame in tb_summary
        if not any(sub in frame.filename.replace("\\", "/") for sub in drop_Substrings)
    ]

    # If filtering removed all frames (e.g., error raised inside runner validation itself), keep original frames
    frames_to_format = filtered_summary if filtered_summary else tb_summary

    clean_lines = ["Traceback (most recent call last):\n"]
    clean_lines.extend(traceback.format_list(frames_to_format))
    clean_lines.extend(traceback.format_exception_only(exc_type, exc_value))
    return "".join(clean_lines)


def ensure_valid_std_streams():
    """Ensure sys.stdout and sys.stderr are valid writable streams (Revit's embedded Python can set them to None)."""
    if sys.stdout is None:
        sys.stdout = io.StringIO()
    if sys.stderr is None:
        sys.stderr = io.StringIO()


def make_success_response(
    result=None,
    stdout="",
    stderr="",
    warning=None,
    *,
    committed=None,
    rolled_back_by_safeguard=None,
    changes=None,
    warnings=None,
    session=None,
):
    """Build a validated canonical SPEC.md success response envelope with optional transaction/session metadata."""
    validate_json_result(result)
    response = {
        "status": "success",
        "result": result,
        "stdout": stdout or "",
        "stderr": stderr or "",
    }
    if warning:
        response["warning"] = warning
    if committed is not None:
        response["committed"] = bool(committed)
    if rolled_back_by_safeguard is not None:
        response["rolled_back_by_safeguard"] = bool(rolled_back_by_safeguard)
    if changes is not None:
        validate_json_result(changes)
        response["changes"] = changes
    if warnings is not None:
        validate_json_result(warnings)
        response["warnings"] = list(warnings)
    if session is not None:
        validate_json_result(session)
        response["session"] = session
    return response


def make_error_response(error, stdout="", stderr="", traceback_text=None, *, candidates=None):
    """Build a canonical SPEC.md error response envelope without letting traceback formatting fail."""
    if traceback_text is None:
        try:
            traceback_text = get_clean_traceback()
        except Exception:
            traceback_text = ""

    err_type = getattr(error, "error_type", None) or type(error).__name__
    err_candidates = candidates if candidates is not None else getattr(error, "candidates", None)

    envelope = {
        "status": "error",
        "error": str(error),
        "error_type": err_type,
        "traceback": traceback_text or "",
        "stdout": stdout or "",
        "stderr": stderr or "",
    }
    if err_candidates is not None:
        envelope["candidates"] = list(err_candidates)
    return envelope


def raise_for_error_envelope(envelope):
    """Raise `RemoteRevitError` (or a specific typed subclass) if `envelope` has `status == 'error'`."""
    if isinstance(envelope, dict) and envelope.get("status") == "error":
        msg = envelope.get("error", "Unknown remote error")
        err_type = envelope.get("error_type", "Exception")
        tb = envelope.get("traceback", "")
        candidates = envelope.get("candidates")
        if err_type == "AmbiguousSessionError":
            raise AmbiguousSessionError(msg, candidates=candidates, remote_traceback=tb)
        cls = _TYPED_ERRORS.get(err_type)
        if cls is not None:
            raise cls(msg, remote_traceback=tb)
        raise RemoteRevitError(msg, err_type, tb, candidates=candidates)


