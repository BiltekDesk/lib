#!/usr/bin/env bash

BUILDTYPE=$1

function build {
  BUILDTYPE=$1

  case "$BUILDTYPE" in
  release)
     bash ./flutter/build_android_deps.sh armeabi-v7a
     rustup target add armv7-linux-androideabi
     cargo ndk --platform 21 --target armv7-linux-androideabi build --locked --release --features flutter,hwcodec
     mkdir -p ./flutter/android/app/src/main/jniLibs/armeabi-v7a
     cp ./target/armv7-linux-androideabi/release/liblibbd.so ./flutter/android/app/src/main/jniLibs/armeabi-v7a/libbd.so
     ;;
  debug)
     bash ./flutter/build_android_deps.sh armeabi-v7a
     rustup target add armv7-linux-androideabi
     cargo ndk --platform 21 --target armv7-linux-androideabi build --locked --features flutter,hwcodec
     mkdir -p ./flutter/android/app/src/main/jniLibs/armeabi-v7a
     cp ./target/armv7-linux-androideabi/debug/liblibbd.so ./flutter/android/app/src/main/jniLibs/armeabi-v7a/libbd.so
     ;;
  *)
     echo "ERROR: BUILDTYPE must be release or debug" >&2
     return 1
  esac
}
if [ ! -z "$BUILDTYPE" ]; then
  build "$BUILDTYPE"
else
  echo "Usage: ndk_arm.sh BUILDTYPE(release or debug)" >&2
  exit 1
fi
