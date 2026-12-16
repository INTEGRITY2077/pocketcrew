#!/usr/bin/env bash
python3 "$(dirname "$0")/../make-icons.py" || true
# Manual APK build (no Gradle): aapt2 + javac + d8 + zipalign + apksigner.
# Requires JDK 17 and Android SDK (platforms;android-34, build-tools;34.0.0)
# Point JAVA_HOME / ANDROID_HOME at your JDK 17 and Android SDK.
set -euo pipefail
cd "$(dirname "$0")"

JAVA_HOME="${JAVA_HOME:?set JAVA_HOME to a JDK 17 install}"
ANDROID_HOME="${ANDROID_HOME:?set ANDROID_HOME to your Android SDK}"
BT="$ANDROID_HOME/build-tools/34.0.0"
ANDROID_JAR="$ANDROID_HOME/platforms/android-34/android.jar"
export JAVA_HOME
PATH="$JAVA_HOME/bin:$PATH"

rm -rf build && mkdir -p build/classes build/dex build/gen

# Resources + manifest -> unsigned APK skeleton with R.java
"$BT/aapt2" compile --dir res -o build/res.zip
"$BT/aapt2" link -o build/unsigned.apk \
  -I "$ANDROID_JAR" \
  --manifest AndroidManifest.xml \
  --java build/gen \
  build/res.zip

# Java -> class -> dex
javac -source 8 -target 8 -encoding UTF-8 \
  -bootclasspath "$ANDROID_JAR" \
  -d build/classes \
  $(find src build/gen -name '*.java')
"$BT/d8" --lib "$ANDROID_JAR" --min-api 26 \
  --output build/dex \
  $(find build/classes -name '*.class')

# Add dex, align, sign
(cd build/dex && zip -q ../unsigned.apk classes.dex)
"$BT/zipalign" -f 4 build/unsigned.apk build/aligned.apk

if [ ! -f keystore.jks ]; then
  PASS="$(head -c 24 /dev/urandom | base64 | tr -d '/+=' | head -c 24)"
  printf '%s' "$PASS" > keystore.pass && chmod 600 keystore.pass
  keytool -genkeypair -keystore keystore.jks -alias workingai \
    -keyalg RSA -keysize 2048 -validity 10000 \
    -storepass "$PASS" -keypass "$PASS" \
    -dname "CN=PocketCrew, O=Example, C=KR"
  chmod 600 keystore.jks
fi
PASS="$(cat keystore.pass)"
"$BT/apksigner" sign --ks keystore.jks --ks-key-alias workingai \
  --ks-pass "pass:$PASS" --key-pass "pass:$PASS" \
  --out pocketcrew.apk build/aligned.apk

"$BT/apksigner" verify --verbose pocketcrew.apk
"$BT/aapt2" dump badging pocketcrew.apk | head -5
ls -lh pocketcrew.apk
