cask "team-up" do
  arch arm: "aarch64", intel: "x64"

  version "0.8.8"
  sha256 :no_check

  url "https://github.com/tiboman310/team-up/releases/download/v#{version}/Team-Up_#{version}_#{arch}.dmg",
      verified: "github.com/tiboman310/team-up/"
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
