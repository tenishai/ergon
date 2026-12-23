#!/bin/sh
# git over SSH through the set's egress proxy: ssh, and the OpenBSD nc that speaks HTTP
# CONNECT (`ProxyCommand=nc -X connect -x <proxy>:4750 %h %p`, to ssh.github.com:443).
# A wright pushes with a deploy key until it has a bot account (knowledge 6894).
set -eu
apt-get update -q
apt-get install -y -q --no-install-recommends openssh-client netcat-openbsd
rm -rf /var/lib/apt/lists/*
ssh -V
nc -h 2>&1 | grep -q -- '-X proxy_protocol'
