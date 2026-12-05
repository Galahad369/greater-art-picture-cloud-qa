#!/usr/bin/env bash
set -euo pipefail

if [[ ${GITHUB_ACTIONS:-} != true || ${RUNNER_OS:-} != Linux || ${RUNNER_ENVIRONMENT:-} != github-hosted ]]; then
  echo "This diagnostic runs only on an isolated GitHub-hosted Linux runner." >&2
  exit 2
fi

kit=$(cd -- "$(dirname -- "$0")" && pwd)
source_root="${GITHUB_WORKSPACE:?}/greater-art-source"
android_project="$source_root/greater-art"
sdk="${ANDROID_HOME:?}"
image='system-images;android-36;google_apis;x86_64'
adb="$sdk/platform-tools/adb"
emulator="$sdk/emulator/emulator"
sdkmanager=$(command -v sdkmanager || printf '%s' "$sdk/cmdline-tools/latest/bin/sdkmanager")
avdmanager=$(command -v avdmanager || printf '%s' "$sdk/cmdline-tools/latest/bin/avdmanager")
apk="$android_project/app/build/outputs/apk/debug/app-debug.apk"
test_apk="$android_project/app/build/outputs/apk/androidTest/debug/app-debug-androidTest.apk"
component='com.local.listentomusic.test/androidx.test.runner.AndroidJUnitRunner'
probe='com.local.listentomusic.playback.CloudPictureProbeTest'
mode="${GA_PROBE_MODE:-smoke}"
if [[ $mode == direct-avc-tail-proof ]]; then
  qa_sha=$(git -C "$source_root" rev-parse HEAD)
  [[ $qa_sha == "${GA_PROBE_SOURCE:?}" ]]
  free_kib=$(df -Pk "${RUNNER_TEMP:?}" | awk 'NR == 2 { print $4 }')
  ram_kib=$(awk '/^MemAvailable:/ {print $2}' /proc/meminfo)
  printf 'TAIL_PREFLIGHT host=%s ramKiB=%s diskKiB=%s expectedScratchMiB<300\n' "$RUNNER_ENVIRONMENT" "$ram_kib" "$free_kib"
  (( free_kib >= 1024*1024 && ram_kib >= 1024*1024 ))
  if ! command -v ffmpeg >/dev/null || ! command -v ffprobe >/dev/null || ! pkg-config --exists libavformat libavcodec libavutil; then
    sudo apt-get update -qq
    sudo apt-get install -y --no-install-recommends ffmpeg pkg-config libavformat-dev libavcodec-dev libavutil-dev
  fi
  python3 -B "$kit/reader_tail_proof.py"
  exit 0
fi
clue_check=false
export GA_CLUE_EXTENSION=off
export GA_CLUE_CUT_FADE=off
export GA_CLUE_REUSE=off
export GA_PREROLL_TRACE=off
if [[ $mode == direct-avc-preroll-overlap ]]; then export GA_PREROLL_TRACE=on; mode=direct-avc-reader-reuse; fi
if [[ $mode == direct-avc-reader-reuse ]]; then export GA_CLUE_REUSE=on; mode=direct-avc-cut-fade; fi
if [[ $mode == direct-avc-cut-fade ]]; then export GA_CLUE_CUT_FADE=on; mode=direct-avc-weak-sections; fi
if [[ $mode == direct-avc-weak-sections ]]; then export GA_CLUE_EXTENSION=on; fi
if [[ $mode == direct-avc-distinctive-clip || $mode == direct-avc-weak-sections ]]; then
  clue_check=true
  mode=direct-avc-soft-match
  export GA_PROBE_MODE="$mode"
fi
export GA_STACK_REDRAW=0
if [[ $mode == optimized-stack-redraw ]]; then
  export GA_STACK_REDRAW=1
  mode=optimized-stack-play
fi
cold_cost=false
frame_events=false
if [[ $mode == direct-avc-stack-frame-events ]]; then frame_events=true; fi
if [[ $mode == direct-avc-stack-cold-cost || $frame_events == true ]]; then
  cold_cost=true
  # All existing staging and grading must use the selected-file recipe, including child processes.
  mode=direct-avc-stack-uri
  export GA_PROBE_MODE="$mode"
fi
placements=(middle edge)
if [[ $mode == direct-avc-stack-edge-observer ]]; then
  # P64 already measured the middle. Reuse its exact setup but only repeat the broken edge observer.
  mode=direct-avc-stack-boundary
  placements=(edge)
fi
route_cases=()
callback_route=off
direct_android=off
descriptor=false
case "$mode" in
  smoke) fixture_options=(); worker_load=off ;;
  workers) fixture_options=(--workers); worker_load=idle ;;
  workers-hd) fixture_options=(); worker_load=hd-playback ;;
  decoder-reference) fixture_options=(); worker_load=off; route_cases=(reference) ;;
  decoder-companions) fixture_options=(); worker_load=off; route_cases=(conflicting matched) ;;
  decoder-complete-quick) fixture_options=(); worker_load=off ;;
  decoder-platform-workers) fixture_options=(); worker_load=off ;;
  decoder-image-surface) fixture_options=(); worker_load=off ;;
  quick-stage-profile) fixture_options=(); worker_load=off ;;
  decoder-callbacks) fixture_options=(); worker_load=off; callback_route=local ;;
  decoder-platform-callbacks) fixture_options=(); worker_load=off; callback_route=platform ;;
  direct-avc-host|direct-avc-cadence|direct-avc-cut-bounds|direct-avc-edit-mix|direct-avc-soft-match) fixture_options=(); worker_load=off ;;
  direct-avc-luma-screen) fixture_options=(); worker_load=off ;;
  direct-avc-android) fixture_options=(); worker_load=off; direct_android=default ;;
  direct-avc-android-low-cpu) fixture_options=(); worker_load=off; direct_android=low-cpu ;;
  direct-avc-stack-ui) fixture_options=(); worker_load=off; direct_android=stack-ui ;;
  direct-avc-stack-cut-bounds) fixture_options=(); worker_load=off; direct_android=stack-ui ;;
  direct-avc-stack-soft-match) fixture_options=(); worker_load=off; direct_android=stack-ui ;;
  direct-avc-stack-uri|direct-avc-stack-uri-review|direct-avc-stack-boundary) fixture_options=(); worker_load=off; direct_android=stack-ui; descriptor=true ;;
  direct-avc-stack-jank) fixture_options=(); worker_load=off; direct_android=stack-ui ;;
  direct-avc-stack-scan) fixture_options=(); worker_load=off; direct_android=stack-ui ;;
  direct-avc-stack-controls) fixture_options=(); worker_load=off; direct_android=stack-ui ;;
  direct-avc-stack-scroll) fixture_options=(); worker_load=off; direct_android=stack-ui ;;
  direct-avc-stack-review) fixture_options=(); worker_load=off; direct_android=stack-ui ;;
  direct-avc-stack-trace) fixture_options=(); worker_load=off; direct_android=stack-ui ;;
  direct-avc-stack-steady) fixture_options=(); worker_load=off; direct_android=stack-ui ;;
  optimized-stack-play) fixture_options=(); worker_load=off ;;
  launcher-only) fixture_options=(); worker_load=off ;;
  wider-reuse) fixture_options=(); worker_load=off ;;
  wider-partial) fixture_options=(); worker_load=off ;;
  wider-user-flow) fixture_options=(); worker_load=off ;;
  wider-playback) fixture_options=(); worker_load=off ;;
  review-freshness) fixture_options=(); worker_load=off ;;
  stack-flow) fixture_options=(); worker_load=off ;;
  *) echo "Unsupported probe mode." >&2; exit 2 ;;
esac

sha=$(git -C "$source_root" rev-parse HEAD)
[[ $sha == "${GA_PROBE_SOURCE:?}" ]]
[[ -z $(git -C "$source_root" status --porcelain) ]]
printf 'PROBE_SOURCE=%s mode=%s (synthetic QA only)\n' "$sha" "$mode"
free_kib=$(df -Pk "${RUNNER_TEMP:?}" | awk 'NR == 2 { print $4 }')
if (( free_kib < 6 * 1024 * 1024 )); then
  echo "Less than 6 GiB for SDK, debug build and generated fixtures." >&2
  exit 4
fi

if [[ $mode == direct-avc-luma-screen ]]; then
  # Early CPU/evidence screen only. Keep the existing Android player and its full-color decoder untouched.
  mem_kib=$(awk '/^MemAvailable:/ {print $2}' /proc/meminfo)
  printf 'LUMA_HOST vcpus=%s ramKiB=%s diskKiB=%s kvmPresent=%s emulator=false\n' "$(nproc)" "$mem_kib" "$free_kib" "$(test -c /dev/kvm && echo true || echo false)"
  (( mem_kib >= 6 * 1024 * 1024 && free_kib >= 8 * 1024 * 1024 ))
  test -c /dev/kvm
  if ! command -v ffmpeg >/dev/null || ! command -v ffprobe >/dev/null || ! command -v nasm >/dev/null; then
    sudo apt-get update -qq
    sudo apt-get install -y --no-install-recommends ffmpeg nasm
  fi
  scratch=$(mktemp -d "$RUNNER_TEMP/ga-luma-screen.XXXXXXXX")
  ffmpeg_commit=8ae0b34901ba60a802f183ee75a250a9fc3e09a5
  git init -q "$scratch/ffmpeg"
  git -C "$scratch/ffmpeg" fetch --depth=1 https://github.com/FFmpeg/FFmpeg.git "$ffmpeg_commit"
  git -C "$scratch/ffmpeg" checkout -q --detach FETCH_HEAD
  [[ $(git -C "$scratch/ffmpeg" rev-parse HEAD) == "$ffmpeg_commit" ]]
  for arm in current luma; do
    mkdir "$scratch/obj-$arm"
    gray=--disable-gray; bit=0
    if [[ $arm == luma ]]; then gray=--enable-gray; bit=1; fi
    (
      cd "$scratch/obj-$arm"
      "$scratch/ffmpeg/configure" --prefix="$scratch/lib-$arm" --disable-autodetect --disable-doc --disable-debug \
        --disable-programs --disable-network --disable-everything --enable-protocol=file --enable-demuxer=mov \
        --enable-decoder=h264 --enable-pthreads --disable-avdevice --disable-avfilter --disable-swscale \
        --disable-swresample --enable-static --disable-shared "$gray" >configure-summary.txt
      grep -Fx "#define CONFIG_GRAY $bit" config.h
      make -s -j"$(nproc)" >compile-log.txt
      make -s install >install-log.txt
    )
  done
  # These are precisely the archived P56 matcher inputs and challenges. No original media is used.
  python3 -B "$kit/make_fixtures.py" --hd "$scratch/hd"
  python3 -B "$kit/make_fixtures.py" "$scratch/small"
  python3 -B "$kit/make_fixtures.py" --edit-mix "$scratch/hd"
  python3 -B "$kit/make_fixtures.py" --edit-holdout "$scratch/hd"
  GA_PROBE_MODE=direct-avc-soft-match python3 -B "$kit/make_fixtures.py" --prepare-direct-avc "$scratch"
  testfile='greater-art/app/src/test/java/com/local/listentomusic/playback/CloudDirectAvcTest.kt'
  [[ $(git -C "$source_root" status --porcelain --untracked-files=all) == "?? $testfile" ]]
  python3 -B "$kit/make_fixtures.py" --luma-screen first "$scratch"
  for arm in current luma; do
    runroot="$scratch/verify-$arm"
    mkdir "$runroot"
    ln -s "$scratch/hd" "$runroot/hd"
    ln -s "$scratch/small" "$runroot/small"
    ln -s "$scratch/reader-$arm" "$runroot/direct-avc"
    (
      cd "$android_project"
      export GA_DIRECT_AVC_SCRATCH="$runroot" GA_PROBE_MODE=direct-avc-soft-match
      bash ./gradlew :app:testDebugUnitTest --rerun --no-build-cache --no-daemon \
        --tests 'com.local.listentomusic.playback.CloudDirectAvcTest' \
        --tests 'com.local.listentomusic.playback.StackPictureAlignmentTest'
      xml="$android_project/app/build/test-results/testDebugUnitTest/TEST-com.local.listentomusic.playback.CloudDirectAvcTest.xml"
      python3 -B "$kit/make_fixtures.py" --verify-direct-avc "$xml"
      printf 'LUMA_KOTLIN arm=%s xmlSha256=%s originalChecks=passed\n' "$arm" "$(sha256sum "$xml" | cut -d' ' -f1)"
    )
  done
  # Even exact matches cannot qualify an optimization below the declared native timing target.
  python3 -B "$kit/make_fixtures.py" --luma-screen remaining "$scratch"
  exit 0
fi

if [[ $mode == direct-avc-host || $mode == direct-avc-cadence || $mode == direct-avc-cut-bounds || $mode == direct-avc-edit-mix || $mode == direct-avc-soft-match ]]; then
  # A CPU feasibility check on the standard runner. No emulator or APK here.
  mem_kib=$(awk '/^MemAvailable:/ { print $2 }' /proc/meminfo)
  printf 'DIRECT_AVC_HOST vcpus=%s memAvailableKiB=%s diskAvailableKiB=%s kvmUsed=false\n' "$(nproc)" "$mem_kib" "$free_kib"
  [[ -n $mem_kib ]] && (( mem_kib >= 6 * 1024 * 1024 ))
  if ! command -v ffmpeg >/dev/null || ! command -v ffprobe >/dev/null ||
     ! pkg-config --exists libavformat libavcodec libavutil; then
    sudo apt-get update -qq
    sudo apt-get install -y --no-install-recommends ffmpeg pkg-config libavformat-dev libavcodec-dev libavutil-dev
  fi
  scratch=$(mktemp -d "$RUNNER_TEMP/ga-direct-avc.XXXXXXXX")
  python3 -B "$kit/make_fixtures.py" --hd "$scratch/hd"
  python3 -B "$kit/make_fixtures.py" "$scratch/small"
  if [[ $mode == direct-avc-edit-mix || $mode == direct-avc-soft-match ]]; then
    printf 'P55_KVM_PRESENT=%s (host accuracy check only)\n' "$(test -c /dev/kvm && echo true || echo false)"
    python3 -B "$kit/make_fixtures.py" --edit-mix "$scratch/hd"
    if [[ $mode == direct-avc-soft-match ]]; then
      python3 -B "$kit/make_fixtures.py" --edit-holdout "$scratch/hd"
    fi
  fi
  if [[ $mode == direct-avc-cadence || $mode == direct-avc-cut-bounds ]]; then
    printf 'P52_KVM_PRESENT=%s (no emulator in this scorer test)\n' "$(test -c /dev/kvm && echo true || echo false)"
    python3 -B "$kit/make_fixtures.py" --cadence-fixtures "$scratch/hd"
    if [[ $mode == direct-avc-cut-bounds ]]; then
      python3 -B "$kit/make_fixtures.py" --cut-holdout "$scratch/hd"
    fi
  fi
  python3 -B "$kit/make_fixtures.py" --prepare-direct-avc "$scratch"
  export GA_DIRECT_AVC_SCRATCH="$scratch"
  read -r -a av_cflags <<< "$(pkg-config --cflags libavformat libavcodec libavutil)"
  read -r -a av_libs <<< "$(pkg-config --libs libavformat libavcodec libavutil)"
  if [[ $clue_check == true ]]; then
    test -c /dev/kvm
    av_cflags+=(-DGA_DIRECT_AVC_LOW_CPU=1)
  fi
  cc -O3 -Wall -Wextra -Werror "${av_cflags[@]}" "$scratch/direct_avc.c" "${av_libs[@]}" -o "$scratch/direct-avc"
  if [[ $GA_CLUE_REUSE == on ]]; then
    cc -O3 -Wall -Wextra -Werror "${av_cflags[@]}" "$scratch/direct_avc_reader.c" "${av_libs[@]}" -o "$scratch/direct-avc-reader"
    sha256sum "$scratch/direct_avc_reader.c" "$scratch/direct-avc-reader"
  fi
  sha256sum "$scratch/direct_avc.c" "$scratch/direct-avc" "$scratch/hd/"*.mp4
  pkg-config --modversion libavcodec
  native_test='greater-art/app/src/test/java/com/local/listentomusic/playback/CloudDirectAvcTest.kt'
  [[ $(git -C "$source_root" status --porcelain --untracked-files=all) == "?? $native_test" ]]
  sha256sum "$source_root/$native_test"
  if [[ $clue_check == true ]]; then
    python3 -B "$kit/make_fixtures.py" --clue-benchmark "$scratch"
    exit 0
  fi
  (
    cd "$android_project"
    bash ./gradlew :app:testDebugUnitTest --no-daemon \
      --tests 'com.local.listentomusic.playback.CloudDirectAvcTest' \
      --tests 'com.local.listentomusic.playback.StackPictureAlignmentTest'
  )
  xml="$android_project/app/build/test-results/testDebugUnitTest/TEST-com.local.listentomusic.playback.CloudDirectAvcTest.xml"
  python3 -B "$kit/make_fixtures.py" --verify-direct-avc "$xml"
  exit 0
fi

if [[ $mode == review-freshness ]]; then
  scratch=$(mktemp -d "$RUNNER_TEMP/ga-picture-review.XXXXXXXX")
  package='com.local.listentomusic.playback'
  tests="$android_project/app/src/test/java/com/local/listentomusic/playback"
  xml="$android_project/app/build/test-results/testDebugUnitTest/TEST-$package.CloudPictureReviewFreshnessTest.xml"
  controller='greater-art/app/src/main/java/com/local/listentomusic/playback/StackAlignmentController.kt'
  [[ ! -e "$xml" ]]
  python3 -B "$kit/make_fixtures.py" --prepare-review "$scratch"
  sha256sum "$tests/PictureReviewApplyOracle.java" "$tests/CloudPictureReviewFreshnessTest.java" >"$scratch/oracle.sha256"
  sha256sum "$scratch/picture-review-guard.patch"
  run_review() {
    (cd "$android_project" && bash ./gradlew :app:testDebugUnitTest --tests "$package.CloudPictureReviewFreshnessTest" --no-daemon)
  }
  if run_review; then
    echo 'Baseline did not reproduce stale Apply' >&2
    exit 6
  else
    status=$?
    [[ $status == 1 ]]
  fi
  python3 -B "$kit/make_fixtures.py" --verify-review-receipt baseline "$xml"
  git -C "$source_root" apply --check --recount --directory="$(dirname -- "$controller")" "$scratch/picture-review-guard.patch"
  git -C "$source_root" apply --recount --directory="$(dirname -- "$controller")" "$scratch/picture-review-guard.patch"
  [[ $(git -C "$source_root" diff --name-only) == "$controller" ]]
  sha256sum --check "$scratch/oracle.sha256"
  run_review
  python3 -B "$kit/make_fixtures.py" --verify-review-receipt candidate "$xml"
  sha256sum --check "$scratch/oracle.sha256"
  sha256sum "$source_root/$controller"
  echo 'REVIEW_FRESHNESS_PASS (disposable unit test only, not an A55 or release gate)'
  exit 0
fi

for tool in "$sdkmanager" "$avdmanager" "$adb"; do
  [[ -x "$tool" ]] || { echo "Missing runner SDK tool: $tool" >&2; exit 2; }
done

# Access only this disposable runner's KVM device; fail instead of falling
# back to instruction emulation and returning misleading timings.
if [[ ! -c /dev/kvm ]]; then
  echo "This runner has no /dev/kvm. No emulator timing was collected." >&2
  exit 3
fi
if [[ ! -r /dev/kvm || ! -w /dev/kvm ]]; then
  sudo chgrp "$(id -gn)" /dev/kvm
  sudo chmod g+rw /dev/kvm
fi
[[ -r /dev/kvm && -w /dev/kvm ]]
if [[ ! -x "$emulator" ]]; then
  echo "Installing the Android emulator on this runner."
  "$sdkmanager" --install emulator
fi
"$emulator" -accel-check
packages=()
# The emulator links against the PulseAudio client even with -no-audio.
if ! ldconfig -p | grep 'libpulse\.so\.0' >/dev/null; then
  packages+=(libpulse0)
fi
if [[ $mode != launcher-only ]] && { ! command -v ffmpeg >/dev/null || ! command -v ffprobe >/dev/null; }; then
  packages+=(ffmpeg)
fi
if [[ $direct_android != off ]] && ! command -v nasm >/dev/null; then
  packages+=(nasm)
fi
if (( ${#packages[@]} > 0 )); then
  printf 'Installing runner packages: %s\n' "${packages[*]}"
  sudo apt-get -q update
  sudo env DEBIAN_FRONTEND=noninteractive apt-get -y --no-install-recommends install "${packages[@]}"
fi
if ! "$emulator" -version; then
  ldd "$sdk/emulator/qemu/linux-x86_64/qemu-system-x86_64" >&2 || true
  exit 2
fi
required_tools=(python3 java)
if [[ $mode != launcher-only ]]; then required_tools+=(ffmpeg ffprobe); fi
for tool in "${required_tools[@]}"; do
  command -v "$tool" >/dev/null || { echo "Missing runner tool: $tool" >&2; exit 2; }
done
printf 'VCPUS=%s\n' "$(nproc)"
df -h "${RUNNER_TEMP:?}"

scratch=$(mktemp -d "$RUNNER_TEMP/ga-picture.XXXXXXXX")
export ANDROID_AVD_HOME="$scratch/avd"
mkdir -p "$ANDROID_AVD_HOME"
if [[ $mode == launcher-only ]]; then
  # This archived public APK is a launcher-contract control only. No Gradle,
  # fixture generation, instrumentation, or signing material is needed.
  apk="$source_root/greater-art/releases/GreaterArt-1.21.93.apk"
  expected=cee3f50632cdf186a1b58304c195378c1917284f20ce04d354c3549ab180f6cc
  [[ $(sha256sum "$apk" | awk '{print $1}') == "$expected" ]]
  bt=$(find "$sdk/build-tools" -mindepth 1 -maxdepth 1 -type d | sort -V | tail -1)
  "$bt/apksigner" verify "$apk"
  "$bt/aapt" dump badging "$apk" >"$scratch/archived-badging"
  grep -E "^package: name='com.local.listentomusic' versionCode='316' versionName='1.21.93'" "$scratch/archived-badging"
  echo "LAUNCH_ARCHIVE verified=true sha256=$expected gradle=false generatedMedia=false"
elif [[ $mode == optimized-stack-play ]]; then
  # Disposable release-variant control, without instrumentation or owner keys.
  (( free_kib >= 10 * 1024 * 1024 ))
  mem_kib=$(awk '/^MemAvailable:/ {print $2}' /proc/meminfo)
  (( mem_kib >= 6 * 1024 * 1024 ))
  for var in ANDROID_RELEASE_KEYSTORE ANDROID_RELEASE_STORE_PASSWORD ANDROID_RELEASE_KEY_ALIAS ANDROID_RELEASE_KEY_PASSWORD; do
    [[ -z ${!var:-} ]]
  done
  python3 -B "$kit/make_fixtures.py" --prepare-optimized-play "$scratch"
  keytool -genkeypair -storetype PKCS12 -keystore "$scratch/cloud-test.p12" -alias synthetic \
    -storepass synthetic-only -keypass synthetic-only -keyalg RSA -keysize 2048 -validity 2 -dname 'CN=Hosted synthetic playback test'
  (cd "$android_project" && ANDROID_RELEASE_KEYSTORE="$scratch/cloud-test.p12" ANDROID_RELEASE_STORE_PASSWORD=synthetic-only \
    ANDROID_RELEASE_KEY_ALIAS=synthetic ANDROID_RELEASE_KEY_PASSWORD=synthetic-only bash ./gradlew :app:assembleRelease --no-daemon)
  apk="$android_project/app/build/outputs/apk/release/app-release.apk"
  test -s "$android_project/app/build/outputs/mapping/release/mapping.txt"
  bt=$(find "$sdk/build-tools" -mindepth 1 -maxdepth 1 -type d | sort -V | tail -1)
  "$bt/aapt" dump badging "$apk" >"$scratch/optimized-badging"
  grep -E "^package: name='com.local.listentomusic' versionCode='392' versionName='1.22.71'" "$scratch/optimized-badging"
  if grep -q '^application-debuggable' "$scratch/optimized-badging"; then exit 6; fi
  if ! "$bt/apksigner" verify --verbose --print-certs "$apk" >"$scratch/optimized-signing"; then
    head -n 18 "$scratch/optimized-signing" >&2
    echo 'OPT_SIGNER_FAIL Android signature verification failed' >&2
    exit 7
  fi
  keytool -exportcert -alias synthetic -keystore "$scratch/cloud-test.p12" -storepass synthetic-only -file "$scratch/test-cert.der"
  test -s "$scratch/test-cert.der"
  cert=$(sha256sum "$scratch/test-cert.der" | awk '{print $1}')
  # Build Tools can label a signer by scheme/API range. Compare the complete
  # set of certificate fingerprints instead of depending on its display label.
  python3 -B -c '
from pathlib import Path
import re, sys
report = Path(sys.argv[1]).read_text()
lines = [line.split("certificate SHA-256 digest:", 1)[1].strip().lower()
         for line in report.splitlines() if "certificate SHA-256 digest:" in line]
expected = sys.argv[2].lower()
if not re.fullmatch(r"[a-f0-9]{64}", expected) or set(lines) != {expected}:
    sys.exit(f"OPT_SIGNER_FAIL reported={len(lines)} distinct={len(set(lines))} exact=false")
print(f"OPT_SIGNER reported={len(lines)} distinct=1 exact=true")' "$scratch/optimized-signing" "$cert"
  printf 'OPT_BINARY r8=true debuggable=false ephemeralTestSigner=true sha256=%s\n' "$(sha256sum "$apk" | cut -d' ' -f1)"
else
test_assets="$android_project/app/src/androidTest/assets/ga-cloud-picture"
test_source="$android_project/app/src/androidTest/java/com/local/listentomusic/playback/CloudPictureProbeTest.kt"
[[ ! -e "$test_assets" && ! -e "$test_source" ]]
python3 -B "$kit/make_fixtures.py" "${fixture_options[@]}" "$test_assets"
if [[ $worker_load == hd-playback || ${#route_cases[@]} -gt 0 || $mode == decoder-complete-quick || $mode == decoder-platform-workers || $mode == decoder-image-surface || $mode == quick-stage-profile || $callback_route != off || $direct_android != off || $mode == wider-reuse || $mode == wider-partial || $mode == wider-user-flow || $mode == wider-playback || $mode == stack-flow ]]; then
  hd_options=(--hd)
  if [[ $mode == decoder-reference || $callback_route != off || $mode == wider-reuse ]]; then hd_options+=(--reference-only); fi
  if [[ $mode == decoder-companions || $mode == decoder-image-surface || $mode == wider-partial || $mode == wider-user-flow || $mode == wider-playback || $mode == stack-flow ]]; then hd_options+=(--companion-probe); fi
  if [[ $mode == wider-partial ]]; then hd_options+=(--extend-wider-playback); fi
  python3 -B "$kit/make_fixtures.py" "${hd_options[@]}" "$test_assets/hd"
  if [[ $mode == direct-avc-stack-cut-bounds ]]; then
    python3 -B "$kit/make_fixtures.py" --cadence-fixtures "$test_assets/hd"
  elif [[ $mode == direct-avc-stack-soft-match || $descriptor == true ]]; then
    python3 -B "$kit/make_fixtures.py" --edit-holdout "$test_assets/hd"
  fi
  sha256sum "$test_assets/hd/"*.mp4
fi
if [[ $mode == wider-reuse || $mode == wider-partial || $mode == wider-playback ]]; then
  if [[ $mode == wider-reuse || $mode == wider-partial ]]; then
    python3 -B "$kit/make_fixtures.py" --wider-fixtures "$test_assets/wider60"
    sha256sum "$test_assets/wider60/"*.mp4
  fi
  python3 -B "$kit/make_fixtures.py" --overlay-wider \
    "$android_project/app/src/main/java/com/local/listentomusic/playback/StackPictureAlign.kt"
  if [[ $mode == wider-partial ]]; then
    sha256sum "$kit/CloudPictureProbeTest.kt" "$android_project/app/src/main/java/com/local/listentomusic/playback/StackPictureAlign.kt"
  fi
  install -m 0644 "$kit/CloudPictureProbeTest.kt" "$test_source"
elif [[ $mode == wider-user-flow ]]; then
  install -m 0644 "$kit/CloudPictureProbeTest.kt" "$test_source"
else
  # The extra tests depend on observation hooks installed only in Wider mode.
  sed '/^\/\/ GA_CLOUD_WIDER_ONLY/,$d' "$kit/CloudPictureProbeTest.kt" >"$test_source"
fi
if [[ $mode == decoder-complete-quick || $mode == decoder-platform-workers || $mode == decoder-image-surface || $mode == quick-stage-profile || $callback_route != off || ( $direct_android != off && $direct_android != stack-ui ) ]]; then
  decoder_source='greater-art/app/src/main/java/com/local/listentomusic/playback/StackPictureAlign.kt'
  stage=--prepare-complete-quick
  if [[ $mode == decoder-platform-workers ]]; then stage=--prepare-platform-workers; fi
  if [[ $mode == decoder-image-surface ]]; then stage=--prepare-image-surface; fi
  if [[ $mode == quick-stage-profile ]]; then stage=--prepare-quick-profile; fi
  if [[ $callback_route != off ]]; then stage=--prepare-quick-callbacks; fi
  python3 -B "$kit/make_fixtures.py" "$stage" "$source_root/$decoder_source"
  [[ $(git -C "$source_root" diff --name-only) == "$decoder_source" ]]
  sha256sum "$test_source" "$source_root/$decoder_source"
fi
if [[ $direct_android != off ]]; then
  # Official FFmpeg n8.0.3, locked to the commit, and the Android NDK.
  # The descriptor variant packages its reader in the test build, with no shell copy.
  ffmpeg_commit=8ae0b34901ba60a802f183ee75a250a9fc3e09a5
  ndk=28.2.13676358
  toolchain="$sdk/ndk/$ndk/toolchains/llvm/prebuilt/linux-x86_64/bin"
  android_cc="$toolchain/x86_64-linux-android26-clang"
  if [[ ! -x "$android_cc" ]]; then "$sdkmanager" --install "ndk;$ndk"; fi
  direct_stage=--prepare-direct-avc-android
  if [[ $direct_android == stack-ui ]]; then direct_stage=--prepare-direct-avc-stack; fi
  python3 -B "$kit/make_fixtures.py" "$direct_stage" "$scratch"
  if [[ $cold_cost == true ]]; then python3 -B "$kit/make_fixtures.py" --cold-cost-stage "$scratch"; fi
  if [[ $frame_events == true ]]; then python3 -B "$kit/make_fixtures.py" --frame-events-stage "$scratch"; fi
  if [[ $direct_android == stack-ui ]]; then
    service='greater-art/app/src/main/java/com/local/listentomusic/playback/PlaybackService.kt'
    controller='greater-art/app/src/main/java/com/local/listentomusic/playback/StackAlignmentController.kt'
    decoder='greater-art/app/src/main/java/com/local/listentomusic/playback/StackPictureAlign.kt'
    screen='greater-art/app/src/main/java/com/local/listentomusic/ui/StackScreen.kt'
    git -C "$source_root" apply --recount --directory="$(dirname -- "$controller")" "$scratch/picture-review-guard.patch"
    git -C "$source_root" apply --recount "$scratch/picture-live-transport.patch"
    overlay=("$service" "$controller" "$decoder" "$screen")
    if [[ $frame_events == true ]]; then overlay+=('greater-art/app/src/main/java/com/local/listentomusic/ui/components/AppBackground.kt'); fi
    if [[ $mode == direct-avc-stack-boundary ]]; then overlay+=("${service%/*}/StackPlaybackCoordinator.kt"); fi
    if [[ $mode == direct-avc-stack-scroll ]]; then
      overlay+=('greater-art/app/src/main/java/com/local/listentomusic/ui/GreaterArtApp.kt'
                'greater-art/app/src/main/java/com/local/listentomusic/ui/components/AppBackground.kt')
    elif [[ $mode == direct-avc-stack-review ]]; then
      overlay+=('greater-art/app/src/main/java/com/local/listentomusic/ui/StackAlignmentReview.kt')
    fi
    [[ $(git -C "$source_root" diff --name-only) == $(printf '%s\n' "${overlay[@]}" | LC_ALL=C sort) ]]
    git -C "$source_root" diff --check
    (cd -- "$source_root" && sha256sum "${overlay[@]}")
    sha256sum "$(dirname -- "$test_source")/CloudDirectAvcStackTest.kt" "$test_assets/direct-stack/"*.mp4
  fi
  git init -q "$scratch/ffmpeg"
  git -C "$scratch/ffmpeg" fetch --depth=1 https://github.com/FFmpeg/FFmpeg.git "$ffmpeg_commit"
  git -C "$scratch/ffmpeg" checkout -q --detach FETCH_HEAD
  [[ $(git -C "$scratch/ffmpeg" rev-parse HEAD) == "$ffmpeg_commit" ]]
  printf 'DIRECT_AVC_TOOLCHAIN ffmpeg=%s ndk=%s target=x86_64-linux-android26\n' "$ffmpeg_commit" "$ndk"
  (
    cd "$scratch/ffmpeg"
    io_flags=(--enable-protocol=file)
    if [[ $descriptor == true ]]; then io_flags=(--enable-pic --disable-protocols); fi
    ./configure --prefix="$scratch/native" --target-os=android --arch=x86_64 --enable-cross-compile \
      --cc="$android_cc" --ar="$toolchain/llvm-ar" --nm="$toolchain/llvm-nm" \
      --ranlib="$toolchain/llvm-ranlib" --strip="$toolchain/llvm-strip" \
      --disable-autodetect --disable-doc --disable-debug --disable-programs --disable-network \
      --disable-everything "${io_flags[@]}" --enable-demuxer=mov --enable-decoder=h264 \
      --enable-pthreads --disable-avdevice --disable-avfilter --disable-swscale --disable-swresample \
      --enable-static --disable-shared
    make -s -j"$(nproc)"
    make -s install
  )
  avc_flags=()
  avc_verify=()
  if [[ $direct_android == low-cpu || $direct_android == stack-ui ]]; then
    avc_flags=(-DGA_DIRECT_AVC_LOW_CPU)
    avc_verify=(--direct-avc-low-cpu)
  fi
  printf 'DIRECT_AVC_PROFILE=%s\n' "$direct_android"
  if [[ $descriptor == true ]]; then
    jni="$android_project/app/src/debug/jniLibs/x86_64"
    mkdir -p "$jni"
    [[ ! -e "$jni/libga_uri.so" ]]
    "$android_cc" -O3 -fPIC -shared -Wall -Wextra -Werror "${avc_flags[@]}" -I"$scratch/native/include" \
      "$scratch/direct_uri.c" -L"$scratch/native/lib" -lavformat -lavcodec -lavutil -lm -ldl \
      -Wl,--no-undefined,--exclude-libs,ALL,-z,max-page-size=16384,-soname,libga_uri.so -o "$jni/libga_uri.so"
    sha256sum "$scratch/direct_uri.c" "$jni/libga_uri.so"
  else
    "$android_cc" -O3 -Wall -Wextra -Werror "${avc_flags[@]}" -I"$scratch/native/include" "$scratch/direct_avc.c" \
      -L"$scratch/native/lib" -lavformat -lavcodec -lavutil -lm -ldl -o "$scratch/direct-avc"
    sha256sum "$scratch/direct_avc.c" "$scratch/direct-avc"
  fi
  sha256sum "$(dirname -- "$test_source")/CloudDirectAvcAndroidTest.kt" "$test_assets/hd/edited-offsets.mp4"
fi
if [[ $mode == stack-flow || $mode == wider-user-flow ]]; then
  stage=--prepare-stack-flow
  if [[ $mode == wider-user-flow ]]; then stage=--prepare-wider-flow; fi
  python3 -B "$kit/make_fixtures.py" "$stage" "$scratch"
  sha256sum "$(dirname -- "$test_source")/CloudStackPictureFlowTest.kt" \
    "$test_assets/stack-flow/"*.mp4 >"$scratch/stack-inputs.sha256"
  sha256sum "$scratch/picture-review-guard.patch" "$scratch/picture-live-transport.patch"
  if [[ $mode == wider-user-flow ]]; then
    controller='greater-art/app/src/main/java/com/local/listentomusic/playback/StackAlignmentController.kt'
    decoder='greater-art/app/src/main/java/com/local/listentomusic/playback/StackPictureAlign.kt'
    screen='greater-art/app/src/main/java/com/local/listentomusic/ui/StackScreen.kt'
    git -C "$source_root" apply --recount --directory="$(dirname -- "$controller")" "$scratch/picture-review-guard.patch"
    git -C "$source_root" apply --recount "$scratch/picture-live-transport.patch"
    [[ $(git -C "$source_root" diff --name-only) == "$controller"$'\n'"$decoder"$'\n'"$screen" ]]
    sha256sum --check "$scratch/stack-inputs.sha256"
    sha256sum "$source_root/$controller" "$source_root/$decoder" "$source_root/$screen"
  fi
fi
sha256sum "$test_assets/"*.mp4

# Build before booting to avoid simultaneous Gradle and emulator memory use.
(
  cd "$android_project"
  bash ./gradlew :app:assembleDebug :app:assembleDebugAndroidTest --no-daemon
)
sha256sum "$apk" "$test_apk"
if [[ ${GA_PROBE_MODE:-} == direct-avc-stack-edge-observer || $cold_cost == true ]]; then
  python3 -B "$kit/make_fixtures.py" --verify-edge-apk "$test_apk"
fi
if [[ $descriptor == true ]]; then
  unzip -Z1 "$apk" | grep -Fx 'lib/x86_64/libga_uri.so'
  unzip -p "$apk" lib/x86_64/libga_uri.so | sha256sum
fi
fi

if [[ ! -f "$sdk/system-images/android-36/google_apis/x86_64/package.xml" ]]; then
  "$sdkmanager" --install "$image"
fi
avd_name='ga_cloud_picture_api36'
printf 'no\n' | "$avdmanager" create avd --name "$avd_name" --package "$image"
mem_kib=$(awk '/^MemAvailable:/ { print $2 }' /proc/meminfo)
printf 'PREBOOT_AVAILABLE_KIB=%s\n' "$mem_kib"
if (( mem_kib < 5 * 1024 * 1024 )); then
  echo "Less than 5 GiB available for the 4 GiB diagnostic emulator." >&2
  exit 4
fi

serial='emulator-5554'
"$emulator" -avd "$avd_name" -port 5554 -accel on -cores 3 -memory 4096 -gpu software \
  -no-window -no-audio -no-boot-anim -no-snapshot >"$scratch/boot.log" 2>&1 &
emu_pid=$!
stack_host_sampler=
stop_stack_host_sampler() {
  if [[ -n $stack_host_sampler ]]; then
    kill -TERM "$stack_host_sampler" 2>/dev/null || true
    wait "$stack_host_sampler" || true
    stack_host_sampler=
  fi
}
finish() {
  local status=$?
  stop_stack_host_sampler
  if (( status != 0 )); then tail -n 45 "$scratch/boot.log" >&2 || true; fi
  kill "$emu_pid" 2>/dev/null || true
  wait "$emu_pid" 2>/dev/null || true
  return "$status"
}
trap finish EXIT

deadline=$((SECONDS + 300))
while [[ $(timeout 8s "$adb" -s "$serial" shell getprop sys.boot_completed 2>/dev/null | tr -d '\r' || true) != 1 ]]; do
  kill -0 "$emu_pid" || exit 5
  if (( SECONDS >= deadline )); then echo "Emulator boot timed out." >&2; exit 5; fi
  sleep 2
done
[[ $("$adb" -s "$serial" emu avd name | head -n 1 | tr -d '\r') == "$avd_name" ]]
[[ $("$adb" -s "$serial" shell getprop ro.build.version.sdk | tr -d '\r') == 36 ]]
[[ $("$adb" -s "$serial" shell getprop ro.product.cpu.abi | tr -d '\r') == x86_64 ]]
"$adb" -s "$serial" install "$apk"
if [[ $mode == optimized-stack-play || $mode == launcher-only ]]; then
  pkg=com.local.listentomusic
  installed=$("$adb" -s "$serial" shell pm path "$pkg" | tr -d '\r' | sed -n 's/^package://p')
  [[ "$installed" == /data/app/*/base.apk && "$installed" != *$'\n'* ]]
  expected=$(sha256sum "$apk" | awk '{print $1}')
  actual=$("$adb" -s "$serial" shell sha256sum "$installed" | awk '{print $1}')
  [[ "$expected" == "$actual" ]]
  printf 'OPT_INSTALLED package=%s sha256=%s exact=true\n' "$pkg" "$actual"
  "$adb" -s "$serial" shell input keyevent KEYCODE_WAKEUP
  "$adb" -s "$serial" shell wm dismiss-keyguard
  "$adb" -s "$serial" shell pm revoke "$pkg" android.permission.POST_NOTIFICATIONS
  for flag in user-set user-fixed; do
    "$adb" -s "$serial" shell pm set-permission-flags "$pkg" android.permission.POST_NOTIFICATIONS "$flag"
  done
  if [[ $mode == launcher-only ]]; then
    python3 -u -B "$kit/make_fixtures.py" --launcher-only "$adb" "$serial" "$scratch"
    exit 0
  fi
  python3 -u -B "$kit/make_fixtures.py" --run-optimized-play "$adb" "$serial" "$scratch"
  exit 0
fi
"$adb" -s "$serial" install "$test_apk"

run_test() {
  local label="$1" success="$2"
  shift 2
  printf 'INSTRUMENTATION_BEGIN label=%s\n' "$label"
  timeout 240s "$adb" -s "$serial" shell am instrument -w -e gaCloudPicture generated-only \
    "$@" "$component" | tr -d '\r' | tee "$scratch/instrumentation-$label.log" || {
      local status=$?
      printf 'INSTRUMENTATION_ABORT label=%s exit=%s\n' "$label" "$status" >&2
      return "$status"
    }
  grep -Fxq "$success" "$scratch/instrumentation-$label.log" || {
    printf 'INSTRUMENTATION_ABORT label=%s no_junit_success=true\n' "$label" >&2
    return 1
  }
}
run_test smoke 'OK (2 tests)' -e class \
  "$probe#quickFindsKnownOffsetAndRejectsUnrelated,$probe#widerFindsKnownOffsetOutsideQuick"
"$adb" -s "$serial" logcat -d -s 'GA-CloudPicture:I' 'GA-StackPictureDecode:I'
echo "SYNTHETIC_CLOUD_SMOKE_PASS (not the owned A55 and not an optimized APK verification)"

if [[ $direct_android != off ]]; then
  guest=/data/local/tmp/ga-direct-avc
  direct_probe=com.local.listentomusic.playback.CloudDirectAvcAndroidTest
  if [[ $descriptor == true ]]; then
    "$adb" -s "$serial" shell "test ! -e '$guest'"
    installed=$("$adb" -s "$serial" shell pm path com.local.listentomusic | tr -d '\r' | sed -n 's/^package://p')
    [[ -n $installed && $("$adb" -s "$serial" shell sha256sum "$installed" | awk '{print $1}') == $(sha256sum "$apk" | awk '{print $1}') ]]
  else
    "$adb" -s "$serial" shell "command -v timeout && mkdir '$guest' && mkdir '$guest/hd' '$guest/small'"
    "$adb" -s "$serial" push "$scratch/direct-avc" "$guest/direct-avc"
    [[ $("$adb" -s "$serial" shell "sha256sum '$guest/direct-avc'" | cut -d' ' -f1) == $(sha256sum "$scratch/direct-avc" | cut -d' ' -f1) ]]
    "$adb" -s "$serial" shell "chmod 700 '$guest/direct-avc'"
  fi
  if [[ $direct_android == stack-ui ]]; then
    stack_names=(reference shift-500ms shift-250ms unrelated shift-1000ms shift-1500ms)
    if [[ $descriptor == true ]]; then
      stack_names=()
    elif [[ $mode == direct-avc-stack-cut-bounds ]]; then
      stack_names=(cadence-0 cadence-1 cadence-2 cadence-5 cadence-3 cadence-4)
    elif [[ $mode == direct-avc-stack-soft-match ]]; then
      stack_names=(editmix-3-0 editmix-3-1 editmix-3-2 editmix-3-3 editmix-3-4 editmix-3-5)
    fi
    for name in "${stack_names[@]}"; do
      fixture="$test_assets/direct-stack/$name.mp4"
      "$adb" -s "$serial" push "$fixture" "$guest/hd/$name.mp4"
      [[ $("$adb" -s "$serial" shell "sha256sum '$guest/hd/$name.mp4'" | cut -d' ' -f1) == $(sha256sum "$fixture" | cut -d' ' -f1) ]]
    done
    # Provision only this fresh API 36 guest. A declined notification request
    # must not take focus from the real Stack screen during the timing check.
    "$adb" -s "$serial" shell input keyevent KEYCODE_WAKEUP
    "$adb" -s "$serial" shell wm dismiss-keyguard
    "$adb" -s "$serial" shell pm revoke com.local.listentomusic android.permission.POST_NOTIFICATIONS
    "$adb" -s "$serial" shell pm set-permission-flags com.local.listentomusic android.permission.POST_NOTIFICATIONS user-set
    "$adb" -s "$serial" shell pm set-permission-flags com.local.listentomusic android.permission.POST_NOTIFICATIONS user-fixed
    "$adb" -s "$serial" shell dumpsys package com.local.listentomusic | awk '
      /android.permission.POST_NOTIFICATIONS: granted=false/ && /USER_SET/ && /USER_FIXED/ { denied=1 }
      END { exit !denied }'
    flow='com.local.listentomusic.playback.CloudDirectAvcStackTest#quickReviewAndApplyInMainActivity'
    run_stack() {
      local label=$1
      shift
      "$adb" -s "$serial" shell am force-stop com.local.listentomusic
      if ! run_test "$label" 'OK (1 test)' -e class "$flow" "$@"; then
        "$adb" -s "$serial" logcat -d -s 'GA-DirectAvcStack:I' 'GA-StackPictureDecode:I' 'GreaterArtSurface:D' 'AndroidRuntime:E' | tail -n 120
        "$adb" -s "$serial" shell dumpsys window | awk '/mCurrentFocus=|mFocusedApp=|mShowingLockscreen=/' | tail -n 6
        exit 6
      fi
    }
    stack_receipt=--verify-direct-avc-stack
    if [[ $mode == direct-avc-stack-cut-bounds ]]; then
      run_stack stack-cut-bounds -e gaStackCutBounds true
    elif [[ $mode == direct-avc-stack-soft-match ]]; then
      run_stack stack-soft-match -e gaStackSoftMatch true
    elif [[ $mode == direct-avc-stack-boundary ]]; then
      # Collect BOTH arms before grading either one. Never rerun an arm to replace a miss.
      suite_ok=true
      for placement in "${placements[@]}"; do
        "$adb" -s "$serial" shell am force-stop com.local.listentomusic
        if ! run_test "apply-$placement" 'OK (1 test)' -e class "$flow" -e gaStackSoftMatch true -e gaStackUri true -e gaBoundary "$placement"; then
          suite_ok=false
        fi
        "$adb" -s "$serial" logcat -d -v raw -s 'GA-DirectAvcStack:I' | tr -d '\r' |
          awk -v arm="arm=$placement" '/^STACK_BOUNDARY_/ && $2 == arm' | tee -a "$scratch/boundary-pair.log"
      done
      "$adb" -s "$serial" shell "test ! -e '$guest'"
      python3 -B "$kit/make_fixtures.py" --verify-direct-avc-stack "$scratch/boundary-pair.log"
      [[ $suite_ok == true ]]
      exit 0
    elif [[ $cold_cost == true ]]; then
      "$adb" -s "$serial" shell am force-stop com.local.listentomusic
      test_ok=true
      if [[ $frame_events == true ]]; then
        "$adb" -s "$serial" logcat -v raw -s 'GA-DirectAvcStack:I' > "$scratch/direct-stream.log" &
        frame_log_pid=$!
      fi
      run_test stack-cold-cost 'OK (1 test)' -e class "$flow" -e gaStackSoftMatch true -e gaStackUri true || test_ok=false
      if [[ $frame_events == true ]]; then
        for _ in {1..25}; do grep -q '^STACK_FE_END' "$scratch/direct-stream.log" && break; sleep 0.2; done
        kill "$frame_log_pid" 2>/dev/null || true
        wait "$frame_log_pid" || true
        tr -d '\r' < "$scratch/direct-stream.log" | tee "$scratch/direct-stack.log"
      else
        "$adb" -s "$serial" logcat -d -v raw -s 'GA-DirectAvcStack:I' | tr -d '\r' | tee "$scratch/direct-stack.log"
      fi
      "$adb" -s "$serial" shell "test ! -e '$guest'"
      event_ok=true
      if [[ $frame_events == true ]]; then python3 -B "$kit/make_fixtures.py" --frame-events-report "$scratch/direct-stack.log" || event_ok=false; fi
      python3 -B "$kit/make_fixtures.py" --cold-cost-report "$scratch/direct-stack.log"
      [[ $test_ok == true ]]
      python3 -B "$kit/make_fixtures.py" --verify-direct-avc-stack "$scratch/direct-stack.log"
      [[ $event_ok == true ]]
      exit 0
    elif [[ $descriptor == true ]]; then
      run_stack stack-selected-uri -e gaStackSoftMatch true -e gaStackUri true
      "$adb" -s "$serial" shell "test ! -e '$guest'"
      echo "STACK_URI_SHELL_SOURCE absentBeforeAndAfter=true"
    elif [[ $mode == direct-avc-stack-jank ]]; then
      run_stack stack-jank-close -e gaStackJankArm close
      run_stack stack-jank-apply -e gaStackJankArm apply
      stack_receipt=--compare-stack-jank
    elif [[ $mode == direct-avc-stack-scan ]]; then
      run_stack stack-scan-decode -e gaStackScanArm decode
      run_stack stack-scan-replay -e gaStackScanArm replay
      stack_receipt=--compare-stack-scan
    elif [[ $mode == direct-avc-stack-controls ]]; then
      run_stack stack-direct-avc-controls -e gaStackControls true
      stack_receipt=--verify-stack-controls
    elif [[ $mode == direct-avc-stack-scroll ]]; then
      run_stack stack-scroll-detach -e gaStackSurfaceArm detach
      run_stack stack-scroll-hold -e gaStackSurfaceArm hold
      stack_receipt=--compare-stack-scroll
    elif [[ $mode == direct-avc-stack-review ]]; then
      for review_arm in paths-only-source guarded-source guarded-primary; do
        run_stack "stack-review-$review_arm" -e gaStackStaleReview "$review_arm"
        "$adb" -s "$serial" logcat -d -v raw -s 'GA-DirectAvcStack:I' | tr -d '\r' |
          awk -v prefix="STACK_REVIEW_ARM arm=$review_arm pid=" 'index($0, prefix) == 1 { seen=1 } seen' |
          tee -a "$scratch/direct-review.log"
      done
      python3 -B "$kit/make_fixtures.py" --verify-stack-stale-review "$scratch/direct-review.log"
      exit 0
    elif [[ $mode == direct-avc-stack-steady ]]; then
      # Use the first fixed playback-only control. Do not retry until a baseline happens to look quiet.
      for arm in play quick; do
        run_stack "stack-steady-$arm" -e gaStackSteady "$arm"
        "$adb" -s "$serial" logcat -d -v raw -s 'GA-DirectAvcStack:I' | tr -d '\r' |
          awk -v prefix="STACK_STEADY_ARM arm=$arm pid=" 'index($0, prefix) == 1 { seen=1 } seen' |
          tee -a "$scratch/steady-scene.log"
        python3 -B "$kit/make_fixtures.py" --stack-steady "$arm" "$scratch/steady-scene.log" |
          tee "$scratch/steady-verdict"
        if [[ $arm == play ]] && ! grep -Fxq 'STACK_STEADY_NEXT runQuick=true' "$scratch/steady-verdict"; then
          grep -Fxq 'STACK_STEADY_NEXT runQuick=false' "$scratch/steady-verdict"
          exit 0
        fi
      done
      exit 0
    elif [[ $mode == direct-avc-stack-trace ]]; then
      # Trace the guest scheduler and frame timeline, not the host scheduler;
      # preserve the same app, complete scan, display configuration and video.
      trace_key=ga-stack-quick-local
      trace_guest=/data/misc/perfetto-traces/ga-stack-quick.pftrace
      "$adb" -s "$serial" shell -T perfetto --txt -c - -o "$trace_guest" --detach="$trace_key" <<'PERFETTO_CONFIG'
duration_ms: 190000
write_into_file: true
file_write_period_ms: 200000
flush_period_ms: 200000
max_file_size_bytes: 125829120
buffers { size_kb: 98304 fill_policy: RING_BUFFER }
buffers { size_kb: 8192 fill_policy: RING_BUFFER }
data_sources {
  config {
    name: "linux.ftrace"
    ftrace_config {
      ftrace_events: "sched/sched_switch"
      ftrace_events: "sched/sched_waking"
      ftrace_events: "sched/sched_process_exit"
      ftrace_events: "sched/sched_process_free"
      ftrace_events: "task/task_newtask"
      ftrace_events: "task/task_rename"
      atrace_categories: "gfx"
      atrace_categories: "view"
      atrace_apps: "com.local.listentomusic"
    }
  }
}
data_sources {
  config {
    name: "linux.process_stats"
    target_buffer: 1
    process_stats_config { scan_all_processes_on_start: true }
  }
}
data_sources { config { name: "android.surfaceflinger.frametimeline" target_buffer: 1 } }
PERFETTO_CONFIG
      "$adb" -s "$serial" shell -T perfetto --is_detached="$trace_key"
      python3 -B "$kit/make_fixtures.py" --sample-stack-host "$emu_pid" "$adb" "$scratch/stack-host.json" &
      stack_host_sampler=$!
      run_stack stack-frame-trace -e gaStackJankArm apply -e gaStackTrace true
      stop_stack_host_sampler
      timeout 30s "$adb" -s "$serial" shell -T perfetto --attach="$trace_key" --stop
      "$adb" -s "$serial" logcat -d -v raw -s 'GA-DirectAvcStack:I' | tr -d '\r' | tee "$scratch/direct-stack.log"
      "$adb" -s "$serial" pull "$trace_guest" "$scratch/stack.pftrace"
      [[ -s "$scratch/stack.pftrace" && $(stat -c %s "$scratch/stack.pftrace") -le 125829120 ]]
      # Read only the official, digest-checked processor on the disposable host.
      perfetto_url=https://github.com/google/perfetto/releases/download/v59.1/linux-amd64.zip
      perfetto_sha=7deb8c2572c6ae7ec80cd719d388041079827b0c44a1659694d5d88faa4f501e
      curl --proto '=https' --proto-redir '=https' --max-time 60 -fLsS "$perfetto_url" -o "$scratch/perfetto.zip"
      printf '%s  %s\n' "$perfetto_sha" "$scratch/perfetto.zip" | sha256sum -c -
      perfetto_member=$(unzip -Z1 "$scratch/perfetto.zip" | awk '/(^|\/)trace_processor_shell$/')
      [[ -n $perfetto_member && $perfetto_member != *$'\n'* ]]
      unzip -p "$scratch/perfetto.zip" "$perfetto_member" >"$scratch/ga-trace-processor"
      chmod 700 "$scratch/ga-trace-processor"
      python3 -B "$kit/make_fixtures.py" --verify-stack-trace "$scratch/ga-trace-processor" "$scratch/stack.pftrace" \
        --stack-host-stats "$scratch/stack-host.json" "$scratch/direct-stack.log"
      exit 0
    else
      run_stack direct-avc-stack-ui
    fi
    "$adb" -s "$serial" logcat -d -v raw -s 'GA-DirectAvcStack:I' | tr -d '\r' | tee "$scratch/direct-stack.log"
    python3 -B "$kit/make_fixtures.py" "$stack_receipt" "$scratch/direct-stack.log"
    exit 0
  fi
  for name in reference shift-500ms shift-250ms unrelated shift-1000ms shift-1500ms edited-offsets; do
    "$adb" -s "$serial" push "$test_assets/hd/$name.mp4" "$guest/hd/$name.mp4"
  done
  for name in reference shift-27s; do
    "$adb" -s "$serial" push "$test_assets/$name.mp4" "$guest/small/$name.mp4"
  done
  direct_logs() {
    "$adb" -s "$serial" logcat -d -v raw -s 'GA-DirectAvc:I' 'GA-CloudQuickFull:I' | tr -d '\r' | tee "$scratch/direct-avc-android.log"
  }
  "$adb" -s "$serial" shell am force-stop com.local.listentomusic
  if ! run_test direct-avc-quick 'OK (1 test)' -e class "$direct_probe#allSixWhileNativeVideoPlays"; then
    direct_logs
    "$adb" -s "$serial" logcat -d -s 'GA-CloudCleanup:I' 'AndroidRuntime:E'
    exit 6
  fi
  "$adb" -s "$serial" shell am force-stop com.local.listentomusic
  if ! run_test direct-avc-controls 'OK (1 test)' -e class "$direct_probe#rejectionControlsRejectConflictsAndOffsetsOutsideQuick"; then
    direct_logs
    exit 6
  fi
  direct_logs
  python3 -B "$kit/make_fixtures.py" --verify-direct-avc-android candidate "${avc_verify[@]}" \
    "$scratch/direct-avc-android.log" | tee "$scratch/direct-screen.log"
  # Do not spend baseline or repeat trials on an arm that failed the playback screen.
  if ! grep -Eq '^DIRECT_AVC_ANDROID_SCREEN .* playable=true$' "$scratch/direct-screen.log"; then exit 0; fi
  "$adb" -s "$serial" shell am force-stop com.local.listentomusic
  if ! run_test direct-avc-baseline 'OK (1 test)' -e class "$probe#completeQuickRouteProbe" \
    -e gaDecoderRoute local -e gaRoutePair 1; then
    direct_logs
    exit 6
  fi
  direct_logs
  python3 -B "$kit/make_fixtures.py" --verify-direct-avc-android pair "${avc_verify[@]}" "$scratch/direct-avc-android.log"
  exit 0
fi

if [[ $mode == quick-stage-profile ]]; then
  for profile in control hd; do
    "$adb" -s "$serial" shell am force-stop com.local.listentomusic
    if ! run_test "quick-stage-$profile" 'OK (1 test)' -e class "$probe#stagesOfUnchangedQuick" \
      -e gaQuickProfile "$profile"; then
      "$adb" -s "$serial" logcat -d -s 'GA-QuickStages:I' 'GA-StackPictureDecode:I' 'GA-CloudCleanup:I' 'AndroidRuntime:E'
      exit 6
    fi
  done
  "$adb" -s "$serial" logcat -d -v raw -s 'GA-QuickStages:I' | tr -d '\r' | tee "$scratch/quick-stage-profile.log"
  python3 -B "$kit/make_fixtures.py" --verify-quick-profile "$scratch/quick-stage-profile.log"
  exit 0
fi

if [[ $callback_route != off ]]; then
  for pair in 1 2; do
    if [[ $pair == 1 ]]; then order=(poll callback); else order=(callback poll); fi
    for arm in "${order[@]}"; do
      "$adb" -s "$serial" shell am force-stop com.local.listentomusic
      if ! run_test "callback-$pair-$arm" 'OK (1 test)' -e class "$probe#callbackDecoderProbe" \
        -e gaCallbackPair "$pair" -e gaCallbackArm "$arm" -e gaCallbackCodec "$callback_route"; then
        "$adb" -s "$serial" logcat -d -s 'GA-QuickCallback:I' 'GA-StackPictureDecode:I' 'GA-CloudCleanup:I' 'AndroidRuntime:E'
        exit 6
      fi
    done
    "$adb" -s "$serial" logcat -d -v raw -s 'GA-QuickCallback:I' | tr -d '\r' | tee "$scratch/quick-callbacks.log"
    python3 -B "$kit/make_fixtures.py" --compare-quick-callbacks "$pair" --callback-codec "$callback_route" \
      "$scratch/quick-callbacks.log" | tee "$scratch/callback-screen.log"
    if ! grep -Fxq "QUICK_CALLBACK_SCREEN pairs=$pair advance=true" "$scratch/callback-screen.log"; then break; fi
  done
  exit 0
fi

if [[ $mode == decoder-image-surface ]]; then
  for surface_case in matched conflicting; do
    pairs=2
    if [[ $surface_case == conflicting ]]; then pairs=1; fi
    for ((pair=1; pair<=pairs; pair++)); do
      if [[ $surface_case == matched && $pair == 1 ]]; then order=(reader buffer); else order=(buffer reader); fi
      for output in "${order[@]}"; do
        "$adb" -s "$serial" shell am force-stop com.local.listentomusic
        if ! run_test "image-surface-$surface_case-$pair-$output" 'OK (1 test)' -e class "$probe#imageSurfaceProbe" \
          -e gaSurfaceCase "$surface_case" -e gaSurfacePair "$pair" -e gaAnalysisOutput "$output"; then
          "$adb" -s "$serial" logcat -d -s 'GA-ImageSurface:I' 'GA-StackPictureDecode:I' 'GA-CloudCleanup:I' 'AndroidRuntime:E'
          exit 6
        fi
      done
      "$adb" -s "$serial" logcat -d -v raw -s 'GA-ImageSurface:I' | tr -d '\r' | tee "$scratch/image-surface.log"
      python3 -B "$kit/make_fixtures.py" --compare-image-surface "$surface_case" --surface-pairs "$pair" "$scratch/image-surface.log"
    done
  done
  exit 0
fi

if [[ $mode == decoder-complete-quick || $mode == decoder-platform-workers ]]; then
  arm_first=local arm_second=platform
  test_method=completeQuickRouteProbe comparison=--compare-complete-quick
  arm_arg=gaDecoderRoute log_tag=GA-CloudQuickFull
  if [[ $mode == decoder-platform-workers ]]; then
    arm_first=1 arm_second=2
    test_method=platformQuickWorkersProbe comparison=--compare-platform-workers
    arm_arg=gaWorkerCount log_tag=GA-CloudQuickWorkers
  fi
  quick_log() {
    "$adb" -s "$serial" logcat -d -v raw -s "$log_tag:I" | tr -d '\r' | tee "$scratch/quick-full.log"
  }
  for pair in 1 2 3 4 5; do
    if (( pair % 2 )); then order=("$arm_first" "$arm_second"); else order=("$arm_second" "$arm_first"); fi
    for arm in "${order[@]}"; do
      "$adb" -s "$serial" shell am force-stop com.local.listentomusic
      if ! run_test "full-quick-$pair-$arm" 'OK (1 test)' -e class "$probe#$test_method" \
        -e gaRoutePair "$pair" -e "$arm_arg" "$arm"; then
        quick_log
        "$adb" -s "$serial" logcat -d -s 'GA-StackPictureDecode:I' 'GA-CloudCleanup:I' 'AndroidRuntime:E'
        exit 6
      fi
    done
    # Even a true timeout leaves a receipt. Run its other arm before deciding
    # if this six-clip workload qualifies for the five-pair comparison.
    if (( pair == 1 || pair == 5 )); then
      quick_log
      python3 -B "$kit/make_fixtures.py" "$comparison" "$pair" "$scratch/quick-full.log"
    fi
  done
  exit 0
fi

if [[ $mode == wider-user-flow ]]; then
  wider_flow='com.local.listentomusic.playback.CloudStackPictureFlowTest#widerAfterTheRealQuickDeadline'
  for phase in full reuse changed; do
    "$adb" -s "$serial" shell am force-stop com.local.listentomusic
    if ! run_test "wider-user-$phase" 'OK (1 test)' -e class "$wider_flow" -e gaWiderFlow "$phase"; then
      "$adb" -s "$serial" logcat -d -s 'GA-CloudWiderFlow:I' 'GA-StackPictureDecode:I' 'ExoPlayerImplInternal:E'
      exit 6
    fi
  done
  "$adb" -s "$serial" logcat -d -v raw -s 'GA-CloudWiderFlow:I' | tr -d '\r' | tee "$scratch/wider-flow.log"
  python3 -B "$kit/make_fixtures.py" --verify-wider-flow "$scratch/wider-flow.log"
  exit 0
fi

if [[ $mode == stack-flow ]]; then
  stack_test='com.local.listentomusic.playback.CloudStackPictureFlowTest#pictureScanKeepsVideoMovingAndAppliesOnlyTheReviewedOffset'
  stack_log() {
    "$adb" -s "$serial" logcat -d -v raw -s 'GA-CloudStackFlow:I' | tr -d '\r' | tee "$scratch/stack-flow.log"
  }
  "$adb" -s "$serial" shell am force-stop com.local.listentomusic
  printf 'INSTRUMENTATION_BEGIN label=stack-baseline\n'
  if timeout 240s "$adb" -s "$serial" shell am instrument -w -e gaCloudPicture generated-only \
    -e class "$stack_test" "$component" | tr -d '\r' | tee "$scratch/stack-baseline.txt"; then
    :
  else
    status=$?
    [[ $status == 1 ]]
  fi
  if ! grep -Fq 'java.lang.AssertionError: Picture scan paused Stack playback' "$scratch/stack-baseline.txt" ||
     ! grep -Eq 'Tests run: 1, +Failures: 1' "$scratch/stack-baseline.txt"; then
    "$adb" -s "$serial" logcat -d -s 'GA-CloudStackFlow:I' 'GA-StackPictureDecode:I' 'ExoPlayerImplInternal:E' 'AndroidRuntime:E'
    echo 'STACK_FLOW_BASELINE=UNQUALIFIED' >&2
    exit 6
  fi
  stack_log
  python3 -B "$kit/make_fixtures.py" --verify-stack-flow baseline "$scratch/stack-flow.log"

  controller='greater-art/app/src/main/java/com/local/listentomusic/playback/StackAlignmentController.kt'
  screen='greater-art/app/src/main/java/com/local/listentomusic/ui/StackScreen.kt'
  git -C "$source_root" apply --recount --directory="$(dirname -- "$controller")" "$scratch/picture-review-guard.patch"
  git -C "$source_root" apply --recount "$scratch/picture-live-transport.patch"
  [[ $(git -C "$source_root" diff --name-only) == "$controller"$'\n'"$screen" ]]
  sha256sum --check "$scratch/stack-inputs.sha256"
  sha256sum "$source_root/$controller" "$source_root/$screen"
  (
    cd "$android_project"
    bash ./gradlew :app:assembleDebug :app:assembleDebugAndroidTest --no-daemon
  )
  "$adb" -s "$serial" shell am force-stop com.local.listentomusic
  "$adb" -s "$serial" install -r "$apk"
  "$adb" -s "$serial" install -r "$test_apk"
  if ! run_test stack-candidate 'OK (1 test)' -e class "$stack_test"; then
    "$adb" -s "$serial" logcat -d -s 'GA-CloudStackFlow:I' 'GA-StackPictureDecode:I'
    exit 6
  fi
  stack_log
  python3 -B "$kit/make_fixtures.py" --verify-stack-flow candidate "$scratch/stack-flow.log"
  echo "STACK_FLOW_PLAYBACK_PASS (synthetic debug flow, not the owned A55)"
  exit 0
fi

if [[ $worker_load != off ]]; then
  for pair in 1 2 3 4 5; do
    if (( pair % 2 )); then order=(1 2); else order=(2 1); fi
    for workers in "${order[@]}"; do
      # Process-cold, not storage-cold. Alternate order against guest cache bias.
      "$adb" -s "$serial" shell am force-stop com.local.listentomusic
      if ! run_test "p$pair-w$workers" 'OK (1 test)' -e class "$probe#quickWorkerProbe" \
        -e gaWorkerPair "$pair" -e gaWorkerCount "$workers" -e gaWorkerLoad "$worker_load"; then
        "$adb" -s "$serial" logcat -d -s 'GA-CloudPictureBench:I' 'GA-StackPictureDecode:I'
        exit 6
      fi
    done
  done
  "$adb" -s "$serial" logcat -d -v raw -s 'GA-CloudPictureBench:I' | tr -d '\r' | tee "$scratch/workers.log"
  compare_options=(--compare-workers)
  if [[ $worker_load == hd-playback ]]; then compare_options+=(--hd); fi
  python3 -B "$kit/make_fixtures.py" "${compare_options[@]}" "$scratch/workers.log"
fi

if (( ${#route_cases[@]} )); then
  read_routes() {
    "$adb" -s "$serial" logcat -d -v raw -s 'GA-CloudRouteBench:I' | tr -d '\r' | tee "$scratch/routes.log"
  }
  if [[ $mode == decoder-companions ]]; then
    "$adb" -s "$serial" shell am force-stop com.local.listentomusic
    run_test seed 'OK (1 test)' -e class "$probe#prepareCompanionReference"
  fi
  for route_case in "${route_cases[@]}"; do
    trial_count=5
    if [[ $route_case == conflicting ]]; then trial_count=1; fi
    for ((pair=1; pair<=trial_count; pair++)); do
      if (( pair % 2 )); then order=(local platform); else order=(platform local); fi
      for route in "${order[@]}"; do
        "$adb" -s "$serial" shell am force-stop com.local.listentomusic
        if ! run_test "$route_case-$pair-$route" 'OK (1 test)' -e class "$probe#decoderRouteProbe" \
          -e gaRoutePair "$pair" -e gaDecoderRoute "$route" -e gaRouteCase "$route_case"; then
          "$adb" -s "$serial" logcat -d -s 'GA-CloudRouteBench:I' 'GA-CloudCleanup:I' 'GA-StackPictureDecode:I'
          exit 6
        fi
      done
      if (( pair == 1 )); then
        # Run both arms, then qualify the evidence before repeating.
        read_routes
        python3 -B "$kit/make_fixtures.py" --compare-routes 1 --route-case "$route_case" "$scratch/routes.log"
      fi
    done
    if (( trial_count > 1 )); then
      read_routes
      python3 -B "$kit/make_fixtures.py" --compare-routes "$trial_count" --route-case "$route_case" "$scratch/routes.log"
    fi
  done
fi

if [[ $mode == wider-reuse ]]; then
  wider_probe='com.local.listentomusic.playback.CloudWiderReuseProbeTest'
  "$adb" -s "$serial" shell am force-stop com.local.listentomusic
  if ! run_test wider-60 'OK (1 test)' -e class "$wider_probe#widerReuseHighCadence"; then
    "$adb" -s "$serial" logcat -d -s 'GA-CloudWide:I' 'GA-StackPictureDecode:I'
    exit 6
  fi
  for order in continuous reuse; do
    "$adb" -s "$serial" shell am force-stop com.local.listentomusic
    if ! run_test "wider-hd-$order" 'OK (1 test)' -e class "$wider_probe#widerReuseHd" -e gaWiderOrder "$order"; then
      "$adb" -s "$serial" logcat -d -s 'GA-CloudWide:I' 'GA-StackPictureDecode:I'
      exit 6
    fi
  done
  "$adb" -s "$serial" logcat -d -v raw -s 'GA-CloudWide:I'
  echo "WIDER_NATIVE_PARITY_PASS (synthetic fixtures, not an A55 or release gate)"
fi

if [[ $mode == wider-partial ]]; then
  wider_probe='com.local.listentomusic.playback.CloudWiderReuseProbeTest'
  for partial_case in wider60 hd; do
    "$adb" -s "$serial" shell am force-stop com.local.listentomusic
    if ! run_test "wider-partial-$partial_case" 'OK (1 test)' -e class "$wider_probe#widerAfterInterruptedQuick" \
      -e gaPartialCase "$partial_case"; then
      "$adb" -s "$serial" logcat -d -s 'GA-CloudWidePartial:I' 'GA-StackPictureDecode:I' 'GA-CloudCleanup:I'
      exit 6
    fi
  done
  "$adb" -s "$serial" logcat -d -v raw -s 'GA-CloudWidePartial:I' | tr -d '\r' | tee "$scratch/wider-partial.log"
  python3 -B "$kit/make_fixtures.py" --verify-wider-partial "$scratch/wider-partial.log"
  exit 0
fi

if [[ $mode == wider-playback ]]; then
  wider_probe='com.local.listentomusic.playback.CloudWiderReuseProbeTest'
  for pair in 1 2 3; do
    if (( pair % 2 )); then order=(continuous reuse); else order=(reuse continuous); fi
    for arm in "${order[@]}"; do
      "$adb" -s "$serial" shell am force-stop com.local.listentomusic
      if ! run_test "wider-play-$pair-$arm" 'OK (1 test)' -e class "$wider_probe#widerPlaybackTrial" \
        -e gaWiderPair "$pair" -e gaWiderArm "$arm"; then
        "$adb" -s "$serial" logcat -d -s 'GA-CloudWidePlay:I' 'GA-CloudCleanup:I' 'GA-StackPictureDecode:I'
        exit 6
      fi
    done
    if (( pair == 1 || pair == 3 )); then
      "$adb" -s "$serial" logcat -d -v raw -s 'GA-CloudWidePlay:I' | tr -d '\r' | tee "$scratch/wider-playback.log"
      python3 -B "$kit/make_fixtures.py" --compare-wider-playback "$pair" "$scratch/wider-playback.log"
    fi
  done
fi
