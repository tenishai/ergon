#!/bin/sh
# The four scanners Nemesis runs, for the `-scan` image: her runner's container in a rendered set,
# which has no Docker to run them in. Each is the project's own release, checked against the sha256
# it publishes, at the version src/ergon/nemesis.py pins (a test holds the two together).
set -eu
GITLEAKS=8.30.1
TRUFFLEHOG=3.101.0
OSV_SCANNER=2.8.1
case "$(dpkg --print-architecture)" in
  amd64)
    gl=x64 arch=amd64
    gl_sum=551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb
    th_sum=6e23e5a51c4be627243c31300c3b00f0aa8582d8de691c6be1d0a0b4e4108b67
    osv_sum=57f5f728d1d2e5fe74c38e9e900d3ce707316b206360cfc3a798eb997d183b1f ;;
  arm64)
    gl=arm64 arch=arm64
    gl_sum=e4a487ee7ccd7d3a7f7ec08657610aa3606637dab924210b3aee62570fb4b080
    th_sum=24238c8ce1fd697755db00a229378c629e1f99bef43649e26632e845c3dcf0ea
    osv_sum=883a9bd165b837e92a745ec87d7a307d663420009f553d1a78415a399a7d63fc ;;
  *) echo "scanners: nothing pinned for $(dpkg --print-architecture)" >&2; exit 1 ;;
esac
tmp=$(mktemp -d)
get() { # url sha256 file
  curl -fsSL -o "$tmp/$3" "https://github.com/$1"
  echo "$2  $tmp/$3" | sha256sum -c -
}
get "gitleaks/gitleaks/releases/download/v$GITLEAKS/gitleaks_${GITLEAKS}_linux_$gl.tar.gz" "$gl_sum" gitleaks.tgz
get "trufflesecurity/trufflehog/releases/download/v$TRUFFLEHOG/trufflehog_${TRUFFLEHOG}_linux_$arch.tar.gz" "$th_sum" trufflehog.tgz
get "google/osv-scanner/releases/download/v$OSV_SCANNER/osv-scanner_linux_$arch" "$osv_sum" osv-scanner
tar -xzf "$tmp/gitleaks.tgz" -C "$tmp" gitleaks
tar -xzf "$tmp/trufflehog.tgz" -C "$tmp" trufflehog
install -m 0755 "$tmp/gitleaks" "$tmp/trufflehog" "$tmp/osv-scanner" /usr/local/bin/
rm -rf "$tmp"
# semgrep in a venv of its own: its dependencies aren't ergon's.
uv venv -q /opt/semgrep
VIRTUAL_ENV=/opt/semgrep uv pip install -q --no-cache --require-hashes -r "$(dirname "$0")/requirements.txt"
ln -s /opt/semgrep/bin/semgrep /opt/semgrep/bin/pysemgrep /usr/local/bin/
gitleaks version && trufflehog --version && osv-scanner --version && semgrep --version
