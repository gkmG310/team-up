using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Security.Cryptography;
using System.Security.Principal;
using System.Text;

namespace TeamUpSetup
{
    internal static class Program
    {
        private static bool IsAdministrator()
        {
            using (WindowsIdentity id = WindowsIdentity.GetCurrent())
            {
                WindowsPrincipal principal = new WindowsPrincipal(id);
                return principal.IsInRole(WindowsBuiltInRole.Administrator);
            }
        }
        private static bool IsHex64(string value)
        {
            if (string.IsNullOrEmpty(value) || value.Length != 64)
            {
                return false;
            }
            for (int i = 0; i < value.Length; i++)
            {
                char c = value[i];
                bool isHex = (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f') || (c >= 'A' && c <= 'F');
                if (!isHex)
                {
                    return false;
                }
            }
            return true;
        }

        private static bool HasReparseAncestor(string path)
        {
            string full = Path.GetFullPath(path);
            string root = Path.GetPathRoot(full);
            string cur = root;
            try
            {
                if ((File.GetAttributes(root) & FileAttributes.ReparsePoint) != 0)
                {
                    return true;
                }
            }
            catch (FileNotFoundException) { }
            catch (DirectoryNotFoundException) { }
            string rest = full.Substring(root.Length);
            string[] parts = rest.Split(new[] { '\\', '/' }, StringSplitOptions.RemoveEmptyEntries);
            foreach (string part in parts)
            {
                cur = Path.Combine(cur, part);
                try
                {
                    if ((File.GetAttributes(cur) & FileAttributes.ReparsePoint) != 0)
                    {
                        return true;
                    }
                }
                catch (FileNotFoundException) { }
                catch (DirectoryNotFoundException) { }
            }
            return false;
        }

        private static string ComputeSha256(string filePath)
        {
            using (FileStream fs = File.OpenRead(filePath))
            using (SHA256 sha = SHA256.Create())
            {
                byte[] hash = sha.ComputeHash(fs);
                StringBuilder sb = new StringBuilder(64);
                for (int i = 0; i < hash.Length; i++)
                {
                    sb.Append(hash[i].ToString("X2"));
                }
                return sb.ToString();
            }
        }

        private static string QuotePsArg(string raw)
        {
            if (raw == null)
            {
                return "\"\"";
            }
            StringBuilder sb = new StringBuilder();
            sb.Append('"');
            int backslashes = 0;
            for (int i = 0; i < raw.Length; i++)
            {
                char c = raw[i];
                if (c == '\\')
                {
                    backslashes++;
                }
                else if (c == '"')
                {
                    sb.Append('\\', backslashes * 2 + 1);
                    sb.Append('"');
                    backslashes = 0;
                }
                else
                {
                    if (backslashes > 0)
                    {
                        sb.Append('\\', backslashes);
                        backslashes = 0;
                    }
                    sb.Append(c);
                }
            }
            if (backslashes > 0)
            {
                sb.Append('\\', backslashes * 2);
            }
            sb.Append('"');
            return sb.ToString();
        }

        internal static int Main(string[] args)
        {
            bool validateOnly = false;
            bool elevatedAttempt = false;
            string action = "Status";
            string opsScript = "";
            string expectedOpsSha = "";
            string bundle = "";
            string tag = "";
            string activeTag = "";
            string runtimeArchive = "";
            string manifestSha = "";
            string launcherSha = "";

            for (int i = 0; i < args.Length; i++)
            {
                string flag = args[i];
                if (flag == "--validate-only")
                {
                    validateOnly = true;
                }
                else if (flag == "--elevated-attempt")
                {
                    elevatedAttempt = true;
                }
                else if (flag == "--install")
                {
                    action = "Install";
                }
                else if (flag == "--upgrade")
                {
                    action = "Upgrade";
                }
                else if (flag == "--retire")
                {
                    action = "Retire";
                }
                else if (flag == "--heal")
                {
                    action = "Heal";
                }
                else if (flag == "--status")
                {
                    action = "Status";
                }
                else if (flag == "--ops-script" && i + 1 < args.Length)
                {
                    opsScript = args[++i];
                }
                else if (flag == "--expected-sha256" && i + 1 < args.Length)
                {
                    expectedOpsSha = args[++i];
                }
                else if (flag == "--bundle" && i + 1 < args.Length)
                {
                    bundle = args[++i];
                }
                else if (flag == "--tag" && i + 1 < args.Length)
                {
                    tag = args[++i];
                }
                else if (flag == "--active-tag" && i + 1 < args.Length)
                {
                    activeTag = args[++i];
                }
                else if (flag == "--runtime-archive" && i + 1 < args.Length)
                {
                    runtimeArchive = args[++i];
                }
                else if (flag == "--manifest-sha256" && i + 1 < args.Length)
                {
                    manifestSha = args[++i];
                }
                else if (flag == "--launcher-sha256" && i + 1 < args.Length)
                {
                    launcherSha = args[++i];
                }
                else
                {
                    Console.Error.WriteLine("Unknown or incomplete argument: " + flag);
                    return 2;
                }
            }

            if (validateOnly)
            {
                if (!string.IsNullOrEmpty(opsScript))
                {
                    if (!File.Exists(opsScript) || HasReparseAncestor(opsScript))
                    {
                        Console.Error.WriteLine("Untrusted or missing TeamUpOps.ps1 path.");
                        return 3;
                    }
                    string actualSha = ComputeSha256(opsScript);
                    if (!string.IsNullOrEmpty(expectedOpsSha))
                    {
                        if (!IsHex64(expectedOpsSha) || !string.Equals(actualSha, expectedOpsSha, StringComparison.OrdinalIgnoreCase))
                        {
                            Console.Error.WriteLine("TeamUpOps.ps1 SHA-256 pin mismatch.");
                            return 4;
                        }
                    }
                }
                Console.WriteLine("{\"ok\":true,\"mode\":\"validate-only\",\"requiresAdminManifest\":true}");
                return 0;
            }

            if (string.IsNullOrEmpty(opsScript))
            {
                string exeDir = AppDomain.CurrentDomain.BaseDirectory;
                opsScript = Path.GetFullPath(Path.Combine(exeDir, "..", "scripts", "TeamUpOps.ps1"));
            }
            if (!File.Exists(opsScript) || HasReparseAncestor(opsScript))
            {
                Console.Error.WriteLine("TeamUpOps.ps1 missing or behind a reparse point: " + opsScript);
                return 3;
            }
            string opsShaActual = ComputeSha256(opsScript);
            if (!string.IsNullOrEmpty(expectedOpsSha))
            {
                if (!IsHex64(expectedOpsSha) || !string.Equals(opsShaActual, expectedOpsSha, StringComparison.OrdinalIgnoreCase))
                {
                    Console.Error.WriteLine("TeamUpOps.ps1 SHA-256 pin mismatch.");
                    return 4;
                }
            }

            bool needsAdmin = action == "Install" || action == "Upgrade" || action == "Retire" || action == "Heal";
            if (needsAdmin && !IsAdministrator())
            {
                if (elevatedAttempt)
                {
                    Console.Error.WriteLine("Administrator (High IL) privilege is required and single-UAC elevation did not elevate.");
                    return 5;
                }
                string selfExe = Process.GetCurrentProcess().MainModule.FileName;
                if (string.IsNullOrEmpty(selfExe) || HasReparseAncestor(selfExe))
                {
                    Console.Error.WriteLine("Installer binary path is invalid or uses a reparse point.");
                    return 3;
                }
                List<string> elevArgs = new List<string>(args.Length + 1);
                for (int i = 0; i < args.Length; i++) { elevArgs.Add(QuotePsArg(args[i])); }
                elevArgs.Add("--elevated-attempt");
                ProcessStartInfo elevPsi = new ProcessStartInfo
                {
                    FileName = selfExe,
                    Arguments = string.Join(" ", elevArgs.ToArray()),
                    UseShellExecute = true,
                    Verb = "runas"
                };
                using (Process ep = Process.Start(elevPsi))
                {
                    if (ep == null) { return 5; }
                    ep.WaitForExit();
                    return ep.ExitCode;
                }
            }

            string effectiveOpsScript = opsScript;
            if (needsAdmin)
            {
                string setupDir = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.CommonApplicationData), "TeamUpR9SixSetup");
                if (HasReparseAncestor(setupDir))
                {
                    Console.Error.WriteLine("Protected setup directory uses a reparse point.");
                    return 3;
                }
                if (!Directory.Exists(setupDir))
                {
                    var dirSec = new System.Security.AccessControl.DirectorySecurity();
                    dirSec.SetAccessRuleProtection(true, false);
                    var adminsSid = new SecurityIdentifier("S-1-5-32-544");
                    var systemSid = new SecurityIdentifier("S-1-5-18");
                    dirSec.SetOwner(adminsSid);
                    dirSec.AddAccessRule(new System.Security.AccessControl.FileSystemAccessRule(adminsSid, System.Security.AccessControl.FileSystemRights.FullControl, System.Security.AccessControl.InheritanceFlags.ContainerInherit | System.Security.AccessControl.InheritanceFlags.ObjectInherit, System.Security.AccessControl.PropagationFlags.None, System.Security.AccessControl.AccessControlType.Allow));
                    dirSec.AddAccessRule(new System.Security.AccessControl.FileSystemAccessRule(systemSid, System.Security.AccessControl.FileSystemRights.FullControl, System.Security.AccessControl.InheritanceFlags.ContainerInherit | System.Security.AccessControl.InheritanceFlags.ObjectInherit, System.Security.AccessControl.PropagationFlags.None, System.Security.AccessControl.AccessControlType.Allow));
                    Directory.CreateDirectory(setupDir, dirSec);
                }
                string stagedScript = Path.Combine(setupDir, "TeamUpOps-" + opsShaActual + ".ps1");
                byte[] opsBytes = File.ReadAllBytes(opsScript);
                using (var sha = SHA256.Create())
                {
                    byte[] h = sha.ComputeHash(opsBytes);
                    StringBuilder sb = new StringBuilder(64);
                    for (int j = 0; j < h.Length; j++) { sb.Append(h[j].ToString("X2")); }
                    if (!string.Equals(sb.ToString(), opsShaActual, StringComparison.OrdinalIgnoreCase))
                    {
                        Console.Error.WriteLine("TeamUpOps.ps1 bytes changed during staging.");
                        return 4;
                    }
                }
                File.WriteAllBytes(stagedScript, opsBytes);
                effectiveOpsScript = stagedScript;
            }

            List<string> psArgs = new List<string>
            {
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy", "Bypass",
                "-File", QuotePsArg(effectiveOpsScript),
                "-Action", action,
                "-ScriptPath", QuotePsArg(opsScript),
                "-SelfSha256", QuotePsArg(opsShaActual)
            };
            if (!string.IsNullOrEmpty(bundle)) { psArgs.Add("-Bundle"); psArgs.Add(QuotePsArg(bundle)); }
            if (!string.IsNullOrEmpty(tag)) { psArgs.Add("-Tag"); psArgs.Add(QuotePsArg(tag)); }
            if (!string.IsNullOrEmpty(activeTag)) { psArgs.Add("-ActiveTag"); psArgs.Add(QuotePsArg(activeTag)); }
            if (!string.IsNullOrEmpty(runtimeArchive)) { psArgs.Add("-RuntimeArchive"); psArgs.Add(QuotePsArg(runtimeArchive)); }
            if (!string.IsNullOrEmpty(manifestSha)) { psArgs.Add("-ManifestSha256"); psArgs.Add(QuotePsArg(manifestSha)); }
            if (!string.IsNullOrEmpty(launcherSha)) { psArgs.Add("-LauncherSha256"); psArgs.Add(QuotePsArg(launcherSha)); }
            if (action == "Status") { psArgs.Add("-Json"); }

            ProcessStartInfo psi = new ProcessStartInfo
            {
                FileName = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.System), @"WindowsPowerShell\v1.0\powershell.exe"),
                Arguments = string.Join(" ", psArgs.ToArray()),
                UseShellExecute = false,
                RedirectStandardOutput = false,
                RedirectStandardError = false
            };
            using (Process proc = Process.Start(psi))
            {
                proc.WaitForExit();
                return proc.ExitCode;
            }
        }
    }
}
