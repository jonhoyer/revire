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

    [JsonProperty("result")]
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

    [JsonProperty("left_open_transaction", NullValueHandling = NullValueHandling.Ignore)]
    public bool? LeftOpenTransaction { get; set; }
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

    def _validate_and_store_result(ns, out):
        if 'result' in ns:
            def _reject_non_json(obj):
                raise TypeError(
                    'Cannot return <{}> in `result` - it is not JSON-serialisable. '
                    'Return plain data instead (e.g. element.Id.Value or a dict/list of primitives).'.format(type(obj).__name__)
                )
            json.dumps(ns['result'], default=_reject_non_json)
            out['result'] = ns['result']

    def _record_exception(exc_obj, out):
        exc_type, exc_val, exc_tb = sys.exc_info()
        tb_frames = traceback.extract_tb(exc_tb)
        user_frames = tb_frames[1:] if len(tb_frames) > 1 else tb_frames
        formatted_lines = []
        if user_frames:
            formatted_lines.append('Traceback (most recent call last):\n')
            formatted_lines.extend(traceback.format_list(user_frames))
        formatted_lines.extend(traceback.format_exception_only(exc_type, exc_val))
        out['status'] = 'error'
        out['error'] = str(exc_obj)
        out['error_type'] = exc_type.__name__ if exc_type else 'Exception'
        out['traceback'] = ''.join(formatted_lines)

    payload = {
        'status': 'success',
        'result': None,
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
        try:
            exec(compile(source, script_path, 'exec'), namespace)
            _validate_and_store_result(namespace, payload)
        except SystemExit as exc:
            if exc.code not in (None, 0):
                if not isinstance(exc.code, int):
                    sys.stderr.write(f'{exc.code}\n')
                _record_exception(exc, payload)
            else:
                _validate_and_store_result(namespace, payload)
    except BaseException as exc:
        _record_exception(exc, payload)
    finally:
        left_open_tx = False
        try:
            cur_doc = getattr(builtins, 'doc', None)
            if cur_doc is not None and bool(getattr(cur_doc, 'IsModifiable', False)):
                left_open_tx = True
                from Autodesk.Revit.DB import SubTransaction, Transaction
                candidates = []
                try:
                    candidates.extend(list(namespace.values()))
                except Exception:
                    pass
                try:
                    candidates.extend(gc.get_objects())
                except Exception:
                    pass
                seen_ids = set()
                for tx_cls, cls_name in ((SubTransaction, 'SubTransaction'), (Transaction, 'Transaction')):
                    for obj in candidates:
                        oid = id(obj)
                        if oid in seen_ids:
                            continue
                        try:
                            if type(obj) is tx_cls or type(obj).__name__ == cls_name:
                                seen_ids.add(oid)
                                if getattr(obj, 'IsValidObject', False):
                                    if obj.HasStarted():
                                        obj.RollBack()
                                    obj.Dispose()
                        except Exception:
                            pass
        except Exception:
            pass
        if left_open_tx:
            payload['left_open_transaction'] = True
        try:
            namespace.clear()
        except Exception:
            pass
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

    private static void AppendDiagnostic(ScriptExecutionResult result, string diagnostic)
    {
        result.Warning = string.IsNullOrEmpty(result.Warning)
            ? diagnostic
            : $"{result.Warning} | {diagnostic}";
        result.Stderr = string.IsNullOrEmpty(result.Stderr)
            ? $"{diagnostic}\n"
            : $"{result.Stderr.TrimEnd('\r', '\n')}\n{diagnostic}\n";
    }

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

        var tg = new TransactionGroup(doc, "OmniScript Execution");
        var executionResult = new ScriptExecutionResult { Status = "error", Error = "Execution did not complete.", ErrorType = "RuntimeError" };
        bool cleanupAttempted = false;

        try
        {
            var startStatus = tg.Start();
            if (startStatus != TransactionStatus.Started)
            {
                cleanupAttempted = true;
                var startMsg = $"Failed to start Revit TransactionGroup (status: {startStatus}).";
                Logger.Error(startMsg);
                return new ScriptExecutionResult
                {
                    Status = "error",
                    Error = startMsg,
                    ErrorType = "TransactionError"
                };
            }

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
                              ?? new ScriptExecutionResult { Status = "error", Error = "Failed to deserialize execution result.", ErrorType = "RuntimeError" };

            if (!string.IsNullOrWhiteSpace(executionResult.Stdout))
            {
                Logger.Info($"[Python stdout]{Environment.NewLine}{executionResult.Stdout.TrimEnd()}");
            }

            if (!string.IsNullOrWhiteSpace(executionResult.Stderr))
            {
                Logger.Warning($"[Python stderr]{Environment.NewLine}{executionResult.Stderr.TrimEnd()}");
            }

            bool leftOpen = (executionResult.LeftOpenTransaction == true) || doc.IsModifiable;
            executionResult.LeftOpenTransaction = null;
            if (leftOpen)
            {
                cleanupAttempted = true;
                bool rollbackConfirmed = false;
                string rbDetail = "";
                try
                {
                    var rbStatus = tg.RollBack();
                    rollbackConfirmed = rbStatus == TransactionStatus.RolledBack;
                    if (!rollbackConfirmed)
                    {
                        rbDetail = $"status={rbStatus}";
                    }
                }
                catch (Exception rbEx)
                {
                    rbDetail = rbEx.Message;
                }

                string openTxMsg = rollbackConfirmed
                    ? "Script left a Revit Transaction open; transaction group rollback was confirmed."
                    : $"Script left a Revit Transaction open; transaction group rollback could NOT be confirmed ({rbDetail}).";
                Logger.Error(openTxMsg);

                if (executionResult.Status == "success")
                {
                    executionResult.Status = "error";
                    executionResult.ErrorType = "TransactionError";
                    executionResult.Error = openTxMsg;
                    executionResult.Result = null;
                }
                else
                {
                    AppendDiagnostic(executionResult, openTxMsg);
                }
            }
            else if (executionResult.Status == "success")
            {
                cleanupAttempted = true;
                try
                {
                    var assimStatus = tg.Assimilate();
                    if (assimStatus != TransactionStatus.Committed)
                    {
                        var statusMsg = $"TransactionGroup.Assimilate() returned unexpected status: {assimStatus}.";
                        Logger.Error(statusMsg);
                        executionResult.Status = "error";
                        executionResult.ErrorType = "TransactionError";
                        executionResult.Error = statusMsg;
                    }
                    else
                    {
                        Logger.Info("Python script execution finished successfully.");
                    }
                }
                catch (Exception assimEx)
                {
                    var assimMsg = $"TransactionGroup.Assimilate() failed: {assimEx.Message}";
                    Logger.Error(assimMsg, assimEx);
                    executionResult.Status = "error";
                    executionResult.ErrorType = assimEx.GetType().Name;
                    executionResult.Error = assimMsg;
                    try
                    {
                        if (tg.HasStarted())
                        {
                            tg.RollBack();
                        }
                    }
                    catch (Exception rbEx)
                    {
                        AppendDiagnostic(executionResult, $"Subsequent TransactionGroup.RollBack() also failed: {rbEx.Message}");
                    }
                }
            }
            else
            {
                cleanupAttempted = true;
                Logger.Error($"Python script failed ({executionResult.ErrorType}): {executionResult.Error}{Environment.NewLine}{executionResult.Traceback}");
                try
                {
                    var rbStatus = tg.RollBack();
                    if (rbStatus != TransactionStatus.RolledBack)
                    {
                        var rbMsg = $"TransactionGroup.RollBack() returned unexpected status: {rbStatus}.";
                        Logger.Warning(rbMsg);
                        AppendDiagnostic(executionResult, rbMsg);
                    }
                }
                catch (Exception rbEx)
                {
                    var rbMsg = $"TransactionGroup.RollBack() failed after script error: {rbEx.Message}";
                    Logger.Warning(rbMsg, rbEx);
                    AppendDiagnostic(executionResult, rbMsg);
                }
            }
        }
        catch (Exception ex)
        {
            Logger.Error("Unexpected CLR exception during Python script execution.", ex);
            executionResult = new ScriptExecutionResult
            {
                Status = "error",
                Error = ex.Message,
                ErrorType = ex.GetType().Name,
                Traceback = ex.ToString()
            };

            if (!cleanupAttempted)
            {
                try
                {
                    if (tg.HasStarted())
                    {
                        var rbStatus = tg.RollBack();
                        if (rbStatus != TransactionStatus.RolledBack)
                        {
                            AppendDiagnostic(executionResult, $"TransactionGroup.RollBack() returned unexpected status: {rbStatus}.");
                        }
                    }
                }
                catch (Exception rbEx)
                {
                    AppendDiagnostic(executionResult, $"TransactionGroup.RollBack() failed during host error recovery: {rbEx.Message}");
                }
            }
        }
        finally
        {
            try
            {
                tg.Dispose();
            }
            catch (Exception dispEx)
            {
                var dispMsg = $"TransactionGroup.Dispose() failed: {dispEx.Message}";
                Logger.Warning(dispMsg, dispEx);
                if (executionResult.Status == "success")
                {
                    executionResult.Status = "error";
                    executionResult.ErrorType = dispEx.GetType().Name;
                    executionResult.Error = dispMsg;
                }
                else
                {
                    AppendDiagnostic(executionResult, dispMsg);
                }
            }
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
