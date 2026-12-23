#!/bin/sh
# Node.js for the wright image: pi (the wright coder engine) needs Node >= 22.19, and Debian
# bookworm ships 18. The official tarball, pinned by version and checked against the sha256
# nodejs.org publishes for it (SHASUMS256.txt). To move it: change VERSION and both sums.
set -eu
VERSION=26.15.1
case "$(dpkg --print-architecture)" in
  amd64) arch=x64;   sum=1866b4e5a0116e006cdffd40c32980429760613406df18fa5e8900efd0a662cd ;;
  arm64) arch=arm64; sum=445cbe20f8dd106dabd470c81bcb0f7758684dac81dc2b68dffcb8af6de927b5 ;;
  *) echo "node.sh: no Node build pinned for $(dpkg --print-architecture)" >&2; exit 1 ;;
esac
# Node 26's binary links libatomic, which the slim base doesn't carry.
apt-get update -q && apt-get install -y -q --no-install-recommends libatomic1 && rm -rf /var/lib/apt/lists/*
f="node-v$VERSION-linux-$arch.tar.gz"
curl -fsSL -o "/tmp/$f" "https://nodejs.org/dist/v$VERSION/$f"
echo "$sum  /tmp/$f" | sha256sum -c -
tar -xzf "/tmp/$f" -C /usr/local --strip-components=1 --no-same-owner \
  --exclude='*/CHANGELOG.md' --exclude='*/README.md' --exclude='*/LICENSE' --exclude='*/include' --exclude='*/share/doc'
rm -f "/tmp/$f"
node --version
