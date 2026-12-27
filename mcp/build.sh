#!/bin/sh
# Builds the programs in ../programs on a Mac: one for both kinds of Mac, one for Windows.
# Needs: rustup target add aarch64-apple-darwin x86_64-apple-darwin x86_64-pc-windows-gnu; brew install mingw-w64
set -e
cd "$(dirname "$0")"
name=blender-roblox-mcp
# Keeps this computer's folder names out of the programs. \037 separates the flags, so folder names may have spaces
export CARGO_ENCODED_RUSTFLAGS="$(printf '%s\037%s' "--remap-path-prefix=$HOME/.cargo=cargo" "--remap-path-prefix=$PWD=mcp")"
export MACOSX_DEPLOYMENT_TARGET=11.0
for target in aarch64-apple-darwin x86_64-apple-darwin x86_64-pc-windows-gnu; do
	cargo build --release --locked --target $target
done
mkdir -p ../programs
lipo -create -output ../programs/$name target/aarch64-apple-darwin/release/$name target/x86_64-apple-darwin/release/$name
codesign --force --sign - ../programs/$name
cp target/x86_64-pc-windows-gnu/release/$name.exe ../programs/$name.exe
