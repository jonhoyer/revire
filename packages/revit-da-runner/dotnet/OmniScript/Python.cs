using Autodesk.Revit.ApplicationServices;
using Autodesk.Revit.DB;
using Newtonsoft.Json;
using Python.Runtime;
using System;
using System.Collections.Generic;
using System.IO;

namespace OmniScript;

public sealed class ScriptExecutionResult
{
    [JsonProperty("status")]
    public string Status { get; set; } = "success";

    [JsonProperty("result", NullValueHandling = NullValueHandling.Ignore)]
    public object? Result { get; set; }

    [JsonProperty("stdout")]
    public string Stdout { get; set; } = "";

    [JsonProperty("stderr")]
    public string Stderr { get; set; } = "";

    [JsonProperty("warning", NullValueHandling = NullValueHandling.Ignore)]
    public string? Warning { get; set; }

    [JsonProperty("error", NullValueHandling = NullValueHandling.Ignore)]
    public string? Error { get; set; }

    [JsonProperty("error_type", NullValueHandling = NullValueHandling.Ignore)]
    public string? ErrorType { get; set; }

    [JsonProperty("traceback", NullValueHandling = NullValueHandling.Ignore)]
    public string? Traceback { get; set; }
}

public static class Python
{
    private static IntPtr _threadPointer;
    private static bool _isInitialized;

    private const string RunnerBootstrapCode = @"
import builtins
import gc
import io
import json
import os
import sys
import traceback

def _run_omniscript_file(script_path):
    script_dir = os.path.dirname(script_path)
    if script_dir:
        os.chdir(script_dir)
        if script_dir not in sys.path:
            sys.path.insert(0, script_dir)

    working_dir = os.getcwd()
    deps_dir = os.path.join(working_dir, '_deps')
    deps_zip = os.path.join(working_dir, 'dependencies.zip')
    if os.path.isfile(deps_zip) and not os.path.isdir(deps_dir):
        try:
            import zipfile
            base_deps = os.path.abspath(deps_dir)
            os.makedirs(base_deps, exist_ok=True)
            with zipfile.ZipFile(deps_zip, 'r') as dz:
                for member in dz.infolist():
                    norm_rel = member.filename.replace('\\', '/')
                    if not norm_rel or norm_rel.startswith('/'):
                        continue
                    dest = os.path.abspath(os.path.join(base_deps, norm_rel.replace('/', os.sep)))
                    if os.path.normcase(os.path.commonpath([base_deps, dest])) != os.path.normcase(base_deps):
                        continue
                    if member.is_dir() or norm_rel.endswith('/'):
                        os.makedirs(dest, exist_ok=True)
                    else:
                        os.makedirs(os.path.dirname(dest), exist_ok=True)
                        with dz.open(member) as src, open(dest, 'wb') as dst:
                            dst.write(src.read())
        except Exception:
            pass

    if os.path.isdir(deps_dir):
        if deps_dir not in sys.path:
            sys.path.insert(0, deps_dir)
        try:
            import site
            site.addsitedir(deps_dir)
        except Exception:
            pass
        if hasattr(os, 'add_dll_directory'):
            for root, dirs, _ in os.walk(deps_dir):
                for d in dirs:
                    if d.endswith('.libs'):
                        try:
                            os.add_dll_directory(os.path.join(root, d))
                        except Exception:
                            pass

    stdout_capture = io.StringIO()
    stderr_capture = io.StringIO()
    old_stdout, old_stderr = sys.stdout, sys.stderr
    old_argv = sys.argv[:]
    sys.stdout, sys.stderr = stdout_capture, stderr_capture
    sys.argv = [script_path]

    payload = {
        'status': 'success',
        'stdout': '',
        'stderr': '',
    }

    try:
        with open(script_path, 'r', encoding='utf-8') as fh:
            source = fh.read()

        namespace = {
            '__name__': '__main__',
            '__file__': script_path,
            '__builtins__': builtins,
        }
        exec(compile(source, script_path, 'exec'), namespace)

        if 'result' in namespace:
            def _reject_non_json(obj):
                raise TypeError(
                    'Cannot return <{}> in `result` - it is not JSON-serialisable. '
                    'Return plain data instead (e.g. element.Id.Value or a dict/list of primitives).'.format(type(obj).__name__)
                )
            json.dumps(namespace['result'], default=_reject_non_json)
            payload['result'] = namespace['result']
    except BaseException as exc:
        exc_type, exc_val, exc_tb = sys.exc_info()
        tb_frames = traceback.extract_tb(exc_tb)
        # Strip the top frame (_run_omniscript_file) so traceback starts at the user's script.py
        user_frames = tb_frames[1:] if len(tb_frames) > 1 else tb_frames
        formatted_lines = []
        if user_frames:
            formatted_lines.append('Traceback (most recent call last):\n')
            formatted_lines.extend(traceback.format_list(user_frames))
        formatted_lines.extend(traceback.format_exception_only(exc_type, exc_val))

        payload['status'] = 'error'
        payload['error'] = str(exc)
        payload['error_type'] = exc_type.__name__ if exc_type else 'Exception'
        payload['traceback'] = ''.join(formatted_lines)
    finally:
        sys.argv = old_argv
        sys.stdout, sys.stderr = old_stdout, old_stderr
        payload['stdout'] = stdout_capture.getvalue()
        payload['stderr'] = stderr_capture.getvalue()
        builtins.doc = None
        builtins.app = None
        builtins.__revit__ = None
        builtins.files = None
        gc.collect()

    return json.dumps(payload)
";

    public static void Setup(PythonEnvironment environment, string? workingDir = null)
    {
        if (_isInitialized)
            return;

        Logger.Info($"Initializing PythonEngine with DLL: {environment.PythonDll}");
        Logger.Info($"PYTHONHOME: {environment.PythonHome}");

        Runtime.PythonDLL = environment.PythonDll;
        RuntimeData.FormatterType = typeof(NoopFormatter);

        var prevPythonHome = Environment.GetEnvironmentVariable("PYTHONHOME");
        var prevPythonPath = Environment.GetEnvironmentVariable("PYTHONPATH");
        try
        {
            Environment.SetEnvironmentVariable("PYTHONHOME", environment.PythonHome);
            Environment.SetEnvironmentVariable("PYTHONPATH", null);

            PythonEngine.Initialize();
        }
        finally
        {
            Environment.SetEnvironmentVariable("PYTHONHOME", prevPythonHome);
            Environment.SetEnvironmentVariable("PYTHONPATH", prevPythonPath);
        }
        _threadPointer = PythonEngine.BeginAllowThreads();
        _isInitialized = true;

        using (Py.GIL())
        {
            dynamic site = Py.Import("site");
            string sitePackages = Path.Combine(environment.PythonHome, "Lib", "site-packages");
            if (Directory.Exists(sitePackages))
            {
                site.addsitedir(sitePackages);
            }

            if (!string.IsNullOrWhiteSpace(workingDir))
            {
                string workingDeps = Path.Combine(workingDir, "_deps");
                if (Directory.Exists(workingDeps))
                {
                    Logger.Info($"Adding working directory dependencies to site-packages: {workingDeps}");
                    site.addsitedir(workingDeps);
                }
            }

            // Ensure RevitAPI assembly is registered with CLR so scripts can directly import Autodesk.Revit.DB
            dynamic clr = Py.Import("clr");
            clr.AddReference("RevitAPI");
        }

        Logger.Info("PythonEngine initialized successfully.");
    }

    public static ScriptExecutionResult ExecuteScript(
        string scriptPath,
        Document doc,
        Application app,
        Dictionary<string, string>? extraFiles = null)
    {
        if (!File.Exists(scriptPath))
            throw new FileNotFoundException($"Python script not found at '{scriptPath}'.", scriptPath);

        var fullScriptPath = Path.GetFullPath(scriptPath);
        Logger.Info($"Executing Python script: {fullScriptPath}");

        using var tg = new TransactionGroup(doc, "OmniScript Execution");
        tg.Start();

        ScriptExecutionResult executionResult;

        try
        {
            string jsonPayload;
            using (Py.GIL())
            {
                dynamic builtins = Py.Import("builtins");
                builtins.doc = doc.ToPython();
                builtins.app = app.ToPython();
                builtins.__revit__ = app.ToPython();

                var pyFilesDict = new PyDict();
                if (extraFiles != null)
                {
                    foreach (var kvp in extraFiles)
                    {
                        pyFilesDict[new PyString(kvp.Key)] = new PyString(kvp.Value);
                    }
                }
                builtins.files = pyFilesDict;

                using var runnerScope = Py.CreateScope();
                runnerScope.Exec(RunnerBootstrapCode);
                dynamic runnerFn = runnerScope.Get("_run_omniscript_file");
                PyObject pyJson = runnerFn(fullScriptPath);
                jsonPayload = pyJson.ToString() ?? "{}";
            }

            executionResult = JsonConvert.DeserializeObject<ScriptExecutionResult>(jsonPayload)
                              ?? new ScriptExecutionResult { Status = "error", Error = "Failed to deserialize execution result." };

            if (!string.IsNullOrWhiteSpace(executionResult.Stdout))
            {
                Logger.Info($"[Python stdout]{Environment.NewLine}{executionResult.Stdout.TrimEnd()}");
            }

            if (!string.IsNullOrWhiteSpace(executionResult.Stderr))
            {
                Logger.Warning($"[Python stderr]{Environment.NewLine}{executionResult.Stderr.TrimEnd()}");
            }

            if (doc.IsModifiable)
            {
                const string openTxMsg = "Script left a Revit Transaction open; rolling back open transaction.";
                Logger.Warning(openTxMsg);
                executionResult.Warning = string.IsNullOrEmpty(executionResult.Warning)
                    ? openTxMsg
                    : $"{executionResult.Warning} | {openTxMsg}";
            }

            if (executionResult.Status == "success" && !doc.IsModifiable)
            {
                tg.Assimilate();
                Logger.Info("Python script execution finished successfully.");
            }
            else
            {
                tg.RollBack();
                Logger.Error($"Python script failed ({executionResult.ErrorType}): {executionResult.Error}{Environment.NewLine}{executionResult.Traceback}");
            }
        }
        catch (Exception ex)
        {
            if (tg.HasStarted())
            {
                tg.RollBack();
            }

            Logger.Error("Unexpected CLR exception during Python script execution.", ex);
            executionResult = new ScriptExecutionResult
            {
                Status = "error",
                Error = ex.Message,
                ErrorType = ex.GetType().Name,
                Traceback = ex.ToString()
            };
        }

        return executionResult;
    }

    public static void Dispose()
    {
        if (!_isInitialized)
            return;

        try
        {
            PythonEngine.EndAllowThreads(_threadPointer);
            PythonEngine.Shutdown();
            _isInitialized = false;
        }
        catch (Exception ex)
        {
            Logger.Warning("Non-fatal warning disposing Python engine.", ex);
        }
    }
}
