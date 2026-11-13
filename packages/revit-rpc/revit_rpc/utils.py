import os
import sys
import traceback


class DummyStream:
    def write(self, text):
        pass

    def flush(self):
        pass


_devnull_streams = []


def _make_null_stream():
    try:
        stream = open(os.devnull, "w", encoding="utf-8")
        _devnull_streams.append(stream)
        return stream
    except OSError:
        return DummyStream()


def ensure_valid_std_streams():
    """Ensure stdout/stderr and __stdout__/__stderr__ have valid file descriptors in GUI hosts."""
    for attr in ("stdout", "stderr", "__stdout__", "__stderr__"):
        current = getattr(sys, attr, None)
        if current is None or isinstance(current, DummyStream):
            setattr(sys, attr, _make_null_stream())


ensure_valid_std_streams()


def _get_clean_traceback():
    """Return a traceback string with the bridge's own frames removed safely."""
    try:
        exc_type, exc_value, exc_tb = sys.exc_info()
        if exc_type is None:
            return ""

        extracted_tb = traceback.extract_tb(exc_tb)
        package_dir = os.path.dirname(os.path.abspath(__file__))

        clean_tb = []
        for frame in extracted_tb:
            try:
                if not frame.filename or not os.path.abspath(frame.filename).startswith(package_dir):
                    clean_tb.append(frame)
            except Exception:
                clean_tb.append(frame)

        formatted_list = traceback.format_list(clean_tb)
        if formatted_list:
            formatted_list.insert(0, "Traceback (most recent call last):\n")

        if getattr(exc_type, "__name__", "") == "RemoteRevitError":
            remote_tb = getattr(exc_value, "remote_traceback", "")
            if remote_tb:
                remote_tb = remote_tb.replace("Traceback (most recent call last):\n", "")
                formatted_list.append(f"{remote_tb.lstrip()}\n")
            else:
                formatted_list.append(f"{exc_type.__name__}: {exc_value}\n")
        else:
            try:
                formatted_list.extend(traceback.format_exception_only(exc_type, exc_value))
            except Exception:
                formatted_list.append(f"{getattr(exc_type, '__name__', str(exc_type))}: {exc_value}\n")

        return "".join(formatted_list)
    except Exception:
        try:
            return traceback.format_exc()
        except Exception:
            return "Traceback could not be safely formatted."


_excepthook_setup_done = False


def setup_excepthook():
    """Set up a custom excepthook to strip revit_rpc frames from tracebacks printed to stderr."""
    global _excepthook_setup_done
    if _excepthook_setup_done:
        return

    original_excepthook = sys.excepthook

    def clean_excepthook(exc_type, exc_value, exc_tb):
        if issubclass(exc_type, KeyboardInterrupt):
            original_excepthook(exc_type, exc_value, exc_tb)
            return

        try:
            extracted_tb = traceback.extract_tb(exc_tb)
            package_dir = os.path.dirname(os.path.abspath(__file__))

            clean_tb = []
            for frame in extracted_tb:
                try:
                    if not frame.filename or not os.path.abspath(frame.filename).startswith(package_dir):
                        clean_tb.append(frame)
                except Exception:
                    clean_tb.append(frame)

            formatted_list = traceback.format_list(clean_tb)
            if formatted_list:
                formatted_list.insert(0, "Traceback (most recent call last):\n")

            try:
                formatted_list.extend(traceback.format_exception_only(exc_type, exc_value))
            except Exception:
                formatted_list.append(f"{getattr(exc_type, '__name__', str(exc_type))}: {exc_value}\n")

            sys.stderr.write("".join(formatted_list))
        except Exception:
            original_excepthook(exc_type, exc_value, exc_tb)

    sys.excepthook = clean_excepthook
    _excepthook_setup_done = True

