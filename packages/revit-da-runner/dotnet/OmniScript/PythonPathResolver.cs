using System;
using System.IO;
using System.Linq;
using System.Text.RegularExpressions;

namespace OmniScript;

public sealed class PythonEnvironment
{
    public PythonEnvironment(string pythonDll, string pythonHome, bool isVirtualEnvironment)
    {
        PythonDll = pythonDll;
        PythonHome = pythonHome;
        IsVirtualEnvironment = isVirtualEnvironment;
    }

    public string PythonDll { get; }

    public string PythonHome { get; }

    public bool IsVirtualEnvironment { get; }
}

public static class PythonPathResolver
{
    private static readonly Regex PythonDllPattern = new(
        @"^python\d{2,3}\.dll$",
        RegexOptions.IgnoreCase | RegexOptions.Compiled);

    public static PythonEnvironment ResolveDefault(string assemblyFolder)
    {
        // 1. Check for embedded Python runtime inside the AppBundle (Contents/python)
        var embeddedPythonDir = Path.Combine(assemblyFolder, "python");
        if (Directory.Exists(embeddedPythonDir))
        {
            Logger.Info($"Found embedded Python directory at: {embeddedPythonDir}");
            return Resolve(embeddedPythonDir);
        }

        // 2. Check environment variable override
        var envPythonPath = Environment.GetEnvironmentVariable("OMNISCRIPT_PYTHON_PATH");
        if (!string.IsNullOrWhiteSpace(envPythonPath))
        {
            Logger.Info($"Using OMNISCRIPT_PYTHON_PATH: {envPythonPath}");
            return Resolve(envPythonPath);
        }

        throw new DirectoryNotFoundException(
            $"Embedded Python runtime not found at '{embeddedPythonDir}' and OMNISCRIPT_PYTHON_PATH is not set.");
    }

    public static PythonEnvironment Resolve(string path)
    {
        if (string.IsNullOrWhiteSpace(path))
            throw new ArgumentException("pythonPath must not be empty.", nameof(path));

        var normalizedPath = Path.GetFullPath(path.Trim());

        if (File.Exists(normalizedPath))
        {
            if (PythonDllPattern.IsMatch(Path.GetFileName(normalizedPath)))
                return CreateFromDll(normalizedPath);

            throw new InvalidOperationException(
                $"The file at '{normalizedPath}' is not a Python runtime DLL (expected pythonNN.dll or pythonNNN.dll).");
        }

        if (!Directory.Exists(normalizedPath))
            throw new DirectoryNotFoundException($"Python path does not exist: '{normalizedPath}'.");

        var pythonDll = FindPythonDll(normalizedPath);
        if (pythonDll != null)
            return CreateFromDll(pythonDll);

        var venvConfigPath = Path.Combine(normalizedPath, "pyvenv.cfg");
        if (!File.Exists(venvConfigPath))
        {
            throw new InvalidOperationException(
                $"No pythonNN.dll or pythonNNN.dll found in '{normalizedPath}' and no pyvenv.cfg present.");
        }

        var baseHome = ParseVenvHome(venvConfigPath);
        pythonDll = FindPythonDll(baseHome)
            ?? throw new InvalidOperationException(
                $"Found pyvenv.cfg in '{normalizedPath}', but no pythonNN.dll or pythonNNN.dll in base home '{baseHome}'.");

        return new PythonEnvironment(pythonDll, normalizedPath, isVirtualEnvironment: true);
    }

    private static PythonEnvironment CreateFromDll(string pythonDll)
    {
        var dllDirectory = Path.GetDirectoryName(pythonDll)
            ?? throw new InvalidOperationException($"Could not determine directory for '{pythonDll}'.");

        var venvRoot = FindVirtualEnvironmentRoot(dllDirectory);
        if (venvRoot != null)
            return new PythonEnvironment(pythonDll, venvRoot, isVirtualEnvironment: true);

        return new PythonEnvironment(pythonDll, dllDirectory, isVirtualEnvironment: false);
    }

    private static string? FindVirtualEnvironmentRoot(string directory)
    {
        if (File.Exists(Path.Combine(directory, "pyvenv.cfg")))
            return directory;

        var parent = Directory.GetParent(directory)?.FullName;
        if (parent != null && File.Exists(Path.Combine(parent, "pyvenv.cfg")))
            return parent;

        return null;
    }

    private static string? FindPythonDll(string directory)
    {
        if (!Directory.Exists(directory))
            return null;

        // Avoid matching python3.dll stub when python3XX.dll is present
        return Directory
            .EnumerateFiles(directory)
            .OrderByDescending(file => Path.GetFileName(file).Length)
            .FirstOrDefault(file => PythonDllPattern.IsMatch(Path.GetFileName(file)));
    }

    private static string ParseVenvHome(string venvConfigPath)
    {
        foreach (var line in File.ReadLines(venvConfigPath))
        {
            var trimmed = line.Trim();
            if (!trimmed.StartsWith("home", StringComparison.OrdinalIgnoreCase))
                continue;

            var separatorIndex = trimmed.IndexOf('=');
            if (separatorIndex < 0)
                continue;

            var home = trimmed.Substring(separatorIndex + 1).Trim();
            if (string.IsNullOrWhiteSpace(home))
                break;

            home = Path.GetFullPath(home);
            if (!Directory.Exists(home))
            {
                throw new InvalidOperationException(
                    $"pyvenv.cfg references home '{home}', but that directory does not exist.");
            }

            return home;
        }

        throw new InvalidOperationException(
            $"pyvenv.cfg at '{venvConfigPath}' does not contain a valid 'home = ...' entry.");
    }
}

