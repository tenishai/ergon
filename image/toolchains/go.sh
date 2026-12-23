#!/bin/sh
# Go for wrights that work on Go repos. The official tarball, pinned by version and checked
# against the sha256 go.dev/dl publishes. To move it: change VERSION and both sums.
set -eu
VERSION=1.27.5
case "$(dpkg --print-architecture)" in
  amd64) arch=amd64; sum=174b28eaedab04ef98bf14ee72d24122d14f66fcde618c76028b61d9f88fff91 ;;
  arm64) arch=arm64; sum=6646f0fca41f88090aef3ebbfc2b93a80b33c329f16f8a140302809eea0ebbdb ;;
  *) echo "go.sh: no Go build pinned for $(dpkg --print-architecture)" >&2; exit 1 ;;
esac
f="go$VERSION.linux-$arch.tar.gz"
curl -fsSL -o "/tmp/$f" "https://go.dev/dl/$f"
echo "$sum  /tmp/$f" | sha256sum -c -
tar -xzf "/tmp/$f" -C /usr/local --no-same-owner
rm -f "/tmp/$f"
ln -s /usr/local/go/bin/go /usr/local/go/bin/gofmt /usr/local/bin/
go version
