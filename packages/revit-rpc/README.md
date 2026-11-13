# `revit-rpc`

Live HTTP RPC client, server, and CLI for executing plain Python scripts, multi-file packages (`__main__.py`), GitHub repositories, and `pytest` suites directly inside a running Autodesk Revit session (locally or over an SSH/HTTP tunnel).

Part of the **[`revire`](../../README.md)** monorepo and compliant with the shared **[`SPEC.md`](../../SPEC.md)** runtime contract.

## Usage

```bash
# Run a local script or package directory with CLI arguments (forwarded to sys.argv)
python -m revit_rpc my_script.py --level "Level 1"
python -m revit_rpc ./my_package --count 5

# Run a GitHub repository directly inside live Revit
python -m revit_rpc "https://github.com/owner/repo" --count 5

# Run an installed CLI module (such as pytest) inside Revit
python -m revit_rpc -m pytest tests/

# Run inline Python code
python -m revit_rpc -c "result = doc.Title"
```

