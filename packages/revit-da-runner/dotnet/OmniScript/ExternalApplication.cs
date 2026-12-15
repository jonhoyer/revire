using Autodesk.Revit.ApplicationServices;
using Autodesk.Revit.Attributes;
using Autodesk.Revit.DB;
using Autodesk.Revit.DB.Events;
using DesignAutomationFramework;
using Newtonsoft.Json;
using System;
using System.Collections.Generic;
using System.IO;
using System.Net.Http;

namespace OmniScript;

public sealed class ExtraFileSpec
{
    [JsonProperty("fileName")]
    public string FileName { get; set; } = "";

    [JsonProperty("downloadUrl")]
    public string DownloadUrl { get; set; } = "";

    [JsonProperty("authHeader")]
    public string? AuthHeader { get; set; }
}

public sealed class ExecutionOptions
{
    [JsonProperty("isCloudModel")]
    public bool IsCloudModel { get; set; }

    [JsonProperty("region")]
    public string? Region { get; set; }

    [JsonProperty("projectGuid")]
    public string? ProjectGuid { get; set; }

    [JsonProperty("modelGuid")]
    public string? ModelGuid { get; set; }

    [JsonProperty("syncWithCentral")]
    public bool SyncWithCentral { get; set; }

    [JsonProperty("saveResultFile")]
    public bool SaveResultFile { get; set; } = true;

    [JsonProperty("extraFiles")]
    public List<ExtraFileSpec>? ExtraFiles { get; set; }
}

[Regeneration(RegenerationOption.Manual)]
[Transaction(TransactionMode.Manual)]
public class ExternalApplication : IExternalDBApplication
{
    private const string DefaultInputModelName = "input.rvt";
    private const string DefaultOptionsFileName = "options.json";
    private const string DefaultScriptFileName = "script.py";
    private const string DefaultOutputModelName = "result.rvt";
    private const string DefaultResultsJsonName = "results.json";

    private static readonly HttpClient HttpClientInstance = new()
    {
        Timeout = TimeSpan.FromMinutes(10)
    };

    public ExternalDBApplicationResult OnStartup(ControlledApplication application)
    {
        try
        {
            Logger.Info("OmniScript ExternalApplication starting up...");
            application.FailuresProcessing += OnFailuresProcessing;
            DesignAutomationBridge.DesignAutomationReadyEvent += HandleDesignAutomationReadyEvent;
            return ExternalDBApplicationResult.Succeeded;
        }
        catch (Exception ex)
        {
            Logger.Error("Failed to register DesignAutomationReadyEvent during startup.", ex);
            return ExternalDBApplicationResult.Failed;
        }
    }

    public ExternalDBApplicationResult OnShutdown(ControlledApplication application)
    {
        try
        {
            application.FailuresProcessing -= OnFailuresProcessing;
            DesignAutomationBridge.DesignAutomationReadyEvent -= HandleDesignAutomationReadyEvent;
        }
        catch (Exception ex)
        {
            Logger.Error("Error during shutdown.", ex);
        }
        return ExternalDBApplicationResult.Succeeded;
    }

    private static void HandleDesignAutomationReadyEvent(object? sender, DesignAutomationReadyEventArgs e)
    {
        Logger.Info("DesignAutomationReadyEvent triggered.");
        var workingDir = Directory.GetCurrentDirectory();
        var resultsJsonPath = Path.Combine(workingDir, DefaultResultsJsonName);
        Document? doc = null;
        bool openedByOmniScript = false;

        try
        {
            var data = e.DesignAutomationData ?? throw new InvalidOperationException("DesignAutomationData is null.");
            var rvtApp = data.RevitApp ?? throw new InvalidOperationException("RevitApp is null.");

            // 1. Load execution options (local vs cloud model, sync vs download, extra files)
            var options = LoadExecutionOptions(workingDir);

            // 2. Download any additional input files (e.g. .ifc, .xlsx, .json from ACC/Forma or OSS)
            var downloadedFiles = DownloadExtraFiles(workingDir, options.ExtraFiles);

            // 2b. Extract Python dependencies layer if downloaded (dependencies.zip)
            ExtractDependenciesIfPresent(workingDir);

            // 3. Open the target Revit Document (either Cloud Model via GUIDs or local input.rvt)
            if (data.RevitDoc != null)
            {
                doc = data.RevitDoc;
            }
            else
            {
                doc = OpenTargetDocument(rvtApp, workingDir, options);
                openedByOmniScript = true;
            }
            Logger.Info($"Opened Revit document: '{doc.Title}' (Revit {rvtApp.VersionNumber}, IsWorkshared={doc.IsWorkshared})");

            // 4. Resolve and initialize embedded Python runtime
            var assemblyFolder = Path.GetDirectoryName(typeof(ExternalApplication).Assembly.Location)
                                 ?? AppDomain.CurrentDomain.BaseDirectory;
            var pythonEnv = PythonPathResolver.ResolveDefault(assemblyFolder);
            Python.Setup(pythonEnv, workingDir);

            // 5. Locate script.py in the current working directory
            var scriptPath = Path.Combine(workingDir, DefaultScriptFileName);
            if (!File.Exists(scriptPath))
            {
                throw new FileNotFoundException(
                    $"No '{DefaultScriptFileName}' found in working directory '{workingDir}'. Ensure the 'script' parameter was provided in the WorkItem.",
                    scriptPath);
            }

            // 6. Execute the Python script against the open Revit document
            var execResult = Python.ExecuteScript(scriptPath, doc, rvtApp, downloadedFiles);

            // 7. Persist model changes if the Python script succeeded
            if (execResult.Status == "success")
            {
                if (options.IsCloudModel && options.SyncWithCentral)
                {
                    if (doc.IsWorkshared)
                    {
                        Logger.Info("Synchronizing changes back to Central Cloud Model...");
                        var swcOptions = new SynchronizeWithCentralOptions();
                        swcOptions.SetRelinquishOptions(new RelinquishOptions(true));
                        swcOptions.Comment = "Updated via OmniScript Design Automation";
                        doc.SynchronizeWithCentral(new TransactWithCentralOptions(), swcOptions);
                        Logger.Info("SynchronizeWithCentral completed successfully.");
                    }
                    else
                    {
                        Logger.Info("Saving changes to single-user Cloud Model (SaveCloudModel)...");
                        doc.SaveCloudModel();
                        Logger.Info("SaveCloudModel completed successfully.");
                    }
                }

                if (options.SaveResultFile)
                {
                    var outputPath = Path.Combine(workingDir, DefaultOutputModelName);
                    Logger.Info($"Saving modified Revit model to: {outputPath}");

                    var modelPath = ModelPathUtils.ConvertUserVisiblePathToModelPath(outputPath);
                    var saveOptions = new SaveAsOptions { OverwriteExistingFile = true };
                    if (doc.IsWorkshared)
                    {
                        saveOptions.SetWorksharingOptions(new WorksharingSaveAsOptions { SaveAsCentral = true });
                    }

                    doc.SaveAs(modelPath, saveOptions);
                    Logger.Info("Model saved to result.rvt successfully.");
                }
            }
            else
            {
                Logger.Warning("Skipping model save/sync because Python script returned status='error'.");
            }

            // 8. Write structured execution output (status, result, stdout, stderr, traceback) to results.json
            File.WriteAllText(resultsJsonPath, JsonConvert.SerializeObject(execResult, Formatting.Indented));
            Logger.Info($"Wrote structured execution results to: {resultsJsonPath} (status: {execResult.Status})");

            e.Succeeded = true;
        }
        catch (Exception ex)
        {
            Logger.Error("OmniScript host execution failed.", ex);
            try
            {
                var hostError = new ScriptExecutionResult
                {
                    Status = "error",
                    Error = ex.Message,
                    ErrorType = ex.GetType().Name,
                    Traceback = ex.ToString()
                };
                File.WriteAllText(resultsJsonPath, JsonConvert.SerializeObject(hostError, Formatting.Indented));
                e.Succeeded = true;
            }
            catch
            {
                e.Succeeded = false;
            }
        }
        finally
        {
            if (openedByOmniScript && doc is { IsValidObject: true })
            {
                try
                {
                    doc.Close(false);
                    Logger.Info("Closed Revit document cleanly.");
                }
                catch (Exception closeEx)
                {
                    Logger.Warning($"Non-fatal warning closing Revit document: {closeEx.Message}");
                }
            }
        }
    }

    private static Dictionary<string, string> DownloadExtraFiles(string workingDir, List<ExtraFileSpec>? extraFiles)
    {
        var result = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
        if (extraFiles == null || extraFiles.Count == 0)
        {
            return result;
        }

        foreach (var item in extraFiles)
        {
            if (string.IsNullOrWhiteSpace(item.FileName) || string.IsNullOrWhiteSpace(item.DownloadUrl))
            {
                continue;
            }

            var safeFileName = Path.GetFileName(item.FileName.Trim());
            var localFilePath = Path.Combine(workingDir, safeFileName);

            Logger.Info($"Downloading extra file '{safeFileName}' -> {localFilePath}...");

            using var request = new HttpRequestMessage(HttpMethod.Get, item.DownloadUrl);
            if (!string.IsNullOrWhiteSpace(item.AuthHeader))
            {
                request.Headers.TryAddWithoutValidation("Authorization", item.AuthHeader);
            }

            using var response = HttpClientInstance.Send(request);
            response.EnsureSuccessStatusCode();

            using (var fs = new FileStream(localFilePath, FileMode.Create, FileAccess.Write, FileShare.None))
            {
                response.Content.CopyTo(fs, null, default);
            }

            var fileSize = new FileInfo(localFilePath).Length;
            Logger.Info($"Downloaded '{safeFileName}' ({fileSize} bytes).");
            if (!string.Equals(safeFileName, "dependencies.zip", StringComparison.OrdinalIgnoreCase))
            {
                result[safeFileName] = localFilePath;
            }
        }

        return result;
    }

    private static void ExtractDependenciesIfPresent(string workingDir)
    {
        try
        {
            var depsZip = Path.Combine(workingDir, "dependencies.zip");
            var depsDir = Path.Combine(workingDir, "_deps");

            if (File.Exists(depsZip))
            {
                if (!Directory.Exists(depsDir))
                {
                    Logger.Info($"Extracting Python dependencies from '{depsZip}' into '{depsDir}'...");
                    var fullDepsRoot = Path.GetFullPath(depsDir);
                    Directory.CreateDirectory(fullDepsRoot);
                    var prefixWithSep = fullDepsRoot.EndsWith(Path.DirectorySeparatorChar)
                        ? fullDepsRoot
                        : fullDepsRoot + Path.DirectorySeparatorChar;

                    using var archive = System.IO.Compression.ZipFile.OpenRead(depsZip);
                    foreach (var entry in archive.Entries)
                    {
                        var normEntry = entry.FullName.Replace('\\', '/');
                        if (string.IsNullOrEmpty(normEntry) || normEntry.StartsWith('/'))
                        {
                            continue;
                        }

                        var destPath = Path.GetFullPath(Path.Combine(fullDepsRoot, normEntry.Replace('/', Path.DirectorySeparatorChar)));
                        if (!destPath.Equals(fullDepsRoot, StringComparison.OrdinalIgnoreCase) &&
                            !destPath.StartsWith(prefixWithSep, StringComparison.OrdinalIgnoreCase))
                        {
                            throw new InvalidOperationException($"Unsafe path in dependencies.zip: '{entry.FullName}'");
                        }

                        if (normEntry.EndsWith('/'))
                        {
                            Directory.CreateDirectory(destPath);
                        }
                        else
                        {
                            var parent = Path.GetDirectoryName(destPath);
                            if (!string.IsNullOrEmpty(parent))
                            {
                                Directory.CreateDirectory(parent);
                            }
                            using var entryStream = entry.Open();
                            using var outStream = new FileStream(destPath, FileMode.Create, FileAccess.Write, FileShare.None);
                            entryStream.CopyTo(outStream);
                        }
                    }
                    Logger.Info($"Successfully extracted Python dependencies into '{depsDir}'.");
                }
                else
                {
                    Logger.Info($"Dependencies directory '{depsDir}' already exists. Skipping extraction.");
                }
            }
        }
        catch (Exception ex)
        {
            Logger.Warning($"Failed to extract dependencies.zip: {ex.Message}");
        }
    }

    private static ExecutionOptions LoadExecutionOptions(string workingDir)
    {
        var optionsPath = Path.Combine(workingDir, DefaultOptionsFileName);
        if (!File.Exists(optionsPath))
        {
            return new ExecutionOptions
            {
                IsCloudModel = false,
                SyncWithCentral = false,
                SaveResultFile = true
            };
        }

        var json = File.ReadAllText(optionsPath);
        Logger.Info($"Loaded {DefaultOptionsFileName} ({json.Length} chars).");
        return JsonConvert.DeserializeObject<ExecutionOptions>(json)
               ?? new ExecutionOptions { IsCloudModel = false, SaveResultFile = true };
    }

    private static Document OpenTargetDocument(Application rvtApp, string workingDir, ExecutionOptions options)
    {
        if (options.IsCloudModel)
        {
            if (string.IsNullOrWhiteSpace(options.ProjectGuid) || string.IsNullOrWhiteSpace(options.ModelGuid))
            {
                throw new InvalidOperationException("Cloud model execution requires both 'projectGuid' and 'modelGuid' in options.json.");
            }

            var regionRaw = (options.Region ?? "US").Trim().ToUpperInvariant();
            var cloudRegion = regionRaw is "EMEA" or "EU"
                ? "EMEA"
                : regionRaw is "US"
                    ? "US"
                    : options.Region!.Trim();

            var projectGuid = Guid.Parse(options.ProjectGuid);
            var modelGuid = Guid.Parse(options.ModelGuid);

            Logger.Info($"Opening Cloud Model (Region={cloudRegion}, ProjectGuid={projectGuid}, ModelGuid={modelGuid})...");
            var cloudModelPath = ModelPathUtils.ConvertCloudGUIDsToCloudPath(cloudRegion, projectGuid, modelGuid);
            return rvtApp.OpenDocumentFile(cloudModelPath, new OpenOptions());
        }

        var localInputPath = Path.Combine(workingDir, DefaultInputModelName);
        if (!File.Exists(localInputPath))
        {
            throw new FileNotFoundException(
                $"Local input model '{DefaultInputModelName}' was not found in '{workingDir}'.",
                localInputPath);
        }

        Logger.Info($"Opening local Revit model: {localInputPath}");
        var fileInfo = BasicFileInfo.Extract(localInputPath);
        var openOptions = new OpenOptions();
        if (fileInfo.IsWorkshared)
        {
            Logger.Info("Input model is workshared; opening detached (DetachAndPreserveWorksets).");
            openOptions.DetachFromCentralOption = DetachFromCentralOption.DetachAndPreserveWorksets;
        }

        var localModelPath = ModelPathUtils.ConvertUserVisiblePathToModelPath(localInputPath);
        return rvtApp.OpenDocumentFile(localModelPath, openOptions);
    }

    private static void OnFailuresProcessing(object? sender, FailuresProcessingEventArgs e)
    {
        try
        {
            var accessor = e.GetFailuresAccessor();
            if (accessor == null || !accessor.IsValidObject || !accessor.IsActive())
            {
                return;
            }
            accessor.DeleteAllWarnings();
            if (accessor.GetSeverity() == FailureSeverity.Error)
            {
                Logger.Warning("Revit FailureSeverity.Error encountered during transaction; rolling back.");
                e.SetProcessingResult(FailureProcessingResult.ProceedWithRollBack);
            }
        }
        catch (Exception ex)
        {
            Logger.Warning("Error inside OnFailuresProcessing handler.", ex);
        }
    }
}
