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

    def __init__(self, message, error_type="Exception", remote_traceback=""):
        super().__init__(message)
        self.error_type = error_type or "Exception"
        self.remote_traceback = remote_traceback or ""

    def __str__(self):
        if self.remote_traceback:
            clean_tb = self.remote_traceback.replace("Traceback (most recent call last):\n", "")
            return f"\n{clean_tb.strip()}"
        return super().__str__()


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


def make_success_response(result=None, stdout="", stderr="", warning=None):
    """Build a validated canonical SPEC.md success response envelope."""
    validate_json_result(result)
    response = {
        "status": "success",
        "result": result,
        "stdout": stdout or "",
        "stderr": stderr or "",
    }
    if warning:
        response["warning"] = warning
    return response


def make_error_response(error, stdout="", stderr="", traceback_text=None):
    """Build a canonical SPEC.md error response envelope without letting traceback formatting fail."""
    if traceback_text is None:
        try:
            traceback_text = get_clean_traceback()
        except Exception:
            traceback_text = ""

    return {
        "status": "error",
        "error": str(error),
        "error_type": type(error).__name__,
        "traceback": traceback_text or "",
        "stdout": stdout or "",
        "stderr": stderr or "",
    }


def raise_for_error_envelope(envelope):
    """Raise `RemoteRevitError` if `envelope` has `status == 'error'`."""
    if isinstance(envelope, dict) and envelope.get("status") == "error":
        raise RemoteRevitError(
            envelope.get("error", "Unknown remote error"),
            envelope.get("error_type", "Exception"),
            envelope.get("traceback", ""),
        )

