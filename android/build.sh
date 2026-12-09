#!/bin/sh
# Builds app.apk without Gradle: aapt2 -> javac -> d8 -> zipalign -> apksigner. A few seconds, ~300 MB of RAM.
# The signing key (debug.keystore) stays in this folder: updates must be signed with the same key.
set -e
cd "$(dirname "$0")"
# Override with ANDROID_SDK, BUILD_TOOLS (version) and JAVA_HOME if yours differ; JDK 17 is expected.
SDK="${ANDROID_SDK:-$HOME/Android/Sdk}"; BT="$SDK/build-tools/${BUILD_TOOLS:-37.0.0}"; JAR="$SDK/platforms/android-36/android.jar"
[ -n "$JAVA_HOME" ] && export PATH="$JAVA_HOME/bin:$PATH"
rm -rf build; mkdir -p build/gen build/classes build/dex
"$BT/aapt2" compile --dir res -o build/res.zip
"$BT/aapt2" link -o build/base.apk -I "$JAR" --manifest AndroidManifest.xml -R build/res.zip --java build/gen \
  --min-sdk-version 30 --target-sdk-version 36 --auto-add-overlay
javac -source 17 -target 17 -nowarn -Xlint:none -classpath "$JAR" -d build/classes $(find src build/gen -name '*.java') 2>&1 | grep -v '^warning\|^Note\|^1 warning' || true
"$BT/d8" --release --min-api 30 --lib "$JAR" --output build/dex $(find build/classes -name '*.class')
cp build/base.apk build/unsigned.apk
(cd build/dex && zip -q -j ../unsigned.apk classes.dex)
"$BT/zipalign" -f 4 build/unsigned.apk build/aligned.apk
[ -f debug.keystore ] || keytool -genkeypair -keystore debug.keystore -storepass android -keypass android -alias app \
  -keyalg RSA -keysize 2048 -validity 10000 -dname "CN=Scarlet" >/dev/null 2>&1
"$BT/apksigner" sign --ks debug.keystore --ks-pass pass:android --out app.apk build/aligned.apk
echo "built $(pwd)/app.apk ($(du -h app.apk | cut -f1))"
