#!/usr/bin/env bash
# Source this from ~/xxx to use the project-local Rust toolchain.
export RUSTUP_HOME="$HOME/.rustup"
export CARGO_HOME="$HOME/.cargo"
export PATH="$CARGO_HOME/bin:$PATH"
