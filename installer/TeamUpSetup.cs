using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Reflection;
using System.Security.Cryptography;
using System.Security.Principal;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Windows.Forms;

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
            bool guiMode = false;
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
                else if (flag == "--gui")
                {
                    guiMode = true;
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

            bool launchGui = guiMode || (args.Length == 0 && Environment.UserInteractive &&
                                         !Console.IsOutputRedirected && !Console.IsInputRedirected);
            if (action == "Upgrade")
            {
                Console.Error.WriteLine("upgrade_same_ledger_required");
                return 1;
            }
            if (launchGui && action != null)
            {
                Console.Error.WriteLine("GUI mode cannot be combined with a direct CLI action flag.");
                return 2;
            }

            action = action ?? "Status";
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

            if (launchGui)
            {
                if (validateOnly)
                {
                    Console.WriteLine("{\"ok\":true,\"mode\":\"validate-only\",\"scope\":\"gui-wizard\",\"opsEmbedded\":true,\"launcherEmbedded\":true,\"installPerformed\":false,\"opsSha256\":\"" +
                        opsSha + "\",\"launcherSha256\":\"" + HashBytes(launcherBytes) + "\"}");
                    return 0;
                }
                return RunGuiWizard(parameters);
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
            string dummyOut;
            string dummyErr;
            return RunPowerShellInternal(bytes, sha, parameters, validateInstall, requiresAdmin, false, out dummyOut, out dummyErr);
        }

        private static int RunPowerShellCapture(byte[] bytes, string sha, Dictionary<string, string> parameters,
            bool validateInstall, bool requiresAdmin, out string stdout, out string stderr)
        {
            return RunPowerShellInternal(bytes, sha, parameters, validateInstall, requiresAdmin, true, out stdout, out stderr);
        }

        private static int RunPowerShellInternal(byte[] bytes, string sha, Dictionary<string, string> parameters,
            bool validateInstall, bool requiresAdmin, bool captureOutput, out string stdout, out string stderr)
        {
            stdout = "";
            stderr = "";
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
                RedirectStandardInput = true,
                RedirectStandardOutput = captureOutput,
                RedirectStandardError = captureOutput,
                CreateNoWindow = captureOutput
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
                if (captureOutput)
                {
                    stdout = child.StandardOutput.ReadToEnd();
                    stderr = child.StandardError.ReadToEnd();
                }
                child.WaitForExit();
                return child.ExitCode;
            }
        }

        private static int RunGuiWizard(Dictionary<string, string> initialParameters)
        {
            int wizardRc = 0;
            var uiThread = new Thread(() =>
            {
                Application.EnableVisualStyles();
                Application.SetCompatibleTextRenderingDefault(false);
                using (var form = new SetupWizardForm(initialParameters))
                {
                    Application.Run(form);
                    wizardRc = form.ResultCode;
                }
            });
            uiThread.SetApartmentState(ApartmentState.STA);
            uiThread.Start();
            uiThread.Join();
            return wizardRc;
        }

        private sealed class SetupWizardForm : Form
        {
            private static readonly Color BgCanvas = ColorTranslator.FromHtml("#f3f6f9");
            private static readonly Color BgCard = ColorTranslator.FromHtml("#ffffff");
            private static readonly Color BgSubtle = ColorTranslator.FromHtml("#f6f8fb");
            private static readonly Color InkPrimary = ColorTranslator.FromHtml("#20262e");
            private static readonly Color InkSecondary = ColorTranslator.FromHtml("#55626f");
            private static readonly Color LineColor = ColorTranslator.FromHtml("#dce3ea");
            private static readonly Color Accent = ColorTranslator.FromHtml("#365f86");
            private static readonly Color Ready = ColorTranslator.FromHtml("#2f6070");
            private static readonly Color ReadyBg = ColorTranslator.FromHtml("#e6eff3");
            private static readonly Color Danger = ColorTranslator.FromHtml("#914844");
            private static readonly Color DangerBg = ColorTranslator.FromHtml("#f9ecec");
            private static readonly Color WarnBg = ColorTranslator.FromHtml("#f2f0ec");
            private static readonly Color Warn = ColorTranslator.FromHtml("#655b49");

            private readonly Dictionary<string, string> _initialParams;
            private readonly byte[] _opsBytes;
            private readonly string _opsSha;
            private readonly byte[] _launcherBytes;

            private readonly Label _stepLabel;
            private readonly Label _badgeLabel;
            private readonly Label _titleLabel;
            private readonly Label _descLabel;
            private readonly Panel _detailPanel;
            private readonly TextBox _detailBox;
            private readonly ProgressBar _progressBar;
            private readonly Button _secondaryBtn;
            private readonly Button _primaryBtn;
            private readonly LinkLabel _toggleDetailsLink;

            private string _plannedAction = "";
            private string _plannedActiveTag = "";
            private string _bundlePath = "";
            private string _manifestSha = "";
            private string _launcherSha = "";
            private string _runtimePath = "";
            private string _diagnosticSummary = "";
            private bool _detailsExpanded = false;
            private EventHandler _primaryHandler = null;
            public int ResultCode { get; private set; }

            private void SetPrimaryAction(string label, EventHandler handler, bool enabled = true)
            {
                if (_primaryHandler != null)
                {
                    _primaryBtn.Click -= _primaryHandler;
                }
                _primaryHandler = handler;
                if (_primaryHandler != null)
                {
                    _primaryBtn.Click += _primaryHandler;
                }
                _primaryBtn.Text = label;
                _primaryBtn.Enabled = enabled;
            }

            private void SafeUi(Action work)
            {
                if (IsDisposed || !IsHandleCreated) return;
                try
                {
                    BeginInvoke((Action)(() =>
                    {
                        if (!IsDisposed) work();
                    }));
                }
                catch (ObjectDisposedException) { }
                catch (InvalidOperationException) { }
            }

            private void SetDetailsText(string text)
            {
                _diagnosticSummary = text ?? "";
                _detailBox.Text = _diagnosticSummary;
            }

            private static string RedactSecrets(string text)
            {
                if (string.IsNullOrWhiteSpace(text)) return "";
                string sanitized = text.Trim();
                sanitized = Regex.Replace(sanitized, "(?i)(api[_-]?key|secret|token|authorization)\\s*[:=]\\s*\\S+", "$1=[REDACTED]");
                sanitized = Regex.Replace(sanitized, "(?i)\\bBearer\\s+[A-Za-z0-9._~+/-]+=*", "Bearer [REDACTED]");
                sanitized = Regex.Replace(sanitized, "\\bsk-[A-Za-z0-9_-]{12,}", "sk-[REDACTED]");
                return sanitized;
            }

            public SetupWizardForm(Dictionary<string, string> initialParams)
            {
                _initialParams = new Dictionary<string, string>(initialParams);
                _opsBytes = ReadResource(OpsResource);
                _opsSha = HashBytes(_opsBytes);
                _launcherBytes = ReadResource(LauncherResource);

                Text = "Team up · 安装与切换向导";
                StartPosition = FormStartPosition.CenterScreen;
                FormBorderStyle = FormBorderStyle.FixedDialog;
                MaximizeBox = false;
                MinimizeBox = false;
                AutoScaleDimensions = new SizeF(96F, 96F);
                AutoScaleMode = AutoScaleMode.Dpi;
                ClientSize = new Size(540, 412);
                BackColor = BgCanvas;
                Font = new Font("Microsoft YaHei UI", 9.5f);

                var card = new Panel
                {
                    Location = new Point(20, 18),
                    Size = new Size(500, 376),
                    BackColor = BgCard
                };
                card.Paint += (s, e) =>
                {
                    using (var pen = new Pen(LineColor))
                        e.Graphics.DrawRectangle(pen, 0, 0, card.Width - 1, card.Height - 1);
                };
                Controls.Add(card);

                _stepLabel = new Label
                {
                    Text = "第 1 步 / 共 4 步 · 检查本机环境",
                    Location = new Point(22, 18),
                    AutoSize = true,
                    ForeColor = InkSecondary,
                    Font = new Font("Microsoft YaHei UI", 8.5f)
                };
                card.Controls.Add(_stepLabel);

                _badgeLabel = new Label
                {
                    Text = "检查中",
                    Location = new Point(394, 16),
                    Size = new Size(84, 22),
                    TextAlign = ContentAlignment.MiddleCenter,
                    BackColor = BgSubtle,
                    ForeColor = InkSecondary,
                    Font = new Font("Microsoft YaHei UI", 8.5f, FontStyle.Bold)
                };
                card.Controls.Add(_badgeLabel);

                _titleLabel = new Label
                {
                    Text = "正在核对安装包与现网状态…",
                    Location = new Point(22, 48),
                    Size = new Size(456, 30),
                    AutoEllipsis = true,
                    ForeColor = InkPrimary,
                    Font = new Font("Microsoft YaHei UI", 12.5f, FontStyle.Bold)
                };
                card.Controls.Add(_titleLabel);

                _descLabel = new Label
                {
                    Text = "正在自动检查嵌入签名校验与本机服务情况，请稍候。",
                    Location = new Point(22, 84),
                    Size = new Size(456, 68),
                    ForeColor = InkSecondary
                };
                card.Controls.Add(_descLabel);

                _progressBar = new ProgressBar
                {
                    Location = new Point(22, 158),
                    Size = new Size(456, 8),
                    Style = ProgressBarStyle.Marquee,
                    MarqueeAnimationSpeed = 30
                };
                card.Controls.Add(_progressBar);

                _toggleDetailsLink = new LinkLabel
                {
                    Text = "查看核对细节 ▾",
                    Location = new Point(22, 176),
                    AutoSize = true,
                    LinkColor = Accent,
                    Visible = false
                };
                _toggleDetailsLink.LinkClicked += (s, e) => ToggleDetails();
                card.Controls.Add(_toggleDetailsLink);

                _detailPanel = new Panel
                {
                    Location = new Point(22, 202),
                    Size = new Size(456, 108),
                    Padding = new Padding(10, 8, 10, 8),
                    BackColor = BgSubtle,
                    Visible = false
                };
                _detailPanel.Paint += (s, e) =>
                {
                    using (var pen = new Pen(LineColor))
                        e.Graphics.DrawRectangle(pen, 0, 0, _detailPanel.Width - 1, _detailPanel.Height - 1);
                };
                _detailBox = new TextBox
                {
                    Dock = DockStyle.Fill,
                    Multiline = true,
                    ReadOnly = true,
                    ScrollBars = ScrollBars.Vertical,
                    BorderStyle = BorderStyle.None,
                    BackColor = BgSubtle,
                    ForeColor = InkSecondary,
                    WordWrap = true,
                    Font = new Font("Microsoft YaHei UI", 8.5f)
                };
                _detailPanel.Controls.Add(_detailBox);
                card.Controls.Add(_detailPanel);

                _secondaryBtn = new Button
                {
                    Text = "关闭",
                    Location = new Point(268, 322),
                    Size = new Size(96, 34),
                    FlatStyle = FlatStyle.Flat,
                    BackColor = BgSubtle,
                    ForeColor = InkSecondary,
                    Cursor = Cursors.Hand
                };
                _secondaryBtn.FlatAppearance.BorderColor = LineColor;
                _secondaryBtn.Click += (s, e) => Close();
                card.Controls.Add(_secondaryBtn);

                _primaryBtn = new Button
                {
                    Text = "正在检查…",
                    Location = new Point(374, 322),
                    Size = new Size(104, 34),
                    FlatStyle = FlatStyle.Flat,
                    BackColor = LineColor,
                    ForeColor = InkSecondary,
                    Enabled = false,
                    Cursor = Cursors.Hand
                };
                _primaryBtn.FlatAppearance.BorderSize = 0;
                _primaryBtn.EnabledChanged += (s, e) =>
                {
                    _primaryBtn.BackColor = _primaryBtn.Enabled ? Accent : LineColor;
                    _primaryBtn.ForeColor = _primaryBtn.Enabled ? Color.White : InkSecondary;
                };
                card.Controls.Add(_primaryBtn);

                AcceptButton = _primaryBtn;
                CancelButton = _secondaryBtn;

                Shown += (s, e) => BeginEnvironmentCheck();
            }

            private void ToggleDetails()
            {
                _detailsExpanded = !_detailsExpanded;
                _detailPanel.Visible = _detailsExpanded;
                _toggleDetailsLink.Text = _detailsExpanded ? "收起核对细节 ▴" : "查看核对细节 ▾";
            }

            private void BeginEnvironmentCheck()
            {
                _primaryBtn.Enabled = false;
                _primaryBtn.Text = "正在检查…";
                _badgeLabel.Text = "检查中";
                _badgeLabel.BackColor = BgSubtle;
                _badgeLabel.ForeColor = InkSecondary;
                _progressBar.Style = ProgressBarStyle.Marquee;
                _progressBar.MarqueeAnimationSpeed = 30;
                _progressBar.Visible = true;

                ThreadPool.QueueUserWorkItem(_ =>
                {
                    string depId = "";
                    string overall = "";
                    int lockCount = 0;
                    bool activeFound = false;
                    bool checkFailed = false;
                    string probeError = "";
                    string bundleGuess = Path.GetDirectoryName(Assembly.GetExecutingAssembly().Location) ?? "";
                    bool hasBundle = File.Exists(Path.Combine(bundleGuess, ManifestName)) &&
                                     File.Exists(Path.Combine(bundleGuess, LauncherResource));

                    if (_initialParams.ContainsKey("Bundle"))
                    {
                        bundleGuess = _initialParams["Bundle"];
                        hasBundle = File.Exists(Path.Combine(bundleGuess, ManifestName)) &&
                                    File.Exists(Path.Combine(bundleGuess, LauncherResource));
                    }

                    try
                    {
                        string so, se;
                        int rc = RunPowerShellCapture(_opsBytes, _opsSha,
                            new Dictionary<string, string> { { "Action", "Status" } },
                            false, false, out so, out se);
                        if (rc != 0 || string.IsNullOrWhiteSpace(so))
                        {
                            checkFailed = true;
                            probeError = RedactSecrets(string.IsNullOrWhiteSpace(se) ? so : se);
                            if (string.IsNullOrWhiteSpace(probeError))
                            {
                                probeError = "Status exitCode=" + rc;
                            }
                        }
                        else
                        {
                            var mDep = Regex.Match(so, "\"deploymentId\"\\s*:\\s*\"([^\"]*)\"");
                            if (mDep.Success) depId = mDep.Groups[1].Value;
                            var mOv = Regex.Match(so, "\"overallStatus\"\\s*:\\s*\"([^\"]*)\"");
                            if (mOv.Success) overall = mOv.Groups[1].Value;
                            var mLk = Regex.Match(so, "\"lockCount\"\\s*:\\s*(\\d+)");
                            if (mLk.Success) int.TryParse(mLk.Groups[1].Value, out lockCount);

                            activeFound = !string.IsNullOrEmpty(depId) &&
                                          !string.Equals(depId, "NONE", StringComparison.OrdinalIgnoreCase);
                            if (!activeFound && !string.Equals(overall, "not_installed", StringComparison.OrdinalIgnoreCase))
                            {
                                checkFailed = true;
                                probeError = "Unexpected Status payload (deploymentId=" + depId + ", overallStatus=" + overall + ")";
                            }
                        }
                    }
                    catch (Exception ex)
                    {
                        checkFailed = true;
                        probeError = RedactSecrets(ex.Message);
                    }

                    SafeUi(() => ApplyCheckResult(checkFailed, probeError, activeFound, depId, overall, lockCount, hasBundle, bundleGuess));
                });
            }

            private void ApplyCheckResult(bool checkFailed, string probeError, bool activeFound, string depId, string overall, int lockCount, bool hasBundle, string bundleGuess)
            {
                _bundlePath = bundleGuess;
                _progressBar.Visible = false;

                _plannedActiveTag = "";
                if (activeFound)
                {
                    var match = Regex.Match(depId, @"^DEP-SIX-PROD-([a-f0-9]{8})\z");
                    if (match.Success)
                        _plannedActiveTag = match.Groups[1].Value;
                    else
                    {
                        checkFailed = true;
                        probeError = "Unrecognized production deployment identity.";
                    }
                }

                if (checkFailed)
                {
                    ResultCode = 1;
                    _stepLabel.Text = "第 1 步 / 共 4 步 · 状态探测失败";
                    _badgeLabel.Text = "已暂停";
                    _badgeLabel.BackColor = DangerBg;
                    _badgeLabel.ForeColor = Danger;
                    _titleLabel.Text = "无法确认当前安装状态，已暂停继续";
                    _descLabel.Text = "本机环境探测未返回明确结果。为防止误判现网状态，安装向导不会自动继续或覆盖目录。";
                    SetDetailsText("探测错误：" + (string.IsNullOrWhiteSpace(probeError) ? "未知错误" : probeError));
                    _toggleDetailsLink.Visible = true;
                    SetPrimaryAction("重试检查", (s, e) => BeginEnvironmentCheck());
                    return;
                }

                if (activeFound && (lockCount > 0 || string.Equals(overall, "locked", StringComparison.OrdinalIgnoreCase)))
                {
                    _stepLabel.Text = "第 1 步 / 共 4 步 · 安全拦截";
                    _badgeLabel.Text = "已暂停";
                    _badgeLabel.BackColor = DangerBg;
                    _badgeLabel.ForeColor = Danger;
                    _titleLabel.Text = "旧版本仍有未完结的任务，已停止覆盖";
                    _descLabel.Text = "检测到当前现网部署（" + depId + "）仍存在写锁或待核验状态。为防止数据丢失，安装向导不会自动强行覆盖或删除旧目录。";
                    SetDetailsText("部署：" + depId + "\r\n状态：" + overall + "\r\n占用锁数量：" + lockCount + "\r\n建议：请先在工作台完结当前任务，或通过独立授权安全归档旧部署。");
                    _toggleDetailsLink.Visible = true;
                    SetPrimaryAction("打开工作台", (s, e) => OpenUrl("http://127.0.0.1:8766/"));
                    return;
                }

                if (activeFound && lockCount == 0 &&
                    (string.Equals(overall, "degraded", StringComparison.OrdinalIgnoreCase) ||
                     string.Equals(overall, "action_required", StringComparison.OrdinalIgnoreCase)))
                {
                    _plannedAction = "Heal";
                    _stepLabel.Text = "第 2 步 / 共 4 步 · 自愈修复";
                    _badgeLabel.Text = "需修复";
                    _badgeLabel.BackColor = WarnBg;
                    _badgeLabel.ForeColor = Warn;
                    _titleLabel.Text = "检测到现网服务异常，可一键自愈修复";
                    _descLabel.Text = "当前部署（" + depId + "）存在未就绪的服务或代理组件，且无活动写锁。向导将安全拉起服务与调度，不会删除或改动历史账本。";
                    SetDetailsText("当前部署：" + depId + "\r\n整体状态：" + overall + "\r\n占用锁数量：0\r\n将执行受保护 Heal 自愈流程。");
                    _toggleDetailsLink.Visible = true;
                    SetPrimaryAction("授权并自愈", (s, e) => ExecutePlannedAction());
                    return;
                }

                if (activeFound)
                {
                    _plannedAction = "Retire";
                    _stepLabel.Text = "第 2 步 / 共 4 步 · 确认归档";
                    _badgeLabel.Text = "需归档";
                    _badgeLabel.BackColor = WarnBg;
                    _badgeLabel.ForeColor = Warn;
                    _titleLabel.Text = "检测到旧部署，需先安全归档旧版本";
                    _descLabel.Text = "将依次执行：① 停稳旧服务与桌面代理；② 封存工作树并校验无打开写句柄；③ 将旧账本完整保留至 -retired 目录（若仍存在未完结任务或待审批队列，门禁会自动拦截并保持原状）。";
                    SetDetailsText("当前部署：" + depId + "\r\n当前暂不支持原地直接覆盖升级，需先完整归档旧版本。");
                    _toggleDetailsLink.Visible = true;
                    SetPrimaryAction("授权并归档", (s, e) => ExecutePlannedAction());
                    return;
                }

                if (!hasBundle)
                {
                    _stepLabel.Text = "第 1 步 / 共 4 步 · 缺少候选目录";
                    _badgeLabel.Text = "待选择";
                    _badgeLabel.BackColor = BgSubtle;
                    _badgeLabel.ForeColor = InkSecondary;
                    _titleLabel.Text = "请选择包含安装清单的发布目录";
                    _descLabel.Text = "当前目录未找到 manifest.json 与安装启动脚本，请选择完整的候选发布包目录后继续验证签名并安装。";
                    SetPrimaryAction("选择目录…", (s, e) => PickBundleDirectory());
                    return;
                }

                PrepareFreshInstallStep2(bundleGuess);
            }

            private void PickBundleDirectory()
            {
                using (var dlg = new FolderBrowserDialog { Description = "选择 Team up 发布候选目录（含 manifest.json）" })
                {
                    if (dlg.ShowDialog(this) != DialogResult.OK) return;
                    if (File.Exists(Path.Combine(dlg.SelectedPath, ManifestName)) &&
                        File.Exists(Path.Combine(dlg.SelectedPath, LauncherResource)))
                    {
                        PrepareFreshInstallStep2(dlg.SelectedPath);
                    }
                    else
                    {
                        _descLabel.Text = "所选目录缺少 manifest.json 或 Start-SixHostSharedPilot.ps1，请重新选择完整发布目录。";
                    }
                }
            }

            private void PrepareFreshInstallStep2(string bundleDir)
            {
                try
                {
                    string resolvedDir = Path.GetFullPath(bundleDir);
                    string manifestPath = CheckedPath(Path.Combine(resolvedDir, ManifestName), false);
                    string launcherPath = CheckedPath(Path.Combine(resolvedDir, LauncherResource), false);
                    string manifestSha = HashFile(manifestPath);
                    string expectedManifest;
                    if (_initialParams.TryGetValue("ManifestSha256", out expectedManifest))
                        RequirePin(manifestSha, expectedManifest, ManifestName);
                    string launcherSha = HashFile(launcherPath);
                    string embeddedLauncherSha = HashBytes(_launcherBytes);
                    if (!string.Equals(launcherSha, embeddedLauncherSha, StringComparison.OrdinalIgnoreCase))
                    {
                        _stepLabel.Text = "第 2 步 / 共 4 步 · 校验不匹配";
                        _badgeLabel.Text = "已拒绝";
                        _badgeLabel.BackColor = DangerBg;
                        _badgeLabel.ForeColor = Danger;
                        _titleLabel.Text = "发布包校验未通过，已拒绝安装";
                        _descLabel.Text = "所选目录中的启动脚本与当前安装程序内嵌校验不一致，已拒绝安装。请确认发布目录与安装程序版本一致。";
                        SetDetailsText("目录脚本摘要：" + launcherSha + "\r\n内嵌预期摘要：" + embeddedLauncherSha);
                        _toggleDetailsLink.Visible = true;
                        SetPrimaryAction("重新选择目录…", (s, e) => PickBundleDirectory());
                        return;
                    }
                    _bundlePath = resolvedDir;
                    _manifestSha = manifestSha;
                    _launcherSha = launcherSha;
                    _runtimePath = _initialParams.ContainsKey("RuntimeArchive") ? _initialParams["RuntimeArchive"] : "";
                    _plannedAction = "Install";
                    _stepLabel.Text = "第 2 步 / 共 4 步 · 确认安装";
                    _badgeLabel.Text = "全新安装";
                    _badgeLabel.BackColor = ReadyBg;
                    _badgeLabel.ForeColor = Ready;
                    _titleLabel.Text = "已核对发布包校验摘要，准备全新安装";
                    _descLabel.Text = "接下来将请求一次系统管理员授权（UAC）：创建受保护目录与隔离服务账号，登记本地调度与审批窗口。";
                    string manifestPreview = _manifestSha.Length >= 16 ? _manifestSha.Substring(0, 16) : _manifestSha;
                    string opsPreview = _opsSha.Length >= 16 ? _opsSha.Substring(0, 16) : _opsSha;
                    SetDetailsText("安装源目录：" + _bundlePath + "\r\nManifest 摘要：" + manifestPreview + "…\r\n脚本内嵌摘要：" + opsPreview + "…");
                    _toggleDetailsLink.Visible = true;
                    SetPrimaryAction("授权并安装", (s, e) => ExecutePlannedAction());
                }
                catch (Exception ex)
                {
                    _stepLabel.Text = "第 1 步 / 共 4 步 · 读取发布包失败";
                    _badgeLabel.Text = "已拒绝";
                    _badgeLabel.BackColor = DangerBg;
                    _badgeLabel.ForeColor = Danger;
                    _titleLabel.Text = "无法读取所选发布目录";
                    _descLabel.Text = "请确认发布目录完整且包含未损坏的 manifest.json 与启动脚本后重试。";
                    SetDetailsText(RedactSecrets(ex.Message));
                    _toggleDetailsLink.Visible = true;
                    SetPrimaryAction("重新选择目录…", (s, e) => PickBundleDirectory());
                }
            }

            private void ExecutePlannedAction()
            {
                _primaryBtn.Enabled = false;
                _secondaryBtn.Enabled = false;
                _stepLabel.Text = "第 3 步 / 共 4 步 · 正在执行";
                _badgeLabel.Text = "进行中";
                _badgeLabel.BackColor = BgSubtle;
                _badgeLabel.ForeColor = Accent;
                _titleLabel.Text = _plannedAction == "Retire"
                    ? "正在安全停机并归档旧版本…"
                    : (_plannedAction == "Heal" ? "正在自愈修复现网服务与代理…" : "正在写入受保护目录与系统服务…");
                _descLabel.Text = "请在出现系统权限确认弹窗时点「是」，操作期间请勿关闭向导。";
                _progressBar.Style = ProgressBarStyle.Marquee;
                _progressBar.MarqueeAnimationSpeed = 30;
                _progressBar.Visible = true;

                ThreadPool.QueueUserWorkItem(_ =>
                {
                    int rc = 1;
                    string errText = "";
                    bool uacCancelled = false;
                    try
                    {
                        var args = new Dictionary<string, string>();
                        if (_plannedAction == "Install")
                        {
                            args["Bundle"] = _bundlePath;
                            args["ManifestSha256"] = _manifestSha;
                            args["LauncherSha256"] = _launcherSha;
                            if (!string.IsNullOrEmpty(_runtimePath)) args["RuntimeArchive"] = _runtimePath;
                        }
                        else
                        {
                            if (string.IsNullOrEmpty(_plannedActiveTag))
                                throw new InvalidOperationException("Verified deployment identity is required.");
                            args["ActiveTag"] = _plannedActiveTag;
                        }
                        if (IsAdministrator())
                        {
                            args["Action"] = _plannedAction;
                            args["ElevatedAttempt"] = "true";
                            string so, se;
                            rc = RunPowerShellCapture(_opsBytes, _opsSha, args, false, true, out so, out se);
                            if (rc != 0) errText = string.IsNullOrWhiteSpace(se) ? so : se;
                        }
                        else
                        {
                            rc = Elevate(_plannedAction, args, _opsSha);
                        }
                    }
                    catch (Win32Exception wex)
                    {
                        if (wex.NativeErrorCode == 1223)
                        {
                            uacCancelled = true;
                            rc = 1223;
                        }
                        else
                        {
                            errText = wex.Message;
                            rc = wex.NativeErrorCode != 0 ? wex.NativeErrorCode : 1;
                        }
                    }
                    catch (Exception ex)
                    {
                        errText = ex.Message;
                        rc = 1;
                    }
                    SafeUi(() => FinishWizard(rc, errText, uacCancelled));
                });
            }

            private void FinishWizard(int rc, string errText, bool uacCancelled)
            {
                ResultCode = rc;
                _progressBar.Visible = false;
                _secondaryBtn.Enabled = true;

                if (uacCancelled)
                {
                    _stepLabel.Text = "第 2 步 / 共 4 步 · 已取消授权";
                    _badgeLabel.Text = "未授权";
                    _badgeLabel.BackColor = WarnBg;
                    _badgeLabel.ForeColor = Warn;
                    _titleLabel.Text = "已取消管理员授权，未改动本机环境";
                    _descLabel.Text = "你取消了系统权限确认（UAC），现网目录、账本与服务均保持原状。确认后可重新尝试授权。";
                    SetDetailsText("操作已安全取消（UAC 1223）。");
                    _toggleDetailsLink.Visible = true;
                    SetPrimaryAction("重新授权", (s, e) => ExecutePlannedAction());
                    return;
                }

                _stepLabel.Text = "第 4 步 / 共 4 步 · " + (rc == 0 ? "已完成" : "未能完成");

                if (rc == 0)
                {
                    _badgeLabel.Text = "已完成";
                    _badgeLabel.BackColor = ReadyBg;
                    _badgeLabel.ForeColor = Ready;
                    _titleLabel.Text = _plannedAction == "Retire"
                        ? "旧部署已安全归档至 -retired 目录"
                        : (_plannedAction == "Heal" ? "现网部署已完成自愈修复" : "Team up 已安装并完成自检");
                    _descLabel.Text = _plannedAction == "Retire"
                        ? "历史账本与工作树均已完整保留，您可以继续全新安装新版本。"
                        : "系统服务与隔离组件已就绪，点击下方按钮打开工作台。";
                    SetPrimaryAction(_plannedAction == "Retire" ? "关闭向导" : "打开工作台", (s, e) =>
                    {
                        if (_plannedAction != "Retire") OpenUrl("http://127.0.0.1:8766/");
                        Close();
                    });
                    return;
                }

                _badgeLabel.Text = "已暂停";
                _badgeLabel.BackColor = DangerBg;
                _badgeLabel.ForeColor = Danger;
                _titleLabel.Text = "操作未能完成，现有部署已保持原状";
                _descLabel.Text = "未对现网或历史账本做不可逆改写。请展开核对细节或复制脱敏诊断查看原因。";
                string sanitizedErr = RedactSecrets(errText);
                SetDetailsText("Action=" + _plannedAction + " ExitCode=" + rc +
                    (string.IsNullOrEmpty(sanitizedErr) ? "" : ("\r\n" + sanitizedErr)));
                _toggleDetailsLink.Visible = true;
                SetPrimaryAction("复制脱敏诊断", (s, e) =>
                {
                    try { Clipboard.SetText(_diagnosticSummary); } catch { }
                });
            }

            private static void OpenUrl(string url)
            {
                try { Process.Start(new ProcessStartInfo(url) { UseShellExecute = true }); } catch { }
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
