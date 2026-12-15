class Bandgit < Formula
  include Language::Python::Virtualenv

  desc "Git-style version control, cloud lazy-fetch & diff for macOS GarageBand (.band) projects"
  homepage "https://github.com/junnnnnw00/bandgit"
  url "https://github.com/junnnnnw00/bandgit/archive/refs/tags/v0.1.0.tar.gz"
  # Run `shasum -a 256 v0.1.0.tar.gz` after creating the GitHub release tag to pin sha256
  license "MIT"

  depends_on "python@3.12"
  depends_on "ffmpeg" => :recommended

  def install
    virtualenv_install_with_resources
  end

  test do
    assert_match "bandgit", shell_output("#{bin}/bandgit --version")
  end
end
