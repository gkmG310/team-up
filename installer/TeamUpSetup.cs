using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Reflection;
using System.Security.Cryptography;
using System.Security.Principal;
using System.Text;
using System.Text.RegularExpressions;

namespace TeamUpSetup
{
    internal static class Program
    {
        private const string OpsResource = "TeamUpOps.ps1";
        private const string LauncherResource = "Start-SixHostSharedPilot.ps1";
        private const string ManifestName = "manifest.json";
        private static readonly Encoding Utf8 = new UTF8Encoding(false, true);

        // The command line carries the pin, while the private child stdin carries the bytes
        // and argument data. Only the verified resource is turned into a script block.
        private const string Bootstrap = @"
$ErrorActionPreference = 'Stop'
try {
    $opsBytes = [Convert]::FromBase64String([Console]::ReadLine())
    $hasher = [Security.Cryptography.SHA256]::Create()
    try { $actual = [BitConverter]::ToString($hasher.ComputeHash($opsBytes)).Replace('-', '') }
    finally { $hasher.Dispose() }
    if ($actual -cne $scriptSha) { throw 'Embedded script SHA-256 mismatch.' }

    $utf8 = [Text.UTF8Encoding]::new($false, $true)
    $arguments = @{}
    while ($null -ne ($key = [Console]::ReadLine())) {
        $arguments[$key] = $utf8.GetString([Convert]::FromBase64String([Console]::ReadLine()))
    }
    $script = [scriptblock]::Create($utf8.GetString($opsBytes).TrimStart([char]0xFEFF))
    if ($validateInstall) {
        $manifestBytes = [IO.File]::ReadAllBytes([IO.Path]::Combine($arguments.Bundle, 'manifest.json'))
        $hasher = [Security.Cryptography.SHA256]::Create()
        try { $manifestSha = [BitConverter]::ToString($hasher.ComputeHash($manifestBytes)).Replace('-', '') }
        finally { $hasher.Dispose() }
        if ($manifestSha -ine $arguments.ManifestSha256) { throw 'Manifest SHA-256 pin mismatch.' }
        $manifest = $utf8.GetString($manifestBytes).TrimStart([char]0xFEFF) | ConvertFrom-Json
        if ($manifest.production -isnot [bool] -or !$manifest.production -or
            $manifest.tag -isnot [string] -or $manifest.tag -cnotmatch '\A[a-f0-9]{8}\z') {
            throw 'Expected a production manifest with an 8-hex lowercase tag.'
        }
        if ($arguments.ContainsKey('Tag') -and $arguments.Tag -cne $manifest.tag) {
            throw 'Requested --tag does not match the pinned manifest tag.'
        }
        $arguments.Tag = $manifest.tag
        & $script @arguments -ValidateOnly -InstallProduction | Out-Null
    } else {
        if ($arguments.Action -eq 'Status') { $arguments.Json = $true }
        if ($requiresAdmin) { $arguments.ElevatedAttempt = $true }
        & $script @arguments
    }
    exit 0
} catch {
    [Console]::Error.WriteLine($_.ToString())
    exit 1
}";

        private static readonly Dictionary<string, string> Actions = new Dictionary<string, string>
        {
            { "--status", "Status" }, { "--start", "Start" }, { "--stop", "Stop" },
            { "--install", "Install" }, { "--upgrade", "Upgrade" },
            { "--retire", "Retire" }, { "--heal", "Heal" }
        };

        private static readonly Dictionary<string, string> Options = new Dictionary<string, string>
        {
            { "--ops-script", "OpsScript" }, { "--expected-sha256", "ExpectedOpsSha256" },
            { "--bundle", "Bundle" }, { "--tag", "Tag" }, { "--active-tag", "ActiveTag" },
            { "--runtime-archive", "RuntimeArchive" }, { "--manifest-sha256", "ManifestSha256" },
            { "--launcher-sha256", "LauncherSha256" }
        };

        internal static int Main(string[] args)
        {
            try
            {
                return Run(args);
            }
            catch (Exception ex)
            {
                Console.Error.WriteLine(ex.Message);
                return 1;
            }
        }

        private static int Run(string[] args)
        {
            bool validateOnly = false;
            bool elevatedAttempt = false;
            string action = null;
            var parameters = new Dictionary<string, string>();
            for (int i = 0; i < args.Length; i++)
            {
                string flag = args[i];
                string value;
                if (flag == "--validate-only")
                {
                    validateOnly = true;
                }
                else if (flag == "--elevated-attempt")
                {
                    elevatedAttempt = true;
                }
                else if (Actions.TryGetValue(flag, out value) && action == null)
                {
                    action = value;
                }
                else if (Options.TryGetValue(flag, out value) && !parameters.ContainsKey(value) &&
                         i + 1 < args.Length && !string.IsNullOrWhiteSpace(args[i + 1]) &&
                         !args[i + 1].StartsWith("--", StringComparison.Ordinal))
                {
                    parameters.Add(value, args[++i]);
                }
                else
                {
                    Console.Error.WriteLine("Unknown, repeated or incomplete argument: " + flag);
                    return 2;
                }
            }

            action = action ?? "Status";
            if (action == "Upgrade")
            {
                Console.Error.WriteLine("upgrade_same_ledger_required");
                return 1;
            }
            bool installInputs = action == "Install";
            bool needsAdmin = installInputs || action == "Retire" || action == "Heal";
            CheckTag(parameters, "Tag");
            CheckTag(parameters, "ActiveTag");

            byte[] opsBytes = ReadResource(OpsResource);
            byte[] launcherBytes = ReadResource(LauncherResource);
            string opsSha = HashBytes(opsBytes);
            string expectedOpsSha;
            if (parameters.TryGetValue("ExpectedOpsSha256", out expectedOpsSha))
            {
                RequirePin(opsSha, expectedOpsSha, OpsResource);
                parameters.Remove("ExpectedOpsSha256");
            }

            string opsPath;
            if (parameters.TryGetValue("OpsScript", out opsPath))
            {
                // Kept for callers verifying a loose copy against the embedded payload.
                RequirePin(HashFile(CheckedPath(opsPath, false)), opsSha, OpsResource);
                parameters.Remove("OpsScript");
            }

            if (installInputs)
            {
                parameters["Bundle"] = Path.GetFullPath(RequireOption(parameters, "Bundle", "--bundle"));
                RequireOption(parameters, "ManifestSha256", "--manifest-sha256");
                RequirePin(HashBytes(launcherBytes),
                    RequireOption(parameters, "LauncherSha256", "--launcher-sha256"), LauncherResource);
                string runtimePath;
                if (parameters.TryGetValue("RuntimeArchive", out runtimePath))
                {
                    parameters["RuntimeArchive"] = Path.GetFullPath(runtimePath);
                }
            }
            else if (parameters.ContainsKey("Bundle") || parameters.ContainsKey("RuntimeArchive") ||
                     parameters.ContainsKey("ManifestSha256") || parameters.ContainsKey("LauncherSha256"))
            {
                throw new ArgumentException("Bundle and runtime inputs require --install or --upgrade.");
            }

            if (!validateOnly && needsAdmin && !IsAdministrator())
            {
                if (elevatedAttempt)
                {
                    Console.Error.WriteLine("Administrator (High IL) privilege is required.");
                    return 5;
                }
                return Elevate(action, parameters, opsSha);
            }

            if (installInputs)
            {
                int preflight = ValidateInstallInputs(parameters, launcherBytes);
                if (preflight != 0)
                {
                    return preflight;
                }
            }

            if (validateOnly)
            {
                string scope = installInputs ? "install-inputs" : "embedded-payload";
                Console.WriteLine("{\"ok\":true,\"mode\":\"validate-only\",\"scope\":\"" + scope +
                    "\",\"opsEmbedded\":true,\"launcherEmbedded\":true,\"fullInstallerEmbedded\":false" +
                    ",\"installPerformed\":false,\"adminRequiredForAction\":" +
                    (needsAdmin ? "true" : "false") + ",\"opsSha256\":\"" + opsSha +
                    "\",\"launcherSha256\":\"" + HashBytes(launcherBytes) + "\"}");
                return 0;
            }

            parameters.Add("Action", action);
            return RunPowerShell(opsBytes, opsSha, parameters, false, needsAdmin);
        }

        private static int ValidateInstallInputs(Dictionary<string, string> parameters, byte[] launcherBytes)
        {
            string bundle = CheckedPath(parameters["Bundle"], true);
            string manifestSha = parameters["ManifestSha256"];
            string launcherSha = parameters["LauncherSha256"];
            string runtimePath;
            if (parameters.TryGetValue("RuntimeArchive", out runtimePath))
            {
                CheckedPath(runtimePath, false);
            }

            RequirePin(HashFile(CheckedPath(Path.Combine(bundle, ManifestName), false)), manifestSha, ManifestName);
            RequirePin(HashFile(CheckedPath(Path.Combine(bundle, LauncherResource), false)), launcherSha, LauncherResource);
            foreach (string file in new[] { "candidate.zip", "LabLauncher.R9.dll", "project.bundle" })
            {
                CheckedPath(Path.Combine(bundle, file), false);
            }
            // Manifest, identity, project bundle, runtime and desktop checks use the exact
            // launcher shipped in this build, including its authoritative runtime pin.
            var launcherParameters = new Dictionary<string, string>
            {
                { "Bundle", bundle },
                { "ManifestSha256", manifestSha }
            };
            string tag;
            if (parameters.TryGetValue("Tag", out tag))
            {
                launcherParameters.Add("Tag", tag);
            }
            if (runtimePath != null)
            {
                launcherParameters.Add("RuntimeArchive", runtimePath);
            }
            return RunPowerShell(launcherBytes, launcherSha.ToUpperInvariant(), launcherParameters, true, false);
        }

        private static string RequireOption(Dictionary<string, string> parameters, string key, string flag)
        {
            string value;
            if (!parameters.TryGetValue(key, out value))
            {
                throw new ArgumentException("Missing required " + flag + ".");
            }
            return value;
        }

        private static void CheckTag(Dictionary<string, string> parameters, string key)
        {
            string value;
            if (parameters.TryGetValue(key, out value) && !Regex.IsMatch(value, @"\A[a-f0-9]{8}\z"))
            {
                throw new ArgumentException(key + " must be 8 lowercase hexadecimal characters.");
            }
        }

        private static byte[] ReadResource(string name)
        {
            using (Stream stream = Assembly.GetExecutingAssembly().GetManifestResourceStream(name))
            using (var output = new MemoryStream())
            {
                if (stream == null || stream.Length == 0)
                {
                    throw new InvalidOperationException("Missing embedded installer resource: " + name);
                }
                stream.CopyTo(output);
                return output.ToArray();
            }
        }

        private static string CheckedPath(string path, bool directory)
        {
            string full = Path.GetFullPath(path);
            if (directory ? !Directory.Exists(full) : !File.Exists(full))
            {
                throw new IOException("Missing installer input: " + full);
            }
            for (string current = full; !string.IsNullOrEmpty(current); current = Path.GetDirectoryName(current))
            {
                if ((File.GetAttributes(current) & FileAttributes.ReparsePoint) != 0)
                {
                    throw new IOException("Installer input uses a reparse point: " + current);
                }
            }
            return full;
        }

        private static string HashBytes(byte[] bytes)
        {
            using (SHA256 sha = SHA256.Create())
            {
                return BitConverter.ToString(sha.ComputeHash(bytes)).Replace("-", "");
            }
        }

        private static string HashFile(string filePath)
        {
            using (FileStream file = File.OpenRead(filePath))
            using (SHA256 sha = SHA256.Create())
            {
                return BitConverter.ToString(sha.ComputeHash(file)).Replace("-", "");
            }
        }

        private static void RequirePin(string actual, string expected, string label)
        {
            if (!Regex.IsMatch(expected, @"\A[a-fA-F0-9]{64}\z") ||
                !string.Equals(actual, expected, StringComparison.OrdinalIgnoreCase))
            {
                throw new InvalidDataException(label + " SHA-256 pin mismatch.");
            }
        }

        private static bool IsAdministrator()
        {
            using (WindowsIdentity id = WindowsIdentity.GetCurrent())
            {
                return new WindowsPrincipal(id).IsInRole(WindowsBuiltInRole.Administrator);
            }
        }

        private static int Elevate(string action, Dictionary<string, string> parameters, string opsSha)
        {
            string self = CheckedPath(Assembly.GetExecutingAssembly().Location, false);
            // Hold the approved executable open without write or delete sharing during the UAC handoff.
            using (FileStream executable = File.OpenRead(self))
            {
                var arguments = new List<string>
                {
                    "--" + action.ToLowerInvariant(), "--elevated-attempt", "--expected-sha256", opsSha
                };
                foreach (KeyValuePair<string, string> option in Options)
                {
                    string value;
                    if (parameters.TryGetValue(option.Value, out value))
                    {
                        arguments.Add(option.Key);
                        arguments.Add(QuoteArgument(value));
                    }
                }
                return StartAndWait(new ProcessStartInfo
                {
                    FileName = self,
                    Arguments = string.Join(" ", arguments.ToArray()),
                    WorkingDirectory = Environment.SystemDirectory,
                    UseShellExecute = true,
                    Verb = "runas"
                });
            }
        }

        private static string QuoteArgument(string raw)
        {
            var quoted = new StringBuilder("\"");
            int backslashes = 0;
            foreach (char character in raw)
            {
                if (character == '\\')
                {
                    backslashes++;
                }
                else
                {
                    quoted.Append('\\', character == '"' ? backslashes * 2 + 1 : backslashes);
                    quoted.Append(character);
                    backslashes = 0;
                }
            }
            quoted.Append('\\', backslashes * 2);
            return quoted.Append('"').ToString();
        }

        private static int RunPowerShell(byte[] bytes, string sha, Dictionary<string, string> parameters,
            bool validateInstall, bool requiresAdmin)
        {
            string psHome = Path.Combine(Environment.SystemDirectory, @"WindowsPowerShell\v1.0");
            string command = "$scriptSha = '" + sha + "'\n" +
                "$validateInstall = $" + (validateInstall ? "true" : "false") + "\n" +
                "$requiresAdmin = $" + (requiresAdmin ? "true" : "false") + "\n" + Bootstrap;
            var startInfo = new ProcessStartInfo
            {
                FileName = Path.Combine(psHome, "powershell.exe"),
                Arguments = "-NoLogo -NoProfile -NonInteractive -EncodedCommand " +
                    Convert.ToBase64String(Encoding.Unicode.GetBytes(command)),
                WorkingDirectory = Environment.SystemDirectory,
                UseShellExecute = false,
                RedirectStandardInput = true
            };
            startInfo.EnvironmentVariables["PSModulePath"] = Path.Combine(psHome, "Modules");
            using (Process child = Process.Start(startInfo))
            {
                if (child == null)
                {
                    throw new InvalidOperationException("Could not start Windows PowerShell.");
                }
                using (StreamWriter input = child.StandardInput)
                {
                    input.WriteLine(Convert.ToBase64String(bytes));
                    foreach (KeyValuePair<string, string> parameter in parameters)
                    {
                        input.WriteLine(parameter.Key);
                        input.WriteLine(Convert.ToBase64String(Utf8.GetBytes(parameter.Value)));
                    }
                }
                child.WaitForExit();
                return child.ExitCode;
            }
        }

        private static int StartAndWait(ProcessStartInfo startInfo)
        {
            using (Process child = Process.Start(startInfo))
            {
                if (child == null)
                {
                    throw new InvalidOperationException("Could not start elevated installer.");
                }
                child.WaitForExit();
                return child.ExitCode;
            }
        }
    }
}
