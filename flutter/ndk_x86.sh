#!/usr/bin/env bash

#
# Fix OpenSSL build with Android NDK clang on 32-bit architectures
#

export CFLAGS="-DBROKEN_CLANG_ATOMICS"
export CXXFLAGS="-DBROKEN_CLANG_ATOMICS"


BUILDTYPE=$1

function build {
  BUILDTYPE=$1

  case "$BUILDTYPE" in
  release)
     bash ./flutter/build_android_deps.sh x86
     rustup target add i686-linux-android
     cargo ndk --platform 21 --target i686-linux-android build --locked --release --features flutter
     mkdir -p ./flutter/android/app/src/main/jniLibs/x86
     cp ./target/i686-linux-android/release/liblibbd.so ./flutter/android/app/src/main/jniLibs/x86/libbd.so
     ;;
  debug)
     bash ./flutter/build_android_deps.sh x86
     rustup target add i686-linux-android
     cargo ndk --platform 21 --target i686-linux-android build --locked --features flutter
     mkdir -p ./flutter/android/app/src/main/jniLibs/x86
     cp ./target/i686-linux-android/debug/liblibbd.so ./flutter/android/app/src/main/jniLibs/x86/libbd.so
     ;;
  *)
     echo "ERROR: BUILDTYPE must be release or debug" >&2
     return 1
  esac
}
if [ ! -z "$BUILDTYPE" ]; then
  build "$BUILDTYPE"
else
  echo "Usage: ndk_x86.sh BUILDTYPE(release or debug)" >&2
  exit 1
fi
