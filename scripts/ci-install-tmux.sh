#!/bin/bash
# For Ubuntu runners: guarded prompts need #{bracket_paste_flag}, new in tmux 3.7; 24.04 has 3.4.
set -euo pipefail
version=3.7c
sha256=7c60cae9a0e25288e2e24750aafc9e8800fc7fd4555e447e1b29ee4201cfb3bf
sudo apt-get update
sudo apt-get install -y libevent-dev libncurses-dev bison build-essential pkg-config
build=$(mktemp -d)
curl -sSfL -o "$build/tmux.tar.gz" "https://github.com/tmux/tmux/releases/download/$version/tmux-$version.tar.gz"
echo "$sha256  $build/tmux.tar.gz" | sha256sum -c -
tar xzf "$build/tmux.tar.gz" -C "$build"
cd "$build/tmux-$version"
./configure --prefix=/usr/local >/dev/null
make -j"$(nproc)" >/dev/null
sudo make install >/dev/null
tmux -V
