#!/usr/bin/env bash
set -euo pipefail

export JAVA_HOME="/opt/homebrew/opt/openjdk@21/libexec/openjdk.jdk/Contents/Home"
export ANDROID_HOME="${ANDROID_HOME:-$HOME/Library/Android/sdk}"
export PATH="$JAVA_HOME/bin:$ANDROID_HOME/cmdline-tools/latest/bin:$ANDROID_HOME/platform-tools:$PATH"

cd "$(dirname "$0")/heatshield-mobile"

echo "[1/3] 确认 Android SDK 与 NDK 依赖（请确保当前网络畅通）..."
yes | sdkmanager --sdk_root="$ANDROID_HOME" \
  "platform-tools" \
  "platforms;android-36" \
  "platforms;android-37.0" \
  "build-tools;37.0.0" \
  "cmake;3.22.1" \
  "ndk;27.1.12297006"
yes | sdkmanager --sdk_root="$ANDROID_HOME" --licenses >/dev/null 2>&1 || true

echo "[2/3] 开始编译真机 ARM64 Release APK..."
cd android
./gradlew :app:assembleRelease -PreactNativeArchitectures=arm64-v8a

OUT_APK="../HeatShield-v1.0.0-arm64.apk"
cp app/build/outputs/apk/release/app-release.apk "$OUT_APK"
echo "[3/3] 打包完成：$OUT_APK"
ls -lh "$OUT_APK"
