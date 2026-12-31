#!/bin/sh
# The four scanners Nemesis runs, for the `-scan` image: her runner's container in a rendered set,
# which has no Docker to run them in. At the versions src/ergon/nemesis.py pins (a test holds the two
# together). trufflehog and osv-scanner are the projects' own releases, checked against the sha256
# each publishes. gitleaks is built here: its newest release (March 2026) carries Go 1.24.11 and two
# old modules with known high and critical flaws. Drop that when a gitleaks built on a current Go ships.
set -eu
GITLEAKS=8.30.1
GITLEAKS_COMMIT=83d9cd684c87d95d656c1458ef04895a7f1cbd8e
TRUFFLEHOG=3.101.0
OSV_SCANNER=2.8.1
case "$(dpkg --print-architecture)" in
  amd64)
    arch=amd64
    th_sum=6e23e5a51c4be627243c31300c3b00f0aa8582d8de691c6be1d0a0b4e4108b67
    osv_sum=57f5f728d1d2e5fe74c38e9e900d3ce707316b206360cfc3a798eb997d183b1f ;;
  arm64)
    arch=arm64
    th_sum=24238c8ce1fd697755db00a229378c629e1f99bef43649e26632e845c3dcf0ea
    osv_sum=883a9bd165b837e92a745ec87d7a307d663420009f553d1a78415a399a7d63fc ;;
  *) echo "scanners: nothing pinned for $(dpkg --print-architecture)" >&2; exit 1 ;;
esac
tmp=$(mktemp -d)
get() { # url sha256 file
  curl -fsSL -o "$tmp/$3" "https://github.com/$1"
  echo "$2  $tmp/$3" | sha256sum -c -
}
get "trufflesecurity/trufflehog/releases/download/v$TRUFFLEHOG/trufflehog_${TRUFFLEHOG}_linux_$arch.tar.gz" "$th_sum" trufflehog.tgz
get "google/osv-scanner/releases/download/v$OSV_SCANNER/osv-scanner_linux_$arch" "$osv_sum" osv-scanner
# Go only for this step, and gone before the layer ends. The module checksum database vouches for the modules.
sh "$(dirname "$0")/../toolchains/go.sh"
git clone -q --depth 1 -b "v$GITLEAKS" https://github.com/gitleaks/gitleaks "$tmp/src"
[ "$(git -C "$tmp/src" rev-parse HEAD)" = "$GITLEAKS_COMMIT" ] || { echo "scanners: the gitleaks tag moved" >&2; exit 1; }
( cd "$tmp/src"
  export GOPATH="$tmp/go" GOCACHE="$tmp/gocache" GOTOOLCHAIN=local GOFLAGS=-modcacherw CGO_ENABLED=0
  go get golang.org/x/text@v0.39.0 github.com/klauspost/compress@v1.20.2
  go build -trimpath -ldflags "-s -w -X=github.com/zricethezav/gitleaks/v8/version.Version=$GITLEAKS" -o "$tmp/gitleaks" . )
rm -rf /usr/local/go /usr/local/bin/go /usr/local/bin/gofmt
tar -xzf "$tmp/trufflehog.tgz" -C "$tmp" trufflehog
install -m 0755 "$tmp/gitleaks" "$tmp/trufflehog" "$tmp/osv-scanner" /usr/local/bin/
rm -rf "$tmp"
# semgrep in a venv of its own: its dependencies aren't ergon's.
uv venv -q /opt/semgrep
VIRTUAL_ENV=/opt/semgrep uv pip install -q --no-cache --require-hashes -r "$(dirname "$0")/requirements.txt"
ln -s /opt/semgrep/bin/semgrep /opt/semgrep/bin/pysemgrep /usr/local/bin/
gitleaks version && trufflehog --version && osv-scanner --version && semgrep --version
