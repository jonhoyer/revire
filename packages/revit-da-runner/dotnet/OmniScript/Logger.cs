using System;
using System.Diagnostics;
using System.IO;

namespace OmniScript;

public static class Logger
{
    private static readonly object Lock = new();
    private static readonly string LogPath;

    static Logger()
    {
        var folder = Path.GetDirectoryName(typeof(Logger).Assembly.Location)
                     ?? AppDomain.CurrentDomain.BaseDirectory;
        LogPath = Path.Combine(folder, "OmniScript.log");
    }

    public static void Info(string message) => Write("INFO", message, null);

    public static void Error(string message, Exception? ex = null) => Write("ERROR", message, ex);

    public static void Warning(string message, Exception? ex = null) => Write("WARN", message, ex);

    private static void Write(string level, string message, Exception? ex)
    {
        var line = $"{DateTime.UtcNow:yyyy-MM-dd HH:mm:ss.fff} [{level}] {message}";
        if (ex != null)
            line += Environment.NewLine + ex;

        // Always write to standard output so APS Design Automation includes it in report.txt
        Console.WriteLine(line);
        Trace.WriteLine(line);

        lock (Lock)
        {
            try
            {
                File.AppendAllText(LogPath, line + Environment.NewLine);
            }
            catch
            {
            }
        }
    }
}

