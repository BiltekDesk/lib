#!/usr/bin/env bash

BUILDTYPE=$1

function build {
  BUILDTYPE=$1

  case "$BUILDTYPE" in
  release)
     bash ./flutter/build_android_deps.sh x86_64
     rustup target add x86_64-linux-android
     cargo ndk --platform 21 --target x86_64-linux-android build --locked --release --features flutter
     mkdir -p ./flutter/android/app/src/main/jniLibs/x86_64
     cp ./target/x86_64-linux-android/release/liblibbd.so ./flutter/android/app/src/main/jniLibs/x86_64/libbd.so
     ;;
  debug)
     bash ./flutter/build_android_deps.sh x86_64
     rustup target add x86_64-linux-android
     cargo ndk --platform 21 --target x86_64-linux-android build --locked --features flutter
     mkdir -p ./flutter/android/app/src/main/jniLibs/x86_64
     cp ./target/x86_64-linux-android/debug/liblibbd.so ./flutter/android/app/src/main/jniLibs/x86_64/libbd.so
     ;;
  *)
     echo "ERROR: BUILDTYPE must be release or debug" >&2
     return 1
  esac
}
if [ ! -z "$BUILDTYPE" ]; then
  build "$BUILDTYPE"
else
  echo "Usage: ndk_x64.sh BUILDTYPE(release or debug)" >&2
  exit 1
fi
