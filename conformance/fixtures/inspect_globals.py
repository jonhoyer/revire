# Portable conformance fixture: inspects SPEC.md builtins (doc, app, files)
print("Inspecting SPEC.md globals...")
result = {
    "has_doc": "doc" in dir(__builtins__) or hasattr(__import__("builtins"), "doc"),
    "has_app": "app" in dir(__builtins__) or hasattr(__import__("builtins"), "app"),
    "files_keys": sorted(files.keys()),
}

