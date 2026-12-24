cask "team-up" do
  version "0.9.0"
  # Release pipeline (release-desktop.yml) replaces :no_check with the published DMG SHA-256.
  sha256 :no_check

  depends_on arch: :arm64

  url "https://github.com/tiboman310/team-up/releases/download/v#{version}/Team.Up_#{version}_aarch64.dmg"
  name "Team Up"
  desc "Local multi-agent orchestration workbench powered by a Tauri v2 Rust shell"
  homepage "https://github.com/tiboman310/team-up"

  livecheck do
    url :url
    strategy :github_latest
  end

  app "Team Up.app"

  zap trash: [
    "~/Library/Application Support/dev.teamup.workbench",
    "~/Library/Caches/dev.teamup.workbench",
    "~/Library/Preferences/dev.teamup.workbench.plist",
    "~/Library/Saved Application State/dev.teamup.workbench.savedState",
  ]
end
