#!/bin/sh
# Rebuild the compiler module and check its fingerprint.
#
#   build.sh [--print-only] [--jobs N] [WORK_FOLDER]
#
# WORK_FOLDER must be new or empty (default: a new temporary folder). Everything is
# downloaded into it, and the module is left there as chialisp-wasi.wasm.
# --print-only: print the SHA-256 without comparing (after changing the driver).
set -eu

# Start again with an empty environment, so that CARGO_HOME, RUSTFLAGS, CC and the like
# cannot reach the build. Only proxy and certificate settings are passed on.
if [ "${1-}" != --clean-env ]; then
    exec env -i PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin LC_ALL=C \
        ${http_proxy+"http_proxy=$http_proxy"} ${https_proxy+"https_proxy=$https_proxy"} \
        ${no_proxy+"no_proxy=$no_proxy"} ${HTTPS_PROXY+"HTTPS_PROXY=$HTTPS_PROXY"} \
        ${NO_PROXY+"NO_PROXY=$NO_PROXY"} ${SSL_CERT_FILE+"SSL_CERT_FILE=$SSL_CERT_FILE"} \
        ${SSL_CERT_DIR+"SSL_CERT_DIR=$SSL_CERT_DIR"} ${TMPDIR+"TMPDIR=$TMPDIR"} \
        /bin/sh "$0" --clean-env "$@"
fi
shift

die() { echo "build.sh: $*" >&2; exit 1; }
HERE=$(cd -- "$(dirname -- "$0")" && pwd -P)
check=yes jobs= work=
while [ $# -gt 0 ]; do
    case $1 in
        --print-only) check=no ;;
        --jobs) [ $# -gt 1 ] || die "--jobs needs a number"; jobs=$2; shift ;;
        -*) die "unknown option $1" ;;
        *) [ -z "$work" ] || die "one work folder only"; work=$1 ;;
    esac
    shift
done

[ "$(uname -s) $(uname -m)" = "Linux x86_64" ] || die "x86_64 Linux only"
for tool in curl tar xz gzip sha256sum cc; do
    command -v $tool >/dev/null || die "please install: $tool (cc means a C compiler such as gcc)"
done
[ ! -e /.cargo/config ] && [ ! -e /.cargo/config.toml ] || die "/.cargo/config would change the build"

[ -n "$work" ] || work=$(mktemp -d)
mkdir -p -- "$work"
[ -z "$(ls -A -- "$work")" ] || die "the work folder must be empty: $work"
W=$(cd -- "$work" && pwd -P)
case $W in *[!A-Za-z0-9/._+-]*) die "the work folder's path may only hold letters, digits and / . _ + -" ;; esac
mkdir "$W/dl" "$W/unpack" "$W/home" "$W/cargo" "$W/build" "$W/wasisdk"

fetch() { # url sha256
    f=$W/dl/${1##*/}
    echo "downloading ${1##*/}" >&2
    curl -q --proto '=https' --tlsv1.2 -sSfL --retry 3 -o "$f" "$1"
    echo "$2  $f" | sha256sum -c --status || die "wrong SHA-256 for ${1##*/}"
}

# Rust 1.97.1, from the official release files.
rust() { # name sha256
    fetch "https://static.rust-lang.org/dist/$1.tar.xz" "$2"
    tar -C "$W/unpack" -xJf "$W/dl/$1.tar.xz"
    sh "$W/unpack/$1/install.sh" --prefix="$W/rust" --disable-ldconfig >/dev/null
}
rust rustc-1.97.1-x86_64-unknown-linux-gnu    9819d0a32d56bd339585319c80260e332779f5541fd66838ab7e016d6c814819
rust cargo-1.97.1-x86_64-unknown-linux-gnu    e1be5f5ff7f7f80ca506fb65770b759edbdc6d303781ed71c5de8ec8a8394779
rust rust-std-1.97.1-x86_64-unknown-linux-gnu 1c1e704ae80126b7de34f72ea2825f7fd01736dec20732faed47374b95282fba
rust rust-std-1.97.1-wasm32-wasip1            40ab01f39c0d99d4537e67463fae623d4ced762f2f1e344e87b01529e0864075

# wasi-sdk 35.0: compiles the C code among the crates.
fetch https://github.com/WebAssembly/wasi-sdk/releases/download/wasi-sdk-35/wasi-sdk-35.0-x86_64-linux.tar.gz \
    92848e3c1e3ba924d88489232ab916af7e7ff143ae9dd5f0e437ee0ba4e88d72
tar -C "$W/wasisdk" --strip-components=1 -xzf "$W/dl/wasi-sdk-35.0-x86_64-linux.tar.gz"

cp -R "$HERE/Cargo.toml" "$HERE/Cargo.lock" "$HERE/src" "$W/build/"

export HOME="$W/home" CARGO_HOME="$W/cargo" CARGO_TARGET_DIR="$W/build/target"
export PATH="$W/rust/bin:$PATH" RUSTC="$W/rust/bin/rustc"
export CARGO_INCREMENTAL=0 SOURCE_DATE_EPOCH=0
export CC_wasm32_wasip1="$W/wasisdk/bin/clang" AR_wasm32_wasip1="$W/wasisdk/bin/llvm-ar"
# The work folder's name must not end up in the module.
export CFLAGS_wasm32_wasip1="--sysroot=$W/wasisdk/share/wasi-sysroot -ffile-prefix-map=$W=/work"

flags=
flag() { flags="$flags${flags:+$(printf '\037')}$1"; }
flag "--remap-path-prefix=$W=/work"
# A second stack of 16 MiB inside the module's memory.
flag -Clink-arg=-zstack-size=16777216
# Calls that src/main.rs stands in front of.
for call in __wasi_path_open __wasi_path_filestat_get __wasi_fd_fdstat_get __wasi_fd_filestat_get __wasi_fd_read realloc; do
    flag "-Clink-arg=--wrap=$call"
done

# Run from /, so that no .cargo/config of a folder above is picked up. --locked fetches
# exactly the crates and the upstream commit named in Cargo.lock.
cd /
CARGO_ENCODED_RUSTFLAGS=$flags "$W/rust/bin/cargo" build --manifest-path "$W/build/Cargo.toml" \
    --locked --release --target wasm32-wasip1 ${jobs:+--jobs "$jobs"} >&2

cp "$W/build/target/wasm32-wasip1/release/chialisp-wasi.wasm" "$W/chialisp-wasi.wasm"
got=$(sha256sum "$W/chialisp-wasi.wasm" | cut -d' ' -f1)
echo "module: $W/chialisp-wasi.wasm"
echo "sha256: $got"
if [ $check = yes ]; then
    want=$(cut -d' ' -f1 "$HERE/SHA256")
    [ "$got" = "$want" ] || die "SHA-256 differs from the recorded $want"
    echo "matches the recorded SHA-256"
fi
