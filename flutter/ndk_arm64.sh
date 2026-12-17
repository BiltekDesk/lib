#!/usr/bin/env bash

BUILDTYPE=$1

function build {
  BUILDTYPE=$1

  case "$BUILDTYPE" in
  release)
     bash ./flutter/build_android_deps.sh arm64-v8a
     rustup target add aarch64-linux-android 
     cargo ndk --platform 21 --target aarch64-linux-android build --locked --release --features flutter,hwcodec
     mkdir -p ./flutter/android/app/src/main/jniLibs/arm64-v8a
     cp ./target/aarch64-linux-android/release/liblibbd.so ./flutter/android/app/src/main/jniLibs/arm64-v8a/libbd.so
     ;;
  debug)
     bash ./flutter/build_android_deps.sh arm64-v8a
     rustup target add aarch64-linux-android 
     cargo ndk --platform 21 --target aarch64-linux-android build --locked --features flutter,hwcodec
     mkdir -p ./flutter/android/app/src/main/jniLibs/arm64-v8a
     cp ./target/aarch64-linux-android/debug/liblibbd.so ./flutter/android/app/src/main/jniLibs/arm64-v8a/libbd.so
     ;;
  *)
     echo "ERROR: BUILDTYPE must be release or debug" >&2
     return 1
  esac
}
if [ ! -z "$BUILDTYPE" ]; then
  build "$BUILDTYPE"
else
  echo "Usage: ndk_arm64.sh BUILDTYPE(release or debug)" >&2
  exit 1
fi
