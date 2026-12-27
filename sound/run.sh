#!/usr/bin/env bash
# No local fallback, credentials, user fixtures or artifact uploads.
set -euo pipefail
[[ ${GITHUB_ACTIONS:-} == true && ${RUNNER_ENVIRONMENT:-} == github-hosted && ${RUNNER_OS:-} == Linux ]] || exit 2
kit=$(cd "$(dirname "$0")" && pwd)
root="${GITHUB_WORKSPACE:?}/greater-art-source"
[[ $(git -C "$root" rev-parse HEAD) == "${GA_PROBE_SOURCE:?}" ]]
[[ $(git -C "$kit" rev-parse HEAD) == "${GITHUB_SHA:?}" ]]
cd "$root/greater-art"
printf 'APP_SHA=%s QA_SHA=%s JAVA=%s\n' "$GA_PROBE_SOURCE" "$GITHUB_SHA" "$(java -version 2>&1 | head -1)"
grep -E '^\s*version(Name|Code) =' app/build.gradle.kts
df -h .
[[ $(df -Pk . | awk 'END {print $4}') -ge 8388608 ]]
test -c /dev/kvm
if [[ ! -w /dev/kvm ]]; then
  sudo chgrp "$(id -gn)" /dev/kvm
  sudo chmod g+rw /dev/kvm
fi
sdk="${ANDROID_HOME:?}"
manager="$sdk/cmdline-tools/latest/bin"
image='system-images;android-36;google_apis;x86_64'
avd=ga_stack_cloud_36
work=$(mktemp -d)
export ANDROID_AVD_HOME="$work/avd"
mkdir -p "$ANDROID_AVD_HOME"
[[ -x $sdk/emulator/emulator ]] || "$manager/sdkmanager" --install emulator
"$sdk/emulator/emulator" -accel-check
[[ -f $sdk/system-images/android-36/google_apis/x86_64/package.xml ]] || "$manager/sdkmanager" --install "$image"
printf 'no\n' | "$manager/avdmanager" create avd --name "$avd" --package "$image"
test -s "$ANDROID_AVD_HOME/$avd.ini"
"$sdk/emulator/emulator" -list-avds | tee "$work/devices"
grep -Fx "$avd" "$work/devices"
dest=app/src/androidTest/java/com/local/listentomusic/playback/CloudStackSoundTest.kt
test ! -e "$dest"
cp "$kit/CloudStackSoundTest.kt" "$dest"
if [[ $GITHUB_REF_NAME == qa/stack-seek ]]; then
  # One estimate, two playback routes. Native seek grid is pinned at 1d3dfae.
  trial=com.local.listentomusic.playback.CloudStackSoundTest#compareAutomaticSeek
  if [[ $GITHUB_EVENT_NAME == workflow_dispatch ]]; then
    trial=com.local.listentomusic.playback.CloudStackSeekTest#comparePacketSuffix
    trial+=,com.local.listentomusic.playback.CloudStackSoundTest#sixLaneSuffixControl
  fi
  bash gradlew --no-daemon --max-workers=3 -PstackLiveOutput=true :app:assembleDebug :app:assembleDebugAndroidTest
else
review=app/src/androidTest/java/com/local/listentomusic/ui/CloudReviewMotionTest.kt
test ! -e "$review"
cp "$kit/CloudReviewMotionTest.kt" "$review"
tests=(StackAlignmentTest StackInstrumentTest StackLiveMixTest StackLiveTimingTest StackPcmWaitTest PcmWindowMixerTest StackSidePcmTest
       StackClockPcmChallengeTest StackNativeRateTest StackQueueTest)
filters=()
for name in "${tests[@]}"; do filters+=(--tests "com.local.listentomusic.playback.$name"); done
bash gradlew --no-daemon --max-workers=3 -PstackLiveOutput=true :app:testDebugUnitTest "${filters[@]}" \
  :app:assembleDebug :app:assembleDebugAndroidTest
python3 - "${tests[@]}" <<'PY'
from pathlib import Path
from xml.etree import ElementTree
import sys
for name in sys.argv[1:]:
    path = Path("app/build/test-results/testDebugUnitTest") / f"TEST-com.local.listentomusic.playback.{name}.xml"
    suite = ElementTree.parse(path).getroot()
    cases = suite.findall("testcase")
    if not cases or any(c.find(tag) is not None for c in cases for tag in ("error", "failure", "skipped")):
        raise SystemExit(f"Missing, skipped or failed test: {name}")
    print(f"HOST {name} passed={len(cases)}")
PY
fi
git diff --exit-code -- app/src/main
awk '/^MemAvailable:/ {print; exit ($2 < 5242880)}' /proc/meminfo
"$sdk/emulator/emulator" -avd "$avd" -port 5554 -accel on -cores 3 -memory 4096 -gpu software \
  -no-audio -no-window -no-snapshot -no-boot-anim -camera-back none -camera-front none >"$work/boot" 2>&1 &
emu=$!
finish() {
  if [[ $? != 0 ]]; then tail -25 "$work/boot"; fi
  kill "$emu" 2>/dev/null || true
  wait "$emu" || true
}
trap finish EXIT
device() { "$sdk/platform-tools/adb" -s emulator-5554 "$@"; }
deadline=$((SECONDS + 300))
until [[ $(device shell getprop sys.boot_completed 2>/dev/null | tr -d '\r') == 1 ]]; do
  kill -0 "$emu"
  ((SECONDS < deadline)) || exit 4
  sleep 2
done
[[ $(device emu avd name | head -1 | tr -d '\r') == "$avd" ]]
[[ $(device shell getprop ro.build.version.sdk | tr -d '\r') == 36 ]]
device shell wm dismiss-keyguard
pkg=com.local.listentomusic
trial=${trial:-"$pkg.playback.CloudStackSoundTest,$pkg.ui.CloudReviewMotionTest"}
install_checked() {
  local file=$1 id=$2 installed expected actual
  device install "$file"
  installed=$(device shell pm path "$id" | tr -d '\r' | sed -n 's/^package://p')
  [[ $installed == /data/app/*/base.apk && $installed != *$'\n'* ]]
  expected=$(sha256sum "$file" | awk '{print $1}')
  actual=$(device shell sha256sum "$installed" | awk '{print $1}')
  [[ $actual == "$expected" ]]
  echo "INSTALLED $id sha256=$actual"
}
install_checked app/build/outputs/apk/debug/app-debug.apk "$pkg"
install_checked app/build/outputs/apk/androidTest/debug/app-debug-androidTest.apk "$pkg.test"
# The app creates its own test rows via MediaStore; no permission changes or recorder.
set +e
timeout 300 "$sdk/platform-tools/adb" -s emulator-5554 shell am instrument -w -r \
  -e class "$trial" "$pkg.test/androidx.test.runner.AndroidJUnitRunner" \
  | tr -d '\r' | tee "$work/result"
status=$?
set -e
device logcat -d -s CloudStack:I CloudReview:I GAStackLive:I StackAlignV8:D StackAlignV7:D AndroidRuntime:E >"$work/events"
# A fixed tail dropped the first automatic fit and the negative controls.
grep -E 'CloudStack:|CloudReview:|GAStackLive:|AndroidRuntime:' "$work/events" || true
[[ $status == 0 ]]
if [[ $GITHUB_REF_NAME == qa/stack-seek ]]; then
  if [[ $GITHUB_EVENT_NAME == workflow_dispatch ]]; then
    grep -qx 'OK (2 tests)' "$work/result"
    grep -qx 'INSTRUMENTATION_CODE: -1' "$work/result"
    grep -q 'SEEK_GRID_EXACT' "$work/events"
    grep -q 'GRID baseline failures reproduced' "$work/events"
    [[ $(grep -cF 'SUFFIX buffered ' "$work/events") == 5 ]]
    grep -q 'LEAK_REJECTED' "$work/events"
    grep -q 'CHECKS_REJECTED' "$work/events"
    grep -q 'SIX_SUFFIX_EXACT' "$work/events"
    grep -q 'edit=20..23 firstSinkPacketMs=[0-9]* frame=912000$' "$work/events"
    [[ $(grep -cF 'route=suffix-control seconds=' "$work/events") == 5 ]]
    echo "Synthetic seek controls only. No automatic alignment, release or listening acceptance."
    exit 0
  fi
  grep -qx 'OK (1 test)' "$work/result"
  grep -qx 'INSTRUMENTATION_CODE: -1' "$work/result"
  grep -q 'LEAK_REJECTED' "$work/events"
  grep -q 'CHECKS_REJECTED' "$work/events"
  grep -q 'AUTO_SEEK_PAIR baselineMissFrames=[1-9][0-9]* suffixExact=true trims=1' "$work/events"
  grep -qF 'automatic 19..19: Noncontiguous PCM: wanted=0 received=' "$work/events"
  [[ $(grep -cF 'route=automatic-suffix seconds=' "$work/events") == 5 ]]
  [[ $(grep -cF 'edit=20..23 firstSinkPacketMs=' "$work/events") == 2 ]]
  grep -q 'edit=20..23 firstSinkPacketMs=[0-9]* frame=912000$' "$work/events"
  echo "Synthetic paired comparison only. The original automatic seek still fails."
  exit 0
fi
grep -qx 'OK (3 tests)' "$work/result"
grep -qx 'INSTRUMENTATION_CODE: -1' "$work/result"
grep -q 'CHECKS_REJECTED' "$work/events"
grep -q 'LEAK_REJECTED' "$work/events"
grep -q 'opened lanes=6 ' "$work/events"
grep -q 'route=automatic seconds=7..10 markers=20 ' "$work/events"
grep -q 'route=automatic seconds=13..16 markers=24 ' "$work/events"
[[ $(grep -cF 'edit=20..23 firstSinkPacketMs=' "$work/events") == 3 ]]
[[ $(grep -cF 'seconds=19..19 markers=6 ' "$work/events") == 3 ]]
grep -q 'SINK_PASS' "$work/events"
grep -q 'REVIEW_CHECKED count=5 apply=1' "$work/events"
echo "Public debug component diagnostic only. No microphone, speaker, release or private-song acceptance."
