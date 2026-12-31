#!/bin/sh
# Builds the programs in ../programs. On a Mac: one for both kinds of Mac, and the one for Windows if mingw-w64 is there.
# In Git Bash on Windows: only the one for Windows.
# Needs on a Mac: rustup target add aarch64-apple-darwin x86_64-apple-darwin. For Windows too: rustup target add x86_64-pc-windows-gnu; brew install mingw-w64
# Needs on Windows: rustup target add x86_64-pc-windows-gnu, and MinGW's gcc in the PATH
set -e
cd "$(dirname "$0")"
name=blender-roblox-mcp windows=x86_64-pc-windows-gnu
if [ "$(uname)" = Darwin ]; then
	cargo=$HOME/.cargo here=$PWD targets="aarch64-apple-darwin x86_64-apple-darwin"
	if command -v x86_64-w64-mingw32-gcc >/dev/null; then
		targets="$targets $windows"
	else
		windows=
		echo "No mingw-w64: the Windows program stays as it is"
	fi
else
	cargo=$(cygpath -w "$HOME/.cargo") here=$(cygpath -w "$PWD") targets=$windows
fi
# Keeps this computer's folder names out of the programs. \037 separates the flags, so folder names may have spaces
export CARGO_ENCODED_RUSTFLAGS="$(printf '%s\037%s' "--remap-path-prefix=$cargo=cargo" "--remap-path-prefix=$here=mcp")"
export MACOSX_DEPLOYMENT_TARGET=11.0
for target in $targets; do
	cargo build --release --locked --target $target
done
mkdir -p ../programs
if [ -n "$windows" ]; then
	cp target/$windows/release/$name.exe ../programs/$name.exe
fi
if [ "$(uname)" = Darwin ]; then
	lipo -create -output ../programs/$name target/aarch64-apple-darwin/release/$name target/x86_64-apple-darwin/release/$name
	codesign --force --sign - ../programs/$name
fi
