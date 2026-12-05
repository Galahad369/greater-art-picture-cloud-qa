package com.local.listentomusic.playback

import android.graphics.Canvas
import android.graphics.Color
import android.net.Uri
import android.os.Build
import android.os.Handler
import android.os.HandlerThread
import android.os.Process
import android.os.SystemClock
import android.util.Log
import android.view.FrameMetrics
import android.view.SurfaceView
import android.view.View
import android.view.Window
import android.widget.FrameLayout
import androidx.activity.ComponentActivity
import androidx.media3.common.MediaItem
import androidx.media3.common.PlaybackException
import androidx.media3.common.Player
import androidx.media3.common.util.UnstableApi
import androidx.media3.exoplayer.ExoPlayer
import androidx.media3.ui.AspectRatioFrameLayout
import androidx.media3.ui.PlayerView
import androidx.test.core.app.ActivityScenario
import androidx.test.platform.app.InstrumentationRegistry
import com.local.listentomusic.model.MediaFile
import com.local.listentomusic.model.MediaKind
import java.io.DataInputStream
import java.io.DataOutputStream
import java.io.File
import java.lang.reflect.InvocationTargetException
import java.nio.ByteBuffer
import java.security.MessageDigest
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.atomic.AtomicInteger
import kotlin.coroutines.Continuation
import kotlin.coroutines.intrinsics.suspendCoroutineUninterceptedOrReturn
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.async
import kotlinx.coroutines.awaitAll
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.delay
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.sync.Semaphore
import kotlinx.coroutines.sync.withPermit
import kotlinx.coroutines.withTimeout
import kotlinx.coroutines.withTimeoutOrNull
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test

/** Diagnostic overlay for the cloud runner only. This is not the owned A55 corpus. */
@androidx.annotation.OptIn(UnstableApi::class)
class CloudPictureProbeTest {
    private val instrumentation get() = InstrumentationRegistry.getInstrumentation()
    private val files = mutableListOf<File>()
    private val referenceSeed get() = File(instrumentation.targetContext.cacheDir, "ga-generated-companion-ref.v1")

    @Before fun requireSyntheticEmulator() {
        assertEquals("generated-only", InstrumentationRegistry.getArguments().getString("gaCloudPicture"))
        assertEquals("ranchu", Build.HARDWARE)
        assertEquals("x86_64", Build.SUPPORTED_ABIS.first())
        assertEquals(36, Build.VERSION.SDK_INT)
    }

    @After fun removeOnlyGeneratedCopies() {
        for (file in files) assertTrue("Remove test-owned copy", file.delete())
    }

    @Test fun quickFindsKnownOffsetAndRejectsUnrelated(): Unit = runBlocking {
        val reference = fixture("reference.mp4", 36_000)
        val delayed = fixture("shift-500ms.mp4", 36_500)
        val unrelated = fixture("unrelated.mp4", 36_000)
        val result = scan(reference, listOf(delayed, unrelated), StackPictureSearch.QUICK, "near-and-unrelated")
        assertEquals("Only the related clip may match", setOf(delayed.path), result.matches.keys)
        assertOffset(result, delayed, 500_000.0)
    }

    @Test fun widerFindsKnownOffsetOutsideQuick(): Unit = runBlocking {
        val reference = fixture("reference.mp4", 36_000)
        val delayed = fixture("shift-27s.mp4", 63_000)
        val quick = scan(reference, listOf(delayed), StackPictureSearch.QUICK, "far")
        assertTrue("Quick must not propose +27 s", quick.matches.isEmpty())
        val wide = scan(reference, listOf(delayed), StackPictureSearch.WIDE, "far")
        assertEquals(setOf(delayed.path), wide.matches.keys)
        assertOffset(wide, delayed, 27_000_000.0)
    }

    @Test fun quickWorkerProbe(): Unit = runBlocking {
        val args = InstrumentationRegistry.getArguments()
        val workers = requireNotNull(args.getString("gaWorkerCount")).toInt()
        val pair = requireNotNull(args.getString("gaWorkerPair")).toInt()
        val load = requireNotNull(args.getString("gaWorkerLoad"))
        require(workers in 1..2 && pair in 1..5)
        require(load == "idle" || load == "hd-playback")
        val playback = if (load == "hd-playback") PlaybackProbe(fixture("hd/playback.mp4", 72_000)) else null
        try {
            benchmarkWorkers(pair, workers, load, playback)
        } finally {
            playback?.close()
        }
    }

    @Test fun prepareCompanionReference(): Unit = runBlocking {
        val reference = fixture("hd/reference.mp4", 72_000)
        val start = SystemClock.elapsedRealtime()
        val read = withTimeout(45_000L) {
            StackPictureAlign(instrumentation.targetContext)
                .readSamples(reference, StackPictureSearch.QUICK, allowLocalAvc = false)
        }
        val elapsed = SystemClock.elapsedRealtime() - start
        val samples = (read as? StackPictureReadResult.Ready)?.samples ?: error("Could not read the reference: $read")
        check(samples.windows.size == 3 && samples.frames.size == 576 && samples.fallbackWindows.isEmpty())
        val digest = fingerprint(samples, includeCodecs = false)
        check(referenceSeed.createNewFile()) { "Do not reuse an old reference seed" }
        DataOutputStream(referenceSeed.outputStream().buffered()).use { output ->
            output.writeUTF(digest)
            for (window in samples.windows) {
                output.writeLong(window.startUs)
                output.writeLong(window.endUs)
            }
            for (frame in samples.frames) {
                output.writeLong(frame.timeUs)
                output.writeLong(frame.edges)
                for (pixel in frame.pixels) output.writeFloat(pixel)
            }
        }
        Log.i("GA-CloudRouteBench", "seed pid=${Process.myPid()} referenceMs=$elapsed frames=576 " +
            "codec=${samples.decoderNames.single()} evidence=$digest")
    }

    @Test fun decoderRouteProbe(): Unit = runBlocking {
        val args = InstrumentationRegistry.getArguments()
        val route = requireNotNull(args.getString("gaDecoderRoute"))
        val pair = requireNotNull(args.getString("gaRoutePair")).toInt()
        val case = requireNotNull(args.getString("gaRouteCase"))
        require((route == "local" || route == "platform") && pair in 1..5)
        val input = when (case) {
            "reference" -> fixture("hd/reference.mp4", 72_000)
            "matched" -> fixture("hd/shift-500ms.mp4", 72_500)
            "conflicting" -> fixture("hd/edited-offsets.mp4", 72_000)
            else -> error("Unknown synthetic case")
        }
        val engine = StackPictureAlign(instrumentation.targetContext)
        // Load identical reference evidence from the separate seed process.
        // No analysis decoder is open in either trial before the clock starts.
        val prepareStart = SystemClock.elapsedRealtime()
        val prepared = if (case == "reference") null else withTimeout(45_000L) {
            val samples = DataInputStream(referenceSeed.inputStream().buffered()).use { seed ->
                val digest = seed.readUTF()
                val windows = List(3) { StackPictureWindow(seed.readLong(), seed.readLong()) }
                val frames = List(576) {
                    val pts = seed.readLong()
                    val edges = seed.readLong()
                    StackPictureFrame(pts, FloatArray(STACK_PICTURE_GRID * STACK_PICTURE_GRID) { seed.readFloat() }, edges)
                }
                check(seed.read() == -1)
                StackPictureSamples(windows, frames, emptySet(), emptySet()).also {
                    check(fingerprint(it, includeCodecs = false) == digest) { "Reference seed changed" }
                }
            }
            val context = currentCoroutineContext()
            samples to requireNotNull(prepareStackPictureReference(samples.frames) { context.ensureActive() })
        }
        val referenceMs = if (prepared == null) 0L else SystemClock.elapsedRealtime() - prepareStart
        val referenceEvidence = prepared?.first?.let { fingerprint(it, includeCodecs = false) } ?: "-"
        val playback = PlaybackProbe(fixture("hd/playback.mp4", 72_000))
        val outcome = try {
            playback.start()
            delay(500)
            val idleStart = playback.snapshot()
            delay(2_000)
            val idleEnd = playback.snapshot()
            Log.i("GA-CloudRouteBench", "begin pair=$pair route=$route case=$case")
            val start = SystemClock.elapsedRealtime()
            var scoreMs = 0L
            var offsetUs: Double? = null
            val read = withTimeoutOrNull(45_000L) {
                val result = engine.readSamples(input, StackPictureSearch.QUICK, prepared?.first?.windows,
                    allowLocalAvc = route == "local")
                if (prepared != null && result is StackPictureReadResult.Ready) {
                    val scoring = SystemClock.elapsedRealtime()
                    val context = currentCoroutineContext()
                    offsetUs = estimateStackPictureOffset(prepared.second, result.samples.frames, StackPictureSearch.QUICK) {
                        context.ensureActive()
                    }?.takeIf { it.confident }?.offsetUs
                    scoreMs = SystemClock.elapsedRealtime() - scoring
                }
                result
            }
            val elapsed = SystemClock.elapsedRealtime() - start
            val after = playback.snapshot()
            val samples = (read as? StackPictureReadResult.Ready)?.samples
            val separate = samples?.windows?.zipWithNext()?.all { (a, b) -> a.endUs < b.startUs } == true
            val codecs = samples?.decoderNames?.sorted()?.joinToString(",") ?: "-"
            val evidence = samples?.let { fingerprint(it, includeCodecs = false) } ?: "-"
            // Report a timeout for the comparator to reject, not as a match
            // or reason to skip the other arm of the first pair.
            Log.i("GA-CloudRouteBench", "measured pair=$pair route=$route case=$case analysisMs=$elapsed")
            "pair=$pair route=$route case=$case pid=${Process.myPid()} analysisMs=$elapsed timeout=${read == null} " +
                    "referenceMs=$referenceMs scoreMs=$scoreMs offsetUs=$offsetUs referenceEvidence=$referenceEvidence " +
                    "failure=${(read as? StackPictureReadResult.Failed)?.reason ?: "-"} " +
                    "codec=$codecs fallbacks=${samples?.fallbackWindows?.size ?: -1} " +
                    "windows=${samples?.windows?.size ?: 0} separate=$separate " +
                    "retained=${samples?.frames?.size ?: 0} evidence=$evidence " +
                    idleEnd.reportSince(idleStart, "idle") + " " + after.reportSince(idleEnd, "scan")
        } finally {
            playback.close()
        }
        // A measurement followed by a teardown hang is not a completed trial.
        Log.i("GA-CloudRouteBench", outcome)
    }

    private suspend fun benchmarkWorkers(pair: Int, workers: Int, load: String, playback: PlaybackProbe?) {
        val hd = playback != null
        val prefix = if (hd) "hd/" else ""
        val duration = if (hd) 72_000L else 36_000L
        val reference = fixture("${prefix}reference.mp4", duration)
        val targets = listOf(
            fixture("${prefix}shift-500ms.mp4", duration + 500) to 500_000.0,
            fixture("${prefix}shift-250ms.mp4", duration + 250) to 250_000.0,
            fixture("${prefix}unrelated.mp4", duration) to null,
            fixture("${prefix}shift-1000ms.mp4", duration + 1_000) to 1_000_000.0,
            fixture("${prefix}shift-1500ms.mp4", duration + 1_500) to 1_500_000.0,
        )
        val engine = StackPictureAlign(instrumentation.targetContext)
        // Both arms call the same decoder directly. This isolates the worker
        // count from the app's shared offline mutex without changing app code.
        val decoder = StackPictureAlign::class.java.getDeclaredMethod(
            "decode", MediaFile::class.java, StackPictureSearch::class.java,
            List::class.java, Boolean::class.javaPrimitiveType!!, Continuation::class.java,
        ).apply { isAccessible = true }
        suspend fun decode(file: MediaFile, referenceWindows: List<StackPictureWindow>?): StackPictureSamples =
            suspendCoroutineUninterceptedOrReturn { continuation ->
                try {
                    decoder.invoke(engine, file, StackPictureSearch.QUICK, referenceWindows, true, continuation)
                } catch (failure: InvocationTargetException) {
                    throw failure.targetException
                }
            }

        val permits = Semaphore(workers)
        val active = AtomicInteger()
        val peak = AtomicInteger()
        val idleStart = if (playback != null) {
            playback.start()
            delay(500)
            playback.snapshot()
        } else null
        val idleEnd = if (playback != null) {
            delay(2_000)
            playback.snapshot()
        } else null
        Log.i("GA-CloudPictureBench", "begin pair=$pair workers=$workers load=$load")
        withTimeout(45_000L) {
            val analysisContext = currentCoroutineContext()
            val start = SystemClock.elapsedRealtime()
            val primary = decode(reference, null)
            val referenceEnd = SystemClock.elapsedRealtime()
            val anchors = requireNotNull(prepareStackPictureReference(primary.frames) { analysisContext.ensureActive() })
            val startCompanions = SystemClock.elapsedRealtime()
            val results = coroutineScope {
                targets.map { (file, _) ->
                    async(Dispatchers.IO) {
                        permits.withPermit {
                            val count = active.incrementAndGet()
                            peak.accumulateAndGet(count) { a, b -> maxOf(a, b) }
                            try {
                                decode(file, primary.windows)
                            } finally {
                                active.decrementAndGet()
                            }
                        }
                    }
                }.awaitAll()
            }
            val companionsEnd = SystemClock.elapsedRealtime()
            val offsets = results.map {
                estimateStackPictureOffset(anchors, it.frames, StackPictureSearch.QUICK) {
                    analysisContext.ensureActive()
                }?.offsetUs
            }
            val elapsed = SystemClock.elapsedRealtime() - start
            val playbackEvidence = if (playback != null) {
                val after = playback.snapshot()
                val idle = requireNotNull(idleEnd)
                " " + idle.reportSince(requireNotNull(idleStart), "idle") + " " + after.reportSince(idle, "scan")
            } else ""
            assertEquals("Both configured worker counts must actually be exercised", workers, peak.get())
            for ((index, target) in targets.withIndex()) {
                val expected = target.second
                if (expected == null) assertEquals("Unrelated control", null, offsets[index])
                else assertEquals("Known offset for ${target.first.name}", expected, requireNotNull(offsets[index]), 2_000.0)
            }
            val evidence = listOf(primary) + results
            if (hd) assertTrue("Every clip must use three disjoint windows", evidence.all {
                it.windows.size == 3 && it.windows.zipWithNext().all { (a, b) -> a.endUs < b.startUs }
            })
            val frames = evidence.joinToString(",") { it.frames.size.toString() }
            val hashes = evidence.joinToString(",") { fingerprint(it) }
            val found = offsets.joinToString(",") { it?.toString() ?: "null" }
            Log.i("GA-CloudPictureBench", "pair=$pair workers=$workers pid=${Process.myPid()} peak=${peak.get()} " +
                "load=$load analysisMs=$elapsed referenceMs=${referenceEnd - start} " +
                "companionMs=${companionsEnd - startCompanions} retained=$frames offsetsUs=$found hashes=$hashes" +
                playbackEvidence)
        }
    }

    /** A separate native video and moving widget, not the actual Stack UI. */
    internal class PlaybackProbe(private val file: MediaFile) {
        private val observer = HandlerThread("ga-frame-observer").apply { start() }
        @Volatile private var drawMarker = true
        private val firstFrame = CompletableDeferred<Unit>()
        private val metricsLock = Any()
        private var ui = 0
        private var lateUi = 0
        private var missingUi = 0
        private val releaseGaps = AtomicInteger()
        private var lastReleaseNs = 0L // video renderer thread only
        private var buffering = 0 // main thread only
        private var view: PlayerView? = null
        private var player: ExoPlayer? = null
        private var host: ActivityScenario<ComponentActivity>? = null
        private val frameListener = Window.OnFrameMetricsAvailableListener { _, frame, missing ->
            val deadline = frame.getMetric(FrameMetrics.DEADLINE)
            val total = frame.getMetric(FrameMetrics.TOTAL_DURATION)
            synchronized(metricsLock) {
                missingUi += missing
                if (deadline > 0 && total >= 0 && frame.getMetric(FrameMetrics.FIRST_DRAW_FRAME) == 0L) {
                    ui++
                    if (total >= deadline) lateUi++
                }
            }
        }

        suspend fun start() {
            val scenario = ActivityScenario.launch(ComponentActivity::class.java)
            host = scenario
            scenario.onActivity { activity ->
                val video = PlayerView(activity).also { view = it }
                video.useController = false
                video.resizeMode = AspectRatioFrameLayout.RESIZE_MODE_FIT
                check(video.videoSurfaceView is SurfaceView) { "Expected native video surface" }
                val marker = object : View(activity) {
                    override fun onDraw(canvas: Canvas) {
                        canvas.drawColor(if (SystemClock.uptimeMillis() % 1_000 < 500) Color.CYAN else Color.MAGENTA)
                        if (drawMarker) postInvalidateOnAnimation()
                    }
                }
                activity.window.addOnFrameMetricsAvailableListener(frameListener, Handler(observer.looper))
                activity.setContentView(FrameLayout(activity).apply {
                    addView(video, FrameLayout.LayoutParams(-1, -1))
                    addView(marker, FrameLayout.LayoutParams(48, 48))
                })
                val exo = ExoPlayer.Builder(activity).build().also { player = it }
                video.player = exo
                exo.addListener(object : Player.Listener {
                    override fun onRenderedFirstFrame() { firstFrame.complete(Unit) }
                    override fun onPlayerError(error: PlaybackException) { firstFrame.completeExceptionally(error) }
                    override fun onPlaybackStateChanged(state: Int) {
                        if (state == Player.STATE_BUFFERING) buffering++
                    }
                })
                exo.setVideoFrameMetadataListener { _, _, _, _ ->
                    val now = System.nanoTime()
                    if (lastReleaseNs != 0L && now - lastReleaseNs > 250_000_000L) releaseGaps.incrementAndGet()
                    lastReleaseNs = now
                }
                exo.setMediaItem(MediaItem.fromUri(Uri.fromFile(File(file.path))))
                exo.prepare()
                exo.play()
            }
            withTimeout(15_000L) { firstFrame.await() }
        }

        fun snapshot(): Counts {
            var result: Counts? = null
            requireNotNull(host).onActivity {
                val exo = requireNotNull(player)
                check(exo.isPlaying && exo.playerError == null) {
                    "Playback stopped during the measurement: state=${exo.playbackState} " +
                        "positionMs=${exo.currentPosition} durationMs=${exo.duration} " +
                        "playWhenReady=${exo.playWhenReady} suppression=${exo.playbackSuppressionReason} " +
                        "error=${exo.playerError?.errorCodeName}"
                }
                val format = requireNotNull(exo.videoFormat)
                check(format.width == 1920 && format.height == 1080) { "Playback changed the source video size" }
                val decoder = requireNotNull(exo.videoDecoderCounters)
                decoder.ensureUpdated()
                result = synchronized(metricsLock) {
                    Counts(SystemClock.elapsedRealtime(), exo.currentPosition, decoder.renderedOutputBufferCount,
                        decoder.droppedBufferCount, ui, lateUi, missingUi, buffering, releaseGaps.get())
                }
            }
            return requireNotNull(result)
        }

        fun close() {
            // Stop the synthetic invalidation before waiting for main-thread
            // teardown. Run this only after the last measurement.
            drawMarker = false
            Log.i("GA-CloudCleanup", "teardown requested")
            try {
                host?.use { scenario ->
                    scenario.onActivity { activity ->
                        Log.i("GA-CloudCleanup", "detach surface and release player")
                        activity.window.removeOnFrameMetricsAvailableListener(frameListener)
                        view?.player = null
                        player?.release()
                        Log.i("GA-CloudCleanup", "player released")
                    }
                    Log.i("GA-CloudCleanup", "close test activity")
                }
                Log.i("GA-CloudCleanup", "teardown finished")
            } finally {
                observer.quitSafely()
            }
        }
    }

    internal data class Counts(val ms: Long, val position: Long, val rendered: Int, val dropped: Int,
        val ui: Int, val missed: Int, val missing: Int, val bufs: Int, val gaps: Int) {
        fun reportSince(before: Counts, prefix: String) =
            "${prefix}Ms=${ms - before.ms} ${prefix}Position=${position - before.position} " +
                "${prefix}Rendered=${rendered - before.rendered} ${prefix}Dropped=${dropped - before.dropped} " +
                "${prefix}Ui=${ui - before.ui} ${prefix}Missed=${missed - before.missed} " +
                "${prefix}Missing=${missing - before.missing} ${prefix}Buffer=${bufs - before.bufs} " +
                "${prefix}Gaps=${gaps - before.gaps}"
    }

    private fun fingerprint(samples: StackPictureSamples, includeCodecs: Boolean = true): String {
        val hash = MessageDigest.getInstance("SHA-256")
        val codecEvidence = if (includeCodecs) "${samples.decoderNames.sorted()}${samples.fallbackWindows.sorted()}" else ""
        hash.update((samples.windows.toString() + codecEvidence).toByteArray(Charsets.UTF_8))
        val bytes = ByteBuffer.allocate(16 + STACK_PICTURE_GRID * STACK_PICTURE_GRID * 4)
        for (frame in samples.frames) {
            bytes.clear()
            bytes.putLong(frame.timeUs).putLong(frame.edges)
            frame.pixels.forEach { bytes.putFloat(it) }
            hash.update(bytes.array())
        }
        return hash.digest().joinToString("") { "%02x".format(it.toInt() and 255) }
    }

    private fun fixture(name: String, durationMs: Long): MediaFile {
        val file = File.createTempFile("ga-cloud-picture-", ".mp4", instrumentation.targetContext.cacheDir)
        files += file
        instrumentation.context.assets.open("ga-cloud-picture/$name").use { input ->
            file.outputStream().use { output -> input.copyTo(output) }
        }
        return MediaFile(file.path, name, durationMs, file.length(), file.lastModified(), MediaKind.VIDEO)
    }

    private suspend fun scan(
        reference: MediaFile,
        companions: List<MediaFile>,
        search: StackPictureSearch,
        case: String,
    ): StackPictureAlign.Result {
        val progress = mutableListOf<Int>()
        val start = SystemClock.elapsedRealtime()
        val result = StackPictureAlign(instrumentation.targetContext)
            .estimateAll(reference, companions, search, progress::add)
        val elapsed = SystemClock.elapsedRealtime() - start
        assertFalse("Quick timeout is not a rejection", result.quickTimedOut)
        assertTrue("No fixture may fail to decode: ${result.failures.values}", result.failures.isEmpty())
        assertEquals((0..companions.size).toList(), progress)
        Log.i("GA-CloudPicture", "case=$case search=$search analysisMs=$elapsed offsetsUs=" +
            companions.map { result.matches[it.path]?.offsetUs })
        return result
    }

    private fun assertOffset(result: StackPictureAlign.Result, fixture: MediaFile, expectedUs: Double) {
        val match = result.matches[fixture.path]
        assertNotNull("Known related clip must match: ${fixture.name}", match)
        assertEquals(expectedUs, requireNotNull(match).offsetUs, 2_000.0)
    }
}

// GA_CLOUD_WIDER_ONLY
/** Runs only with the raw-frame hooks in the disposable GitHub checkout. */
class CloudWiderReuseProbeTest {
    private val instrumentation get() = InstrumentationRegistry.getInstrumentation()
    private val files = mutableListOf<File>()
    private val engine get() = StackPictureAlign(instrumentation.targetContext)

    @Before fun requireSyntheticEmulator() {
        assertEquals("generated-only", InstrumentationRegistry.getArguments().getString("gaCloudPicture"))
        assertEquals("ranchu", Build.HARDWARE)
        assertEquals("x86_64", Build.SUPPORTED_ABIS.first())
        assertEquals(36, Build.VERSION.SDK_INT)
    }

    @After fun removeOnlyGeneratedCopies() {
        for (file in files) assertTrue("Remove test-owned copy", file.delete())
    }

    @Test fun widerReuseHighCadence(): Unit = runBlocking {
        val reference = fixture("wider60/reference.mp4", 36_100)
        val companion = fixture("wider60/shift-27s.mp4", 63_100)
        val (seed, copySeed) = withTimeout(45_000L) {
            val primary = read(reference, StackPictureSearch.QUICK)
            primary to read(companion, StackPictureSearch.QUICK, primary.samples.windows)
        }
        val full = read(reference, StackPictureSearch.WIDE)
        val copy = read(companion, StackPictureSearch.WIDE)
        val reused = fillGaps(reference, seed)
        val copyReused = fillGaps(companion, copySeed)
        qualify("60fps-reference", full, reused, seed)
        qualify("60fps-delayed", copy, copyReused, copySeed)
        val fullTimes = full.samples.frames.map { it.timeUs }.toHashSet()
        val wrong = seed.samples.frames.count { it.timeUs !in fullTimes }
        assertTrue("Copying the Quick sampler's output should fail this control", wrong > 0)
        val baseline = offset(full.samples.frames, copy.samples.frames)
        val candidate = offset(reused.frames, copyReused.frames)
        assertEquals(27_000_000.0, baseline, 2_000.0)
        assertEquals("Keep the complete Wider result", baseline, candidate, 0.0)
        Log.i("GA-CloudWide", "WIDER_OFF_PHASE_PASS notInWide=$wrong baselineUs=$baseline reusedUs=$candidate")
    }

    @Test fun widerReuseHd(): Unit = runBlocking {
        val order = requireNotNull(InstrumentationRegistry.getArguments().getString("gaWiderOrder"))
        check(order == "continuous" || order == "reuse")
        val file = fixture("hd/reference.mp4", 72_000)
        val seed = withTimeout(45_000L) { read(file, StackPictureSearch.QUICK, local = true) }
        assertEquals("Exercise the existing local Quick route", "c2.android.avc.decoder", seed.samples.decoderNames.single())
        val full: Read
        val reused: Retry
        if (order == "continuous") {
            full = read(file, StackPictureSearch.WIDE)
            reused = fillGaps(file, seed)
        } else {
            reused = fillGaps(file, seed)
            full = read(file, StackPictureSearch.WIDE)
        }
        assertEquals("Use the same existing platform route for both Wider arms",
            full.samples.decoderNames, reused.gaps.samples.decoderNames)
        assertEquals(1728, full.samples.frames.size)
        qualify("hd-$order-first", full, reused, seed)
    }

    @Test fun widerAfterInterruptedQuick(): Unit = runBlocking {
        val case = requireNotNull(InstrumentationRegistry.getArguments().getString("gaPartialCase"))
        require(case == "wider60" || case == "hd")
        val hd = case == "hd"
        val reference = fixture("$case/reference.mp4", if (hd) 72_000 else 36_100)
        val companion = if (hd) fixture("hd/shift-500ms.mp4", 72_500) else fixture("wider60/shift-27s.mp4", 63_100)
        val seedStart = SystemClock.elapsedRealtime()
        val (primarySeed, interrupted) = withTimeout(45_000L) {
            val primary = read(reference, StackPictureSearch.QUICK, local = hd)
            primary to interruptQuick(companion, primary.samples.windows, local = hd)
        }
        val seedMs = SystemClock.elapsedRealtime() - seedStart
        val (completed, cut) = interrupted
        assertEquals(1, completed.size)
        assertEquals(8, cut.frames.size)
        assertTrue(!cut.complete && cut.window.startUs > completed.single().window.endUs)
        try {
            fillGaps(companion, completed + cut)
            error("The reuse guard admitted an interrupted window")
        } catch (failure: IllegalArgumentException) {
            assertEquals("Only completed windows can be reused", failure.message)
        }

        val playback = if (hd) CloudPictureProbeTest.PlaybackProbe(fixture("hd/wider-partial-playback.mp4", 288_000)) else null
        val receipt = try {
            playback?.start()
            val before = playback?.snapshot()
            val fullStart = SystemClock.elapsedRealtime()
            val full = read(reference, StackPictureSearch.WIDE)
            val copy = read(companion, StackPictureSearch.WIDE)
            val baseline = offset(full.samples.frames, copy.samples.frames)
            val fullMs = SystemClock.elapsedRealtime() - fullStart
            val between = playback?.snapshot()
            val retryStart = SystemClock.elapsedRealtime()
            val reused = fillGaps(reference, primarySeed)
            val copyReused = fillGaps(companion, completed)
            val candidate = offset(reused.frames, copyReused.frames)
            val retryMs = SystemClock.elapsedRealtime() - retryStart
            val after = playback?.snapshot()

            assertEquals("Keep the expected match in the full search", if (hd) 500_000.0 else 27_000_000.0, baseline, 2_000.0)
            assertEquals("Keep the continuous Wider offset", baseline, candidate, 0.0)
            val fullRaw = listOf(full, copy).map { rawFingerprint(it.trace.blocks) }
            val joinedRaw = listOf(reused, copyReused).map { rawFingerprint(it.blocks) }
            val fullScored = listOf(full, copy).map { selectedFingerprint(it.samples.frames) }
            val joinedScored = listOf(reused, copyReused).map { selectedFingerprint(it.frames) }
            assertEquals("Keep native PTS and luma over every gap", fullRaw, joinedRaw)
            assertEquals("Sample the rejoined timeline continuously", fullScored, joinedScored)
            assertTrue("Decode the whole interrupted window on retry", copyReused.gaps.trace.blocks.any {
                it.window.startUs <= cut.window.startUs && it.window.endUs >= cut.window.endUs
            })
            assertTrue("Read fewer packets on the retry for both tracks",
                reused.gaps.packets < full.packets && copyReused.gaps.packets < copy.packets)
            assertEquals(full.samples.decoderNames, reused.gaps.samples.decoderNames)
            assertEquals(copy.samples.decoderNames, copyReused.gaps.samples.decoderNames)

            "WIDER_PARTIAL_RECEIPT case=$case pid=${Process.myPid()} completed=${completed.size} interruptedFrames=${cut.frames.size} " +
                "rejectedPartial=true interruptionReDecoded=true seedMs=$seedMs baselineUs=$baseline retryUs=$candidate " +
                "fullMs=$fullMs retryMs=$retryMs fullPackets=${full.packets},${copy.packets} " +
                "retryPackets=${reused.gaps.packets},${copyReused.gaps.packets} " +
                "rawCount=${fullRaw.joinToString(",") { it.first.toString() }} " +
                "fullRaw=${fullRaw.joinToString(",") { it.second }} retryRaw=${joinedRaw.joinToString(",") { it.second }} " +
                "fullScored=${fullScored.joinToString(",")} retryScored=${joinedScored.joinToString(",")}" +
                if (before != null && between != null && after != null)
                    " " + between.reportSince(before, "full") + " " + after.reportSince(between, "retry") else ""
        } finally {
            playback?.close()
        }
        Log.i("GA-CloudWidePartial", receipt)
    }

    private suspend fun interruptQuick(
        file: MediaFile,
        reference: List<StackPictureWindow>,
        local: Boolean,
    ): Pair<List<CloudRawPictureAttempt>, CloudRawPictureAttempt> = coroutineScope {
        val forced = CancellationException("Synthetic Quick stopped inside the second window")
        lateinit var trace: CloudRawPictureRead
        var cut: CloudRawPictureAttempt? = null
        val scan = async {
            val job = requireNotNull(currentCoroutineContext()[Job])
            trace = CloudRawPictureRead(onFrame = { attempt ->
                if (trace.blocks.size == 1 && attempt.frames.size == 8) {
                    cut = attempt
                    job.cancel(forced)
                    job.ensureActive()
                }
            })
            engine.readSamples(file, StackPictureSearch.QUICK, reference, allowLocalAvc = local, cloudRaw = trace)
        }
        try {
            scan.await()
            error("Quick finished without the requested interruption")
        } catch (cancel: CancellationException) {
            currentCoroutineContext().ensureActive()
            check(cancel.message == forced.message && cut != null) { "Unexpected Quick cancellation" }
            scan.join()
        }
        trace.blocks.toList() to requireNotNull(cut)
    }

    @Test fun widerPlaybackTrial(): Unit = runBlocking {
        val args = InstrumentationRegistry.getArguments()
        val pair = requireNotNull(args.getString("gaWiderPair")).toInt()
        val arm = requireNotNull(args.getString("gaWiderArm"))
        require(pair in 1..3 && (arm == "continuous" || arm == "reuse"))
        val reference = fixture("hd/reference.mp4", 72_000)
        val companion = fixture("hd/shift-500ms.mp4", 72_500)
        val beginSeed = SystemClock.elapsedRealtime()
        // Both arms start with the same two complete Quick reads. Do not
        // count preparation as part of a retry or run it while measuring.
        val (seed, copySeed) = withTimeout(45_000L) {
            val first = read(reference, StackPictureSearch.QUICK, local = true)
            first to read(companion, StackPictureSearch.QUICK, first.samples.windows, local = true)
        }
        val seedMs = SystemClock.elapsedRealtime() - beginSeed
        check(seed.samples.decoderNames.single() == "c2.android.avc.decoder")
        check(copySeed.samples.decoderNames == seed.samples.decoderNames)
        val seedHash = listOf(seed, copySeed).joinToString(",") { rawFingerprint(it.trace.blocks).second }
        val playback = CloudPictureProbeTest.PlaybackProbe(fixture("hd/playback.mp4", 72_000))
        val receipt = try {
            playback.start()
            delay(500)
            val idleStart = playback.snapshot()
            delay(2_000)
            val scanStart = playback.snapshot()
            Log.i("GA-CloudWidePlay", "begin pair=$pair arm=$arm")
            val started = SystemClock.elapsedRealtime()
            val primary = scanForPlayback(reference, seed, arm == "reuse")
            val copy = scanForPlayback(companion, copySeed, arm == "reuse")
            val offsetUs = offset(primary.frames, copy.frames)
            val elapsed = SystemClock.elapsedRealtime() - started
            val after = playback.snapshot()
            check(primary.codec == copy.codec)
            val (refCount, refHash) = rawFingerprint(primary.blocks)
            val (copyCount, copyHash) = rawFingerprint(copy.blocks)
            "pair=$pair arm=$arm pid=${Process.myPid()} analysisMs=$elapsed seedMs=$seedMs " +
                "packets=${primary.packets},${copy.packets} rawCounts=$refCount,$copyCount " +
                "selected=${primary.frames.size},${copy.frames.size} offsetUs=$offsetUs " +
                "seed=$seedHash seedCodec=${seed.samples.decoderNames.single()} codec=${primary.codec} " +
                "raw=$refHash,$copyHash scored=${selectedFingerprint(primary.frames)},${selectedFingerprint(copy.frames)} " +
                scanStart.reportSince(idleStart, "idle") + " " + after.reportSince(scanStart, "scan")
        } finally {
            playback.close()
        }
        Log.i("GA-CloudWidePlay", receipt)
    }

    private data class WidePlaybackScan(
        val frames: List<StackPictureFrame>,
        val blocks: List<CloudRawPictureAttempt>,
        val packets: Int,
        val codec: String,
    )

    private suspend fun scanForPlayback(file: MediaFile, seed: Read, reuse: Boolean): WidePlaybackScan {
        if (reuse) {
            val scan = fillGaps(file, seed)
            return WidePlaybackScan(scan.frames, scan.blocks, scan.gaps.packets, scan.gaps.samples.decoderNames.single())
        }
        val scan = read(file, StackPictureSearch.WIDE)
        return WidePlaybackScan(scan.samples.frames, scan.trace.blocks, scan.packets, scan.samples.decoderNames.single())
    }

    private data class Read(val samples: StackPictureSamples, val trace: CloudRawPictureRead, val ms: Long) {
        val packets get() = trace.blocks.sumOf { it.packets }
    }

    private data class Retry(
        val gaps: Read,
        val blocks: List<CloudRawPictureAttempt>,
        val frames: List<StackPictureFrame>,
        val ms: Long,
    )

    private suspend fun read(
        file: MediaFile,
        search: StackPictureSearch,
        ref: List<StackPictureWindow>? = null,
        local: Boolean = false,
        trace: CloudRawPictureRead = CloudRawPictureRead(),
    ): Read {
        val started = SystemClock.elapsedRealtime()
        val result = engine.readSamples(file, search, ref, allowLocalAvc = local, cloudRaw = trace)
        val ms = SystemClock.elapsedRealtime() - started
        val ready = (result as? StackPictureReadResult.Ready)?.samples ?: error("Incomplete raw read: $result")
        check(ready.fallbackWindows.isEmpty()) { "Do not count codec fallback as a compared trial" }
        assertEquals(ready.windows, trace.blocks.map { it.window })
        assertTrue("Trace actual decoded pictures", trace.blocks.all { it.frames.isNotEmpty() && it.packets > 0 })
        return Read(ready, trace, ms)
    }

    private suspend fun fillGaps(file: MediaFile, seed: Read): Retry {
        check(seed.samples.windows.size == 3)
        return fillGaps(file, seed.trace.blocks)
    }

    private suspend fun fillGaps(file: MediaFile, saved: List<CloudRawPictureAttempt>): Retry {
        val started = SystemClock.elapsedRealtime()
        val end = file.durationMs * 1000L
        val windows = CloudNativeWider.gaps(saved, end)
        val gaps = read(file, StackPictureSearch.WIDE, trace = CloudRawPictureRead(windows, rawOnly = true))
        check(gaps.samples.frames.isEmpty()) { "The retry must not sample each gap separately" }
        val blocks = (saved + gaps.trace.blocks).sortedBy { it.window.startUs }
        val frames = CloudNativeWider.stitch(blocks, end)
        return Retry(gaps, blocks, frames, SystemClock.elapsedRealtime() - started)
    }

    private fun qualify(label: String, full: Read, reused: Retry, seed: Read) {
        val (rawCount, raw) = rawFingerprint(full.trace.blocks)
        val (reusedCount, reusedRaw) = rawFingerprint(reused.blocks)
        val selected = selectedFingerprint(full.samples.frames)
        val reusedSelected = selectedFingerprint(reused.frames)
        Log.i("GA-CloudWide", "case=$label pid=${Process.myPid()} fullMs=${full.ms} reuseMs=${reused.ms} " +
            "quickMs=${seed.ms} fullPackets=${full.packets} gapPackets=${reused.gaps.packets} " +
            "quickPackets=${seed.packets} fullRaw=$rawCount reusedRaw=$reusedCount selected=${full.samples.frames.size} " +
            "seedCodec=${seed.samples.decoderNames.single()} wideCodec=${full.samples.decoderNames.single()} " +
            "gapCodec=${reused.gaps.samples.decoderNames.single()} raw=$raw rejoinedRaw=$reusedRaw " +
            "scored=$selected rejoinedScored=$reusedSelected")
        assertEquals(rawCount, reusedCount)
        assertEquals("Raw presentation timestamps and luma bytes must match", raw, reusedRaw)
        assertEquals("Selected and normalized frames must match after every seam", selected, reusedSelected)
        assertTrue("Wider retry must actually feed fewer packets", reused.gaps.packets < full.packets)
    }

    private fun rawFingerprint(blocks: List<CloudRawPictureAttempt>) = CloudNativeWider.rawFingerprint(blocks)
    private fun selectedFingerprint(frames: List<StackPictureFrame>) = CloudNativeWider.selectedFingerprint(frames)

    private suspend fun offset(primary: List<StackPictureFrame>, companion: List<StackPictureFrame>): Double {
        val context = currentCoroutineContext()
        val result = estimateStackPictureOffset(primary, companion, StackPictureSearch.WIDE) { context.ensureActive() }
        check(result != null && result.confident) { "Wider lost the known far match" }
        return result.offsetUs
    }

    private fun fixture(name: String, durationMs: Long): MediaFile {
        val file = File.createTempFile("ga-cloud-wider-", ".mp4", instrumentation.targetContext.cacheDir)
        files += file
        instrumentation.context.assets.open("ga-cloud-picture/$name").use { input ->
            file.outputStream().use { output -> input.copyTo(output) }
        }
        return MediaFile(file.path, name, durationMs, file.length(), file.lastModified(), MediaKind.VIDEO)
    }
}

internal object CloudNativeWider {
    fun gaps(saved: List<CloudRawPictureAttempt>, end: Long): List<StackPictureWindow> {
        require(saved.isNotEmpty() && saved.all { it.complete }) { "Only completed windows can be reused" }
        var start = 0L
        return buildList {
            for (block in saved) {
                val window = block.window
                check(start < window.startUs && window.startUs < window.endUs && window.endUs < end)
                add(StackPictureWindow(start, window.startUs))
                start = window.endUs
            }
            add(StackPictureWindow(start, end))
        }
    }

    suspend fun stitch(blocks: List<CloudRawPictureAttempt>, end: Long): List<StackPictureFrame> {
        val frames = ArrayList<StackPictureFrame>()
        val context = currentCoroutineContext()
        val sampler = StackPictureNearestSampler(30, end) { timeUs, pixels ->
            stackPictureFrame(timeUs, pixels)?.let(frames::add)
        }
        val pixels = FloatArray(STACK_PICTURE_GRID * STACK_PICTURE_GRID)
        var boundary = 0L
        var previous = -1L
        for (block in blocks) {
            check(block.complete && block.window.startUs == boundary)
            boundary = block.window.endUs
            for (frame in block.frames) {
                context.ensureActive()
                check(frame.timeUs in block.window.startUs until boundary && frame.timeUs > previous)
                previous = frame.timeUs
                for (index in pixels.indices) pixels[index] = (frame.luma[index].toInt() and 255).toFloat()
                sampler.offer(frame.timeUs, pixels)
            }
        }
        check(boundary == end)
        sampler.finish()
        return frames
    }

    fun rawFingerprint(blocks: List<CloudRawPictureAttempt>): Pair<Int, String> {
        val hash = MessageDigest.getInstance("SHA-256")
        val stamp = ByteBuffer.allocate(8)
        var count = 0
        for (block in blocks) for (frame in block.frames) {
            count++
            stamp.putLong(0, frame.timeUs)
            hash.update(stamp.array())
            hash.update(frame.luma)
        }
        return count to hash.digest().joinToString("") { "%02x".format(it.toInt() and 255) }
    }

    fun selectedFingerprint(frames: List<StackPictureFrame>): String {
        val bytes = ByteBuffer.allocate(16 + STACK_PICTURE_GRID * STACK_PICTURE_GRID * 4)
        val hash = MessageDigest.getInstance("SHA-256")
        for (frame in frames) {
            bytes.clear()
            bytes.putLong(frame.timeUs).putLong(frame.edges)
            for (pixel in frame.pixels) bytes.putFloat(pixel)
            hash.update(bytes.array())
        }
        return hash.digest().joinToString("") { "%02x".format(it.toInt() and 255) }
    }

}

/* GA_REVIEW_ORACLE_BEGIN
import com.local.listentomusic.model.MediaFile;
import com.local.listentomusic.model.MediaKind;
import com.local.listentomusic.playback.StackAlignment;
import com.local.listentomusic.playback.StackAlignmentController;
import com.local.listentomusic.playback.StackAlignmentMethod;
import com.local.listentomusic.playback.StackAlignmentProgress;
import com.local.listentomusic.playback.StackPlayback;
import com.local.listentomusic.playback.StackSession;
import com.local.listentomusic.playback.StackSlot;
import java.util.Arrays;
import java.util.List;
import java.util.Map;
import java.util.concurrent.atomic.AtomicInteger;
import kotlin.Unit;
import kotlin.jvm.functions.Function1;
import kotlinx.coroutines.flow.MutableStateFlow;

/** Same command-level oracle for the frozen baseline and the proposed picture guard. */
public final class PictureReviewApplyOracle {
    private static final StackAlignmentController CONTROLLER = StackAlignmentController.INSTANCE;
    private static final StackPlayback PLAYBACK = StackPlayback.INSTANCE;
    private static final String COMPANION = "companion";
    private static final java.lang.reflect.Field PENDING = pendingField();
    private static final java.lang.reflect.Method PUBLISH = playbackMethod("publish$", StackSession.class);
    private static final java.lang.reflect.Method COMMAND = playbackMethod("setAlignmentsCommand$", Function1.class);

    public static void main(String[] args) throws Exception {
        var primary = file("primary", "content://mock/one", 8_000, 1, 0, 8_000, "Primary");
        var original = file(COMPANION, "content://mock/two", 8_000, 1, 0, 8_000, "Companion");
        var renamed = file(COMPANION, "content://mock/two", 8_000, 1, 0, 8_000, "New title");
        var replaced = file(COMPANION, "content://mock/three", 8_000, 1, 0, 8_000, "Companion");
        var rewritten = file(COMPANION, "content://mock/two", 9_000, 2, 0, 8_000, "Companion");
        var reclip = file(COMPANION, "content://mock/two", 8_000, 1, 500, 8_500, "Companion");
        var other = file("other", "content://mock/four", 8_000, 1, 0, 8_000, "Other");

        var picture = pending(primary, original, StackAlignmentMethod.PICTURE, true);
        var sound = pending(primary, original, StackAlignmentMethod.SOUND, false);
        require("unchanged-picture", true, send(picture, session(primary, original, false, 0)));
        require("title-only-edit", true, send(picture, session(primary, renamed, false, 0)));
        require("new-playhead-position", true, send(picture, session(primary, original, true, 0)));
        require("new-primary", false, send(picture, session(original, primary, false, 0)));
        require("new-media-id", false, send(picture, session(primary, other, false, 0)));
        require("stopped-stack", false, send(picture, new StackSession()));
        require("existing-sound-guard", true, send(sound, session(primary, replaced, false, 0)));

        int stale = 0;
        stale += challenge("new-source", send(picture, session(primary, replaced, false, 0)));
        stale += challenge("modified-media", send(picture, session(primary, rewritten, false, 0)));
        stale += challenge("new-clip-bounds", send(picture, session(primary, reclip, false, 0)));
        stale += challenge("new-effective-duration", send(picture, session(primary, original, false, 7_500)));
        stale += challenge("missing-picture-snapshot", send(
                pending(primary, original, StackAlignmentMethod.PICTURE, false),
                session(primary, original, false, 0)));
        System.out.println("STALE_PICTURE_COMMANDS=" + stale + "/5");
        if (stale > 0) throw new AssertionError("A stale picture proposal reached the playback command");
        System.out.println("PICTURE_REVIEW_COMMAND_ORACLE=PASS");
    }

    private static StackAlignmentProgress pending(MediaFile primary, MediaFile original,
            StackAlignmentMethod method, boolean capture) throws Exception {
        var constructors = Arrays.stream(StackAlignmentProgress.class.getConstructors())
                .filter(c -> !c.isSynthetic() && c.getParameterCount() >= 16).toList();
        if (constructors.size() != 1) throw new AssertionError("Unexpected review constructor");
        var constructor = constructors.get(0);
        Object[] values = {false, 1, 1, 1, false, primary.getPath(), List.of(primary.getPath(), COMPANION), method,
                Map.of(COMPANION, new StackAlignment(0, 1.0, true, 1.0, 0.0, 1, 0.0)),
                false, false, false, false, List.of(COMPANION), Map.of(), Map.of()};
        if (constructor.getParameterCount() == 17 && constructor.getParameterTypes()[16] == List.class) {
            values = Arrays.copyOf(values, 17);
            values[16] = capture ? List.of(primary, original) : List.of();
        } else if (constructor.getParameterCount() != 16) {
            throw new AssertionError("Unexpected review constructor arity");
        }
        return (StackAlignmentProgress) constructor.newInstance(values);
    }

    private static boolean send(StackAlignmentProgress pending, StackSession session) throws Exception {
        var calls = new AtomicInteger();
        Function1<Map<String, StackAlignment>, Unit> callback = items -> {
            if (!items.equals(pending.getProposal())) throw new AssertionError("Proposal changed");
            calls.incrementAndGet();
            return Unit.INSTANCE;
        };
        COMMAND.invoke(PLAYBACK, callback);
        @SuppressWarnings("unchecked")
        var state = (MutableStateFlow<StackAlignmentProgress>) PENDING.get(CONTROLLER);
        try {
            PUBLISH.invoke(PLAYBACK, session);
            state.setValue(pending);
            CONTROLLER.apply();
            boolean applied = calls.get() == 1;
            if (calls.get() > 1 || applied != state.getValue().getApplied())
                throw new AssertionError("Apply state and playback command differ");
            if (!state.getValue().getProposal().isEmpty())
                throw new AssertionError("Proposal should no longer be pending");
            return applied;
        } finally {
            COMMAND.invoke(PLAYBACK, new Object[]{null});
            PUBLISH.invoke(PLAYBACK, new StackSession());
            CONTROLLER.discard();
        }
    }

    private static MediaFile file(String id, String source, long size, long modified,
            long start, long end, String label) throws Exception {
        var constructor = Arrays.stream(MediaFile.class.getConstructors())
                .filter(c -> !c.isSynthetic() && c.getParameterCount() >= 14).findFirst().orElseThrow();
        Object[] values = {id, label, end - start, size, modified, MediaKind.VIDEO, source, start,
                end, "", "", "", "", null};
        if (constructor.getParameterCount() == 17) {
            values = Arrays.copyOf(values, 17);
            values[16] = "";
        } else if (constructor.getParameterCount() != 14) {
            throw new AssertionError("Unexpected MediaFile constructor");
        }
        return (MediaFile) constructor.newInstance(values);
    }

    private static java.lang.reflect.Field pendingField() {
        try {
            var field = StackAlignmentController.class.getDeclaredField("mutable");
            field.setAccessible(true);
            return field;
        } catch (ReflectiveOperationException error) {
            throw new IllegalStateException("Cannot prepare the synthetic review state", error);
        }
    }

    private static java.lang.reflect.Method playbackMethod(String prefix, Class<?> parameter) {
        return Arrays.stream(StackPlayback.class.getDeclaredMethods())
                .filter(m -> m.getName().startsWith(prefix) &&
                        Arrays.equals(m.getParameterTypes(), new Class<?>[]{parameter}))
                .findFirst().orElseThrow();
    }

    private static StackSession session(MediaFile primary, MediaFile copy, boolean playing, long resolved) {
        var first = new StackSlot(primary, 1f, false, false, null, 0, 0, 1.0, null, false);
        var second = new StackSlot(copy, 1f, false, false, null, resolved, 0, 1.0, null, false);
        return new StackSession(List.of(first, second), primary.getPath(), playing ? 2000 : 0,
                8000, playing, false, false, 0, 0);
    }

    private static void require(String label, boolean expected, boolean actual) {
        System.out.printf("CONTROL %s expected=%s actual=%s%n", label, expected, actual);
        if (actual != expected) throw new AssertionError("Preserved behavior changed: " + label);
    }

    private static int challenge(String label, boolean actual) {
        System.out.printf("STALE %s expected=false actual=%s%n", label, actual);
        return actual ? 1 : 0;
    }
}
GA_REVIEW_ORACLE_END */

/* GA_REVIEW_PATCH_BEGIN
diff --git a/StackAlignmentController.kt b/StackAlignmentController.kt
--- a/StackAlignmentController.kt
+++ b/StackAlignmentController.kt
@@ -1,6 +1,7 @@
 package com.local.listentomusic.playback
 
 import android.content.Context
+import com.local.listentomusic.model.MediaFile
 import com.local.listentomusic.model.MediaKind
 import kotlinx.coroutines.CancellationException
@@ -31,8 +32,26 @@ data class StackAlignmentProgress(val running: Boolean = false, val completed: Int = 0,
     val quickPictureTimedOut: Boolean = false,
     val eligiblePaths: List<String> = emptyList(),
     val results: Map<String, StackAlignment> = emptyMap(),
     val pictureFailures: Map<String, StackPictureFailure> = emptyMap(),
+    val pictureInputs: List<MediaFile> = emptyList(),
 ) {
-    internal fun belongsTo(session: StackSession): Boolean =
-        session.active && primaryPath == session.primaryPath && paths == session.slots.map { it.file.path }
+    internal fun belongsTo(session: StackSession): Boolean {
+        if (!session.active || primaryPath != session.primaryPath) return false
+        if (method != StackAlignmentMethod.PICTURE) return paths == session.slots.map { it.file.path }
+        if (pictureInputs.size != paths.size || paths.size != session.slots.size) return false
+        return paths.indices.all { index ->
+            val slot = session.slots[index]
+            val file = slot.file
+            val captured = pictureInputs[index]
+            // The ID can outlive a replacement or new clipping range; a label edit is harmless.
+            paths[index] == file.path && captured.path == file.path &&
+                captured.sourcePath == file.sourcePath &&
+                captured.sizeBytes == file.sizeBytes &&
+                captured.modifiedMs == file.modifiedMs && captured.kind == file.kind &&
+                captured.clipStartMs == file.clipStartMs && captured.clipEndMs == file.clipEndMs &&
+                captured.durationMs == (slot.resolvedDurationMs.takeIf { it > 0L } ?: file.durationMs)
+        }
+    }
 
     internal val canRetryPictureWider: Boolean
@@ -74,12 +93,11 @@ object StackAlignmentController {
         if (companions.isEmpty()) return
         if (snapshot.playing) StackPlayback.pause()
         val intent = StackPlayback.transportRevision
-        fun unchanged() = StackPlayback.state.value.let {
-            it.active && it.primaryPath == snapshot.primaryPath &&
-                it.slots.map { slot -> slot.file.path } == snapshot.slots.map { slot -> slot.file.path }
-        }
-        mutable.value = StackAlignmentProgress(running = true, total = companions.size,
+        val initial = StackAlignmentProgress(running = true, total = companions.size,
             primaryPath = snapshot.primaryPath, paths = snapshot.slots.map { it.file.path }, method = method,
             widePictureSearch = pictureSearch == StackPictureSearch.WIDE,
             eligiblePaths = companions.map { it.file.path },
-            readingPictureReference = method == StackAlignmentMethod.PICTURE)
+            readingPictureReference = method == StackAlignmentMethod.PICTURE,
+            pictureInputs = if (method == StackAlignmentMethod.PICTURE) snapshot.slots.map { it.fileForAlignment() }
+                else emptyList())
+        fun unchanged() = initial.belongsTo(StackPlayback.state.value)
+        mutable.value = initial
         job = scope.launch {
GA_REVIEW_PATCH_END */

/* GA_STACK_FLOW_TEST_BEGIN
package com.local.listentomusic.playback

import android.content.ComponentName
import android.content.ContentValues
import android.content.Intent
import android.graphics.Bitmap
import android.net.Uri
import android.os.Build
import android.os.Environment
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.provider.MediaStore
import android.util.Log
import android.view.PixelCopy
import android.view.SurfaceView
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.material3.MaterialTheme
import androidx.compose.ui.Modifier
import androidx.compose.ui.test.junit4.v2.createComposeRule
import androidx.compose.ui.test.onAllNodesWithText
import androidx.compose.ui.test.onNodeWithTag
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.performClick
import androidx.compose.ui.unit.dp
import androidx.compose.ui.viewinterop.AndroidView
import androidx.media3.common.Player
import androidx.media3.common.util.UnstableApi
import androidx.media3.session.MediaController
import androidx.media3.session.SessionToken
import androidx.media3.ui.AspectRatioFrameLayout
import androidx.media3.ui.PlayerView
import androidx.test.platform.app.InstrumentationRegistry
import com.local.listentomusic.data.AppLanguage
import com.local.listentomusic.data.OfflineAnalysisBudget
import com.local.listentomusic.data.mediaReadable
import com.local.listentomusic.model.MediaFile
import com.local.listentomusic.model.MediaKind
import com.local.listentomusic.ui.StackScreen
import java.util.concurrent.CountDownLatch
import java.util.concurrent.FutureTask
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicInteger
import org.junit.Rule
import org.junit.Test

/** Synthetic files in an isolated APK, real Stack controls and real PlaybackService. */
@androidx.annotation.OptIn(UnstableApi::class)
class CloudStackPictureFlowTest {
    @get:Rule val compose = createComposeRule()
    private val instrumentation get() = InstrumentationRegistry.getInstrumentation()
    private val context get() = instrumentation.targetContext
    private val owned = mutableListOf<Uri>()
    private lateinit var surface: SurfaceView

    @Test fun pictureScanKeepsVideoMovingAndAppliesOnlyTheReviewedOffset() {
        check(InstrumentationRegistry.getArguments().getString("gaCloudPicture") == "generated-only")
        check(Build.HARDWARE == "ranchu" && Build.SUPPORTED_ABIS.first() == "x86_64" && Build.VERSION.SDK_INT == 36)
        val token = SessionToken(context, ComponentName(context, PlaybackService::class.java))
        val controller = MediaController.Builder(context, token).buildAsync().get(15, TimeUnit.SECONDS)
        val watch = AtomicBoolean(false)
        val paused = AtomicInteger(0)
        val listener = object : Player.Listener {
            override fun onIsPlayingChanged(isPlaying: Boolean) {
                if (watch.get() && !isPlaying) paused.incrementAndGet()
            }
        }
        try {
            val primary = fixture("reference.mp4", 72_000)
            val copy = fixture("shift-500ms.mp4", 72_500)
            val files = listOf(primary, copy)
            mountStack(files, controller)
            onMain {
                controller.addListener(listener)
                check(StackPlayback.startCommand != null) { "Playback service has no Stack command" }
                check(StackPlayback.start(files)) { "Stack refused the two readable MediaStore clips" }
            }
            awaitPlaying(controller, primary)
            Thread.sleep(500)
            sampleFrame()
            val owner = Any()
            lockDecoder(owner)
            watch.set(true)
            val queuedMoved: Boolean
            val startMs = SystemClock.elapsedRealtime()
            try {
                compose.onNodeWithText("Align by picture").performClick()
                await("Picture entered analysis") { StackAlignmentController.state.value.running }
                queuedMoved = movingFramePair(controller)
            } finally {
                OfflineAnalysisBudget.mutex.unlock(owner)
            }
            val decodingMoved = movingFramePair(controller)
            check(StackAlignmentController.state.value.running) { "Could not observe real decoding during the scan" }
            await("Picture completed", 48_000) { !StackAlignmentController.state.value.running }
            watch.set(false)
            val elapsed = SystemClock.elapsedRealtime() - startMs
            val review = StackAlignmentController.state.value
            check(!review.failed && !review.quickPictureTimedOut && review.pictureFailures.isEmpty()) {
                "No usable picture result: failed=${review.failed} timeout=${review.quickPictureTimedOut} failures=${review.pictureFailures.values}"
            }
            check(review.proposal.keys == setOf(copy.path))
            check(kotlin.math.abs(requireNotNull(review.proposal[copy.path]).offsetUs - 500_000.0) <= 2_000.0)
            awaitPlaying(controller, primary)
            compose.onNodeWithText("Review offsets").performClick()
            compose.onNodeWithTag("STACK_ALIGNMENT_APPLY").performClick()
            await("Reviewed timing applied") { StackAlignmentController.state.value.applied }
            val applied = requireNotNull(StackPlayback.state.value.slots.single { it.file.path == copy.path }.alignmentOffsetUs)
            check(kotlin.math.abs(applied - 500_000.0) <= 2_000.0)
            awaitPlaying(controller, primary)

            cancelAtDecoderGate("Align by sound") {
                await("Sound alignment still pauses playback", 5_000) { !onMain { controller.isPlaying } }
            }
            awaitPlaying(controller, primary)
            var pictureCancelPlaying = false
            cancelAtDecoderGate("Align by picture") {
                pictureCancelPlaying = onMain { controller.isPlaying }
            }
            awaitPlaying(controller, primary)
            check(StackPlayback.state.value.slots.single { it.file.path == copy.path }.alignmentOffsetUs == applied)
            Log.i("GA-CloudStackFlow", "STACK_FLOW_RECEIPT pid=${android.os.Process.myPid()} " +
                "queuedVideo=$queuedMoved decodeVideo=$decodingMoved pauseEvents=${paused.get()} " +
                "appliedUs=$applied sourceWidth=1920 sourceHeight=1080 soundPauseCancel=true " +
                "pictureCancel=true pictureCancelPlaying=$pictureCancelPlaying elapsedWithGateMs=$elapsed")
            if (!queuedMoved || !decodingMoved || paused.get() != 0 || !pictureCancelPlaying)
                throw AssertionError("Picture scan paused Stack playback")
        } finally {
            watch.set(false)
            onMain {
                controller.removeListener(listener)
                StackAlignmentController.cancel()
                StackPlayback.stop()
                controller.release()
            }
            context.stopService(Intent(context, PlaybackService::class.java))
            for (uri in owned) check(context.contentResolver.delete(uri, null, null) == 1)
        }
    }

    private fun mountStack(files: List<MediaFile>, controller: MediaController, keepHostAwake: Boolean = false) {
        check(files.all { mediaReadable(context, it) }) { "Stack test clips are not readable" }
        compose.setContent {
            MaterialTheme {
                Column(Modifier.fillMaxSize()) {
                    AndroidView(
                        modifier = Modifier.fillMaxWidth().height(132.dp),
                        factory = {
                            PlayerView(it).apply {
                                useController = false
                                keepScreenOn = keepHostAwake
                                resizeMode = AspectRatioFrameLayout.RESIZE_MODE_FIT
                                player = controller
                                surface = requireNotNull(videoSurfaceView as? SurfaceView)
                            }
                        },
                    )
                    StackScreen(files, AppLanguage.ENGLISH, PaddingValues(), files.first().path, emptyList(),
                        onLoadThumbnail = { null }, savedStacks = emptyList(),
                        onSaveStack = { _, _, _, _, _ -> }, onDeleteStack = {},
                        onLocateStackFile = { _, _, _ -> false }, onOpenPlayer = {})
                }
            }
        }
    }

    private fun cancelAtDecoderGate(label: String, checkState: () -> Unit) {
        val owner = Any()
        lockDecoder(owner)
        try {
            compose.onNodeWithText(label).performClick()
            await("$label can be cancelled") { StackAlignmentController.state.value.running }
            checkState()
            compose.onNodeWithText("Cancel", ignoreCase = true).performClick()
            await("$label cancelled") { !StackAlignmentController.state.value.running }
        } finally {
            OfflineAnalysisBudget.mutex.unlock(owner)
        }
    }

    private fun lockDecoder(owner: Any) {
        val end = SystemClock.elapsedRealtime() + 8_000
        while (!OfflineAnalysisBudget.mutex.tryLock(owner)) {
            check(SystemClock.elapsedRealtime() < end) { "Decoder gate busy before the test" }
            Thread.sleep(50)
        }
    }

    private fun awaitPlaying(player: MediaController, primary: MediaFile) {
        await("Two real Stack players and the full-resolution primary") {
            val stack = StackPlayback.state.value
            stack.runningTracks == 2 && stack.slots.none { it.error != null } &&
                onMain { player.isPlaying && player.currentMediaItem?.mediaId == primary.path &&
                    player.videoSize.width == 1920 && player.videoSize.height == 1080 }
        }
    }

    private fun movingFramePair(player: MediaController): Boolean {
        if (!onMain { player.isPlaying }) return false
        val at = onMain { player.currentPosition }
        val first = sampleFrame()
        Thread.sleep(650)
        if (!onMain { player.isPlaying && player.currentPosition > at + 200 }) return false
        return !first.contentEquals(sampleFrame())
    }

    private fun sampleFrame(): IntArray {
        val buffer = Bitmap.createBitmap(16, 9, Bitmap.Config.ARGB_8888)
        try {
            val finished = CountDownLatch(1)
            val status = AtomicInteger(-1)
            onMain {
                PixelCopy.request(surface, buffer, { result ->
                    status.set(result)
                    finished.countDown()
                }, Handler(Looper.getMainLooper()))
            }
            check(finished.await(4, TimeUnit.SECONDS) && status.get() == PixelCopy.SUCCESS) {
                "Could not copy a rendered native video frame (status=${status.get()})"
            }
            val pixels = IntArray(16 * 9)
            buffer.getPixels(pixels, 0, 16, 0, 0, 16, 9)
            check(pixels.any { (it and 0xFFFFFF) > 0x101010 }) { "Only a black video frame was observed" }
            return pixels
        } finally {
            buffer.recycle()
        }
    }

    private fun fixture(name: String, durationMs: Long): MediaFile {
        // Stack accepts authorized content URIs, but local files must be inside Download.
        val resolver = context.contentResolver
        val uri = requireNotNull(resolver.insert(
            MediaStore.Video.Media.getContentUri(MediaStore.VOLUME_EXTERNAL_PRIMARY),
            ContentValues().apply {
                put(MediaStore.MediaColumns.DISPLAY_NAME, "ga-stack-flow-$name")
                put(MediaStore.MediaColumns.MIME_TYPE, "video/mp4")
                put(MediaStore.MediaColumns.RELATIVE_PATH, "${Environment.DIRECTORY_MOVIES}/GaCloudStack")
                put(MediaStore.MediaColumns.IS_PENDING, 1)
            },
        )) { "Could not register a generated Stack clip" }
        owned += uri
        val size = instrumentation.context.assets.open("ga-cloud-picture/stack-flow/$name").use { input ->
            requireNotNull(resolver.openOutputStream(uri)).use { output -> input.copyTo(output) }
        }
        val published = ContentValues().apply { put(MediaStore.MediaColumns.IS_PENDING, 0) }
        check(size > 0 && resolver.update(uri, published, null, null) == 1)
        return MediaFile(uri.toString(), name, durationMs, size, System.currentTimeMillis(), MediaKind.VIDEO)
    }

    private fun <T> onMain(block: () -> T): T {
        val task = FutureTask(block)
        instrumentation.runOnMainSync(task)
        return task.get(5, TimeUnit.SECONDS)
    }

    private fun await(label: String, timeoutMs: Long = 15_000, ready: () -> Boolean) {
        val deadline = SystemClock.elapsedRealtime() + timeoutMs
        while (!ready()) {
            check(SystemClock.elapsedRealtime() < deadline) { "Timed out: $label" }
            Thread.sleep(50)
        }
    }
}
GA_STACK_FLOW_TEST_END */

/* GA_WIDER_USER_METHOD_BEGIN
    @Test fun widerAfterTheRealQuickDeadline() {
        val args = InstrumentationRegistry.getArguments()
        val phase = requireNotNull(args.getString("gaWiderFlow"))
        check(phase in setOf("full", "reuse", "changed") && args.getString("gaCloudPicture") == "generated-only")
        check(Build.HARDWARE == "ranchu" && Build.SUPPORTED_ABIS.first() == "x86_64" && Build.VERSION.SDK_INT == 36)
        val token = SessionToken(context, ComponentName(context, PlaybackService::class.java))
        val controller = MediaController.Builder(context, token).buildAsync().get(15, TimeUnit.SECONDS)
        val watch = AtomicBoolean(false)
        val paused = AtomicInteger()
        val listener = object : Player.Listener {
            override fun onIsPlayingChanged(isPlaying: Boolean) {
                if (watch.get() && !isPlaying) paused.incrementAndGet()
            }
        }
        try {
            val primary = fixture("reference.mp4", 72_000)
            val companion = fixture("shift-500ms.mp4", 72_500)
            val files = listOf(primary, companion)
            mountStack(files, controller, keepHostAwake = true)
            onMain {
                controller.addListener(listener)
                check(StackPlayback.start(files))
                StackPlayback.setLoop(true)
            }
            awaitPlaying(controller, primary)
            fun owner() = onMain {
                val state = StackPlayback.state.value
                CloudRetryScope(StackPlayback.transportRevision, state.primaryPath, state.slots.map { it.fileForAlignment() })
            }
            val initialOwner = owner()
            val probe = CloudUserWiderProbe(context, phase, companion.path) { owner() == initialOwner }
            CloudUserWiderRead.action = probe::read
            watch.set(true)
            compose.onNodeWithText("Align by picture").performClick()
            await("Second Quick window held after eight actual decoded frames", 47_000) { probe.interrupted != null }
            val quickVideo = movingFramePair(controller)
            await("Actual Quick timeout returned to the Stack screen", 51_000) { !StackAlignmentController.state.value.running }
            val quickMs = SystemClock.elapsedRealtime() - probe.quickStartedMs
            val timedOut = StackAlignmentController.state.value
            check(quickMs in 44_500L..55_000L && timedOut.quickPictureTimedOut && !timedOut.failed &&
                timedOut.pictureFailures == mapOf(companion.path to StackPictureFailure.QUICK_TIME_LIMIT) &&
                timedOut.proposal.isEmpty()) { "Did not reach the expected Quick time limit: ${timedOut.pictureFailures.values} ms=$quickMs" }
            check(probe.completed(primary) == 3 && probe.completed(companion) == 1)
            compose.onNodeWithText("Quick scan reached its time limit").assertExists()
            Log.i("GA-CloudWiderFlow", "stage=quick-time-limit phase=$phase quickMs=$quickMs cut=8 completed=3,1")
            if (phase == "changed") {
                // Mutate only our generated MediaStore copy. A valid trailing MP4 free box
                // changes the byte identity without changing the encoded pictures.
                val uri = Uri.parse(companion.sourcePath)
                check(uri in owned)
                requireNotNull(context.contentResolver.openOutputStream(uri, "wa")).use {
                    it.write(byteArrayOf(0, 0, 0, 8, 102, 114, 101, 101))
                }
            }
            val widerStart = SystemClock.elapsedRealtime()
            compose.onNodeWithText("Wider search (±30 s)").performClick()
            await("Wider retry started") { StackAlignmentController.state.value.widePictureSearch }
            val widerVideo = movingFramePair(controller)
            await("Wider review ready", 105_000) { !StackAlignmentController.state.value.running }
            val widerMs = SystemClock.elapsedRealtime() - widerStart
            watch.set(false)
            val review = StackAlignmentController.state.value
            check(!review.failed && !review.quickPictureTimedOut && review.pictureFailures.isEmpty())
            check(review.proposal.keys == setOf(companion.path))
            val proposed = requireNotNull(review.proposal[companion.path]).offsetUs
            check(kotlin.math.abs(proposed - 500_000.0) <= 2_000.0)
            check(StackPlayback.state.value.slots.single { it.file.path == companion.path }.alignmentOffsetUs == null)
            val interactive = context.getSystemService(android.os.PowerManager::class.java)?.isInteractive == true
            val reviewOwned = onMain { review.belongsTo(StackPlayback.state.value) }
            Log.i("GA-CloudWiderFlow", "stage=pre-review phase=$phase interactive=$interactive owner=$reviewOwned " +
                "proposedUs=$proposed widerMs=$widerMs")
            check(interactive && reviewOwned) { "Wider review lost its foreground surface or session" }
            compose.waitUntil(timeoutMillis = 8_000) {
                compose.onAllNodesWithText("Review offsets").fetchSemanticsNodes(atLeastOneRootRequired = false).size == 1
            }
            compose.onNodeWithText("Review offsets").performClick()
            compose.onNodeWithTag("STACK_ALIGNMENT_APPLY").performClick()
            await("Only the reviewed offset applied") { StackAlignmentController.state.value.applied }
            val applied = requireNotNull(StackPlayback.state.value.slots.single { it.file.path == companion.path }.alignmentOffsetUs)
            check(applied == proposed && quickVideo && widerVideo && paused.get() == 0)
            val results = files.map { probe.receipt(it) }
            check(results[1].rereadInterrupted)
            Log.i("GA-CloudWiderFlow", "WIDER_FLOW_RECEIPT phase=$phase pid=${android.os.Process.myPid()} " +
                "quickMs=$quickMs widerMs=$widerMs cut=8 completed=3,1 timeout=true manualWider=true " +
                "beforeApplyUnset=true proposedUs=$proposed appliedUs=$applied " +
                "video=$quickVideo,$widerVideo paused=${paused.get()} " +
                "reused=${results.joinToString(",") { it.reused.toString() }} " +
                "stale=${results.joinToString(",") { it.stale.toString() }} " +
                "packets=${results.joinToString(",") { it.packets.toString() }} " +
                "rawCount=${results.joinToString(",") { it.raw.first.toString() }} " +
                "raw=${results.joinToString(",") { it.raw.second }} " +
                "scored=${results.joinToString(",") { it.scored }} interruptedReread=true")
        } finally {
            watch.set(false)
            CloudUserWiderRead.action = null
            onMain {
                controller.removeListener(listener)
                StackAlignmentController.cancel()
                StackPlayback.stop()
                controller.release()
            }
            context.stopService(Intent(context, PlaybackService::class.java))
            for (uri in owned) check(context.contentResolver.delete(uri, null, null) == 1)
        }
    }
GA_WIDER_USER_METHOD_END */

/* GA_WIDER_USER_PROBE_BEGIN
private data class CloudRetryScope(val transport: Long, val primary: String?, val files: List<MediaFile>)

private class CloudUserWiderProbe(
    private val context: Context,
    private val phase: String,
    private val target: String,
    private val sameSession: () -> Boolean,
) {
    data class Receipt(val reused: Int, val stale: Boolean, val packets: Int, val raw: Pair<Int, String>,
        val scored: String, val rereadInterrupted: Boolean)
    private data class Entry(val file: MediaFile, val sha: String, val blocks: List<CloudRawPictureAttempt>)
    private val quick = ConcurrentHashMap<String, Entry>()
    private val wide = ConcurrentHashMap<String, Receipt>()
    @Volatile var interrupted: StackPictureWindow? = null
        private set
    @Volatile var quickStartedMs = 0L
        private set

    fun completed(file: MediaFile) = requireNotNull(quick[file.path]).blocks.size
    fun receipt(file: MediaFile) = requireNotNull(wide[file.path])

    suspend fun read(engine: StackPictureAlign, file: MediaFile, search: StackPictureSearch,
        reference: List<StackPictureWindow>?): StackPictureReadResult {
        if (search == StackPictureSearch.QUICK) {
            if (quickStartedMs == 0L) quickStartedMs = SystemClock.elapsedRealtime()
            val sha = withContext(Dispatchers.IO) { sourceHash(file) }
            lateinit var trace: CloudRawPictureRead
            trace = CloudRawPictureRead(onFrame = { attempt ->
                if (file.path == target && trace.blocks.size == 1 && attempt.frames.size == 8) {
                    check(!attempt.complete)
                    interrupted = attempt.window
                    // The real outer estimateAll deadline must cancel this read.
                    awaitCancellation()
                }
            })
            try {
                return engine.readSamples(file, search, reference, allowLocalAvc = false, cloudRaw = trace)
            } finally {
                check(trace.blocks.all { it.complete })
                quick[file.path] = Entry(file, sha, trace.blocks.toList())
            }
        }
        check(search.maxShiftUs == 30_000_000L)
        val entry = quick.remove(file.path)
        val valid = entry != null && entry.file == file && sameSession() &&
            entry.sha == withContext(Dispatchers.IO) { sourceHash(file) }
        val saved = if (phase != "full" && valid) requireNotNull(entry).blocks else emptyList()
        val end = if (saved.isNotEmpty()) withContext(Dispatchers.IO) { videoEndUs(file) } else 0L
        val trace = if (saved.isEmpty()) CloudRawPictureRead()
            else CloudRawPictureRead(CloudNativeWider.gaps(saved, end), rawOnly = true)
        val read = engine.readSamples(file, search, reference, allowLocalAvc = false, cloudRaw = trace)
        val samples = (read as? StackPictureReadResult.Ready)?.samples ?: return read
        check(samples.decoderNames == setOf("c2.goldfish.h264.decoder") && samples.fallbackWindows.isEmpty())
        val blocks = (saved + trace.blocks).sortedBy { it.window.startUs }
        val result = if (saved.isEmpty()) samples else {
            check(samples.frames.isEmpty())
            samples.copy(windows = listOf(StackPictureWindow(0, end)), frames = CloudNativeWider.stitch(blocks, end))
        }
        val reread = interrupted?.let { cut ->
            trace.blocks.any { it.window.startUs <= cut.startUs && it.window.endUs >= cut.endUs }
        } ?: false
        wide[file.path] = Receipt(saved.size, phase != "full" && entry != null && !valid,
            trace.blocks.sumOf { it.packets }, CloudNativeWider.rawFingerprint(blocks),
            CloudNativeWider.selectedFingerprint(result.frames), reread)
        return StackPictureReadResult.Ready(result)
    }

    private fun sourceHash(file: MediaFile): String {
        val digest = MessageDigest.getInstance("SHA-256")
        requireNotNull(context.contentResolver.openInputStream(Uri.parse(file.sourcePath))).use { input ->
            val buffer = ByteArray(32 * 1024)
            while (true) {
                val read = input.read(buffer)
                if (read < 0) break
                digest.update(buffer, 0, read)
            }
        }
        return digest.digest().joinToString("") { "%02x".format(it.toInt() and 255) }
    }

    private fun videoEndUs(file: MediaFile): Long {
        check(file.clipStartMs == 0L && file.clipEndMs == null && file.durationMs > 0L)
        val extractor = MediaExtractor()
        try {
            extractor.setDataSource(context, Uri.parse(file.sourcePath), null)
            val format = (0 until extractor.trackCount).map(extractor::getTrackFormat)
                .first { it.getString(MediaFormat.KEY_MIME)?.startsWith("video/") == true }
            return stackPictureWindows(minOf(format.getLong(MediaFormat.KEY_DURATION), file.durationMs * 1_000L),
                StackPictureSearch.WIDE).single().endUs
        } finally {
            extractor.release()
        }
    }
}
GA_WIDER_USER_PROBE_END */

/* GA_STACK_FLOW_PATCH_BEGIN
diff --git a/greater-art/app/src/main/java/com/local/listentomusic/playback/StackAlignmentController.kt b/greater-art/app/src/main/java/com/local/listentomusic/playback/StackAlignmentController.kt
--- a/greater-art/app/src/main/java/com/local/listentomusic/playback/StackAlignmentController.kt
+++ b/greater-art/app/src/main/java/com/local/listentomusic/playback/StackAlignmentController.kt
@@ -93,6 +93,7 @@ object StackAlignmentController {
         }
         if (companions.isEmpty()) return
-        if (snapshot.playing) StackPlayback.pause()
+        val resumeAfterScan = snapshot.playing && method == StackAlignmentMethod.SOUND
+        if (resumeAfterScan) StackPlayback.pause()
         val intent = StackPlayback.transportRevision
         val initial = StackAlignmentProgress(running = true, total = companions.size,
@@ -144,7 +145,7 @@ object StackAlignmentController {
                 mutable.value = mutable.value.copy(running = false, failed = true)
             } finally {
-                if (snapshot.playing && unchanged() && StackPlayback.transportRevision == intent) StackPlayback.play()
+                if (resumeAfterScan && unchanged() && StackPlayback.transportRevision == intent) StackPlayback.play()
                 mutable.value = mutable.value.copy(running = false)
                 job = null
             }
diff --git a/greater-art/app/src/main/java/com/local/listentomusic/ui/StackScreen.kt b/greater-art/app/src/main/java/com/local/listentomusic/ui/StackScreen.kt
--- a/greater-art/app/src/main/java/com/local/listentomusic/ui/StackScreen.kt
+++ b/greater-art/app/src/main/java/com/local/listentomusic/ui/StackScreen.kt
@@ -83,7 +83,7 @@ fun StackScreen(
     val session by StackPlayback.state.collectAsStateWithLifecycle()
     val context = LocalContext.current.applicationContext
     val alignmentState by StackAlignmentController.state.collectAsStateWithLifecycle()
-    val alignment = if (alignmentState.primaryPath == session.primaryPath && alignmentState.paths == session.slots.map { it.file.path })
+    val alignment = if (alignmentState.belongsTo(session))
         alignmentState else com.local.listentomusic.playback.StackAlignmentProgress()
     val pictureMode = alignment.method == StackAlignmentMethod.PICTURE
@@ -278,7 +278,7 @@ fun StackScreen(
                     }
                 }
             }
-            if (alignProgress != null) Text(
+            if (alignProgress != null && !pictureMode) Text(
                 uiText(language, "Playback resumes after analysis", "分析後繼續播放"),
                 Modifier.padding(horizontal = 8.dp, vertical = 4.dp),
GA_STACK_FLOW_PATCH_END */

/* GA_COMPLETE_QUICK_TEST_BEGIN
    @Test fun completeQuickRouteProbe(): Unit = runBlocking {
        val args = InstrumentationRegistry.getArguments()
        val route = requireNotNull(args.getString("gaDecoderRoute"))
        val pair = requireNotNull(args.getString("gaRoutePair")).toInt()
        require(route in listOf("local", "platform") && pair in 1..5)
        val reference = fixture("hd/reference.mp4", 72_000)
        val companions = listOf(
            fixture("hd/shift-500ms.mp4", 72_500),
            fixture("hd/shift-250ms.mp4", 72_250),
            fixture("hd/unrelated.mp4", 72_000),
            fixture("hd/shift-1000ms.mp4", 73_000),
            fixture("hd/shift-1500ms.mp4", 73_500),
        )
        val playback = PlaybackProbe(fixture("hd/playback.mp4", 72_000))
        val engine = StackPictureAlign(instrumentation.targetContext)
        val reads = mutableListOf<StackPictureSamples>()
        val progress = mutableListOf<Int>()
        var readMs = 0L
        var readAttempts = 0
        engine.cloudQuickPreferLocal = route == "local"
        engine.cloudQuickReadObserver = { result, elapsed ->
            readMs += elapsed
            readAttempts++
            if (result is StackPictureReadResult.Ready) reads += result.samples
        }
        val receipt = try {
            playback.start()
            delay(500)
            val idleStart = playback.snapshot()
            delay(2_000)
            val scanStart = playback.snapshot()
            Log.i("GA-CloudQuickFull", "begin pair=$pair route=$route pid=${Process.myPid()}")
            val start = SystemClock.elapsedRealtime()
            val result = engine.estimateAll(reference, companions, StackPictureSearch.QUICK, progress::add)
            val elapsed = SystemClock.elapsedRealtime() - start
            val scanEnd = playback.snapshot()
            val selected = reads.joinToString(",") { it.frames.size.toString() }.ifEmpty { "-" }
            val hashes = reads.joinToString(",") { fingerprint(it, includeCodecs = false) }.ifEmpty { "-" }
            val codecs = reads.flatMap { it.decoderNames }.distinct().sorted().joinToString(",").ifEmpty { "-" }
            val windows = reads.count { clip ->
                clip.windows.size == 3 && clip.windows.zipWithNext().all { (a, b) -> a.endUs < b.startUs }
            }
            val offsets = companions.joinToString(",") {
                result.matches[it.path]?.takeIf { match -> match.confident }?.offsetUs.toString()
            }
            val failures = result.failures.values.joinToString(",").ifEmpty { "-" }
            "pair=$pair route=$route pid=${Process.myPid()} analysisMs=$elapsed readMs=$readMs " +
                "nonReadMs=${elapsed - readMs} progress=${progress.joinToString(",").ifEmpty { "-" }} " +
                "timeout=${result.quickTimedOut} failures=$failures readAttempts=$readAttempts " +
                "separate=$windows retained=$selected rawOutputs=${engine.cloudQuickRawOutputs} " +
                "fallbacks=${reads.sumOf { it.fallbackWindows.size }} codec=$codecs " +
                "evidence=$hashes offsetsUs=$offsets source=1920x1080 " +
                scanStart.reportSince(idleStart, "idle") + " " + scanEnd.reportSince(scanStart, "scan")
        } finally {
            playback.close()
        }
        Log.i("GA-CloudQuickFull", receipt)
    }

GA_COMPLETE_QUICK_TEST_END */

/* GA_PLATFORM_WORKERS_TEST_BEGIN
    @Test fun platformQuickWorkersProbe(): Unit = runBlocking {
        val args = InstrumentationRegistry.getArguments()
        val workers = requireNotNull(args.getString("gaWorkerCount")).toInt()
        val pair = requireNotNull(args.getString("gaRoutePair")).toInt()
        require(workers in 1..2 && pair in 1..5)
        val reference = fixture("hd/reference.mp4", 72_000)
        val companions = listOf(
            fixture("hd/shift-500ms.mp4", 72_500),
            fixture("hd/shift-250ms.mp4", 72_250),
            fixture("hd/unrelated.mp4", 72_000),
            fixture("hd/shift-1000ms.mp4", 73_000),
            fixture("hd/shift-1500ms.mp4", 73_500),
        )
        val playback = PlaybackProbe(fixture("hd/playback.mp4", 72_000))
        val engine = StackPictureAlign(instrumentation.targetContext)
        val reads = ConcurrentHashMap<String, Pair<StackPictureReadResult, Long>>()
        val progress = mutableListOf<Int>()
        engine.cloudQuickPreferLocal = false
        engine.cloudQuickWorkers = workers
        engine.cloudQuickReadObserver = { path, result, elapsed ->
            check(reads.putIfAbsent(path, result to elapsed) == null)
        }
        val receipt = try {
            playback.start()
            delay(500)
            val idleStart = playback.snapshot()
            delay(2_000)
            val scanStart = playback.snapshot()
            val start = SystemClock.elapsedRealtime()
            val result = engine.estimateAll(reference, companions, StackPictureSearch.QUICK, progress::add)
            val elapsed = SystemClock.elapsedRealtime() - start
            val scanEnd = playback.snapshot()
            val tracks = listOf(reference) + companions
            val ready = tracks.map { (reads[it.path]?.first as? StackPictureReadResult.Ready)?.samples }
            val separate = ready.count { clip -> clip != null &&
                clip.windows.size == 3 && clip.windows.zipWithNext().all { (a, b) -> a.endUs < b.startUs }
            }
            val codecs = ready.filterNotNull().flatMap { it.decoderNames }.distinct().sorted().joinToString(",").ifEmpty { "-" }
            val offsets = companions.joinToString(",") {
                result.matches[it.path]?.takeIf { match -> match.confident }?.offsetUs.toString()
            }
            val failures = tracks.joinToString(",") { result.failures[it.path]?.name ?: "-" }
            "pair=$pair workers=$workers pid=${Process.myPid()} analysisMs=$elapsed " +
                "readMs=${reads.values.sumOf { it.second }} referenceMs=${reads[reference.path]?.second ?: 0} " +
                "progress=${progress.joinToString(",").ifEmpty { "-" }} timeout=${result.quickTimedOut} " +
                "failures=$failures readAttempts=${reads.size} separate=$separate " +
                "retained=${ready.joinToString(",") { it?.frames?.size?.toString() ?: "-" }} " +
                "rawOutputs=${engine.cloudQuickRawOutputs} peak=${engine.cloudQuickPeak} remaining=${engine.cloudQuickActive} " +
                "fallbacks=${ready.filterNotNull().sumOf { it.fallbackWindows.size }} codec=$codecs " +
                "evidence=${ready.joinToString(",") { it?.let { sample -> fingerprint(sample, includeCodecs = false) } ?: "-" }} " +
                "offsetsUs=$offsets source=1920x1080 " +
                scanStart.reportSince(idleStart, "idle") + " " + scanEnd.reportSince(scanStart, "scan")
        } finally {
            playback.close()
        }
        Log.i("GA-CloudQuickWorkers", receipt)
    }

GA_PLATFORM_WORKERS_TEST_END */

/* GA_IMAGE_SURFACE_TEST_BEGIN
    @Test fun imageSurfaceProbe(): Unit = runBlocking {
        val args = InstrumentationRegistry.getArguments()
        val case = requireNotNull(args.getString("gaSurfaceCase"))
        val output = requireNotNull(args.getString("gaAnalysisOutput"))
        val pair = requireNotNull(args.getString("gaSurfacePair")).toInt()
        require((output == "buffer" || output == "reader") && pair in 1..2)
        val reference = fixture("hd/reference.mp4", 72_000)
        val companion = when (case) {
            "matched" -> fixture("hd/shift-500ms.mp4", 72_500)
            "conflicting" -> fixture("hd/edited-offsets.mp4", 72_000)
            else -> error("Unknown ImageReader test")
        }
        val engine = StackPictureAlign(instrumentation.targetContext)
        val reads = mutableListOf<StackPictureSamples>()
        val progress = mutableListOf<Int>()
        engine.cloudQuickPreferLocal = false
        engine.cloudUseImageReader = output == "reader"
        var completedReadMs = 0L
        engine.cloudQuickReadObserver = { result, elapsed ->
            completedReadMs += elapsed
            if (result is StackPictureReadResult.Ready) reads += result.samples
        }
        val playback = PlaybackProbe(fixture("hd/playback.mp4", 72_000))
        val receipt = try {
            playback.start()
            delay(500)
            var idleStart = playback.snapshot()
            var scanStart = idleStart
            var readyWindow = 0
            for (attempt in 1..3) {
                delay(2_000)
                scanStart = playback.snapshot()
                val windowMs = scanStart.ms - idleStart.ms
                val positionMs = scanStart.position - idleStart.position
                val rendered = scanStart.rendered - idleStart.rendered
                val dropped = scanStart.dropped - idleStart.dropped
                val ready = windowMs in 1_900L..2_800L &&
                    positionMs * 10 in (windowMs * 9)..(windowMs * 11) &&
                    rendered * 1_000L >= windowMs * 22 && dropped >= 0 &&
                    dropped * 20 <= rendered + dropped && scanStart.gaps == idleStart.gaps &&
                    scanStart.bufs == idleStart.bufs && scanStart.missing == idleStart.missing
                Log.i("GA-ImageSurface", "surfaceWarmup=$case output=$output pair=$pair pid=${Process.myPid()} " +
                    "attempt=$attempt ready=$ready " + scanStart.reportSince(idleStart, "idle"))
                if (ready) {
                    readyWindow = attempt
                    break
                }
                idleStart = scanStart
            }
            if (readyWindow == 0) {
                Log.i("GA-ImageSurface", "IMAGE_SURFACE_PRECHECK_BLOCKED case=$case output=$output pair=$pair pid=${Process.myPid()}")
                return@runBlocking
            }
            Log.i("GA-ImageSurface", "begin case=$case output=$output pair=$pair pid=${Process.myPid()}")
            val start = SystemClock.elapsedRealtime()
            val result = engine.estimateAll(reference, listOf(companion), StackPictureSearch.QUICK, progress::add)
            val elapsed = SystemClock.elapsedRealtime() - start
            val scanEnd = playback.snapshot()
            val nativeTimes = ByteBuffer.allocate(engine.cloudSurfacePts.size * Long.SIZE_BYTES)
            engine.cloudSurfacePts.forEach { nativeTimes.putLong(it) }
            val ptsHash = MessageDigest.getInstance("SHA-256").digest(nativeTimes.array())
                .joinToString("") { "%02x".format(it.toInt() and 255) }
            val retained = reads.joinToString(",") { it.frames.size.toString() }.ifEmpty { "-" }
            val hashes = reads.joinToString(",") { fingerprint(it, includeCodecs = false) }.ifEmpty { "-" }
            val codec = reads.flatMap { it.decoderNames }.distinct().sorted().joinToString(",").ifEmpty { "-" }
            val separate = reads.count { clip ->
                clip.windows.size == 3 && clip.windows.zipWithNext().all { (a, b) -> a.endUs < b.startUs }
            }
            val offset = result.matches[companion.path]?.takeIf { it.confident }?.offsetUs
            val failures = result.failures.values.joinToString(",").ifEmpty { "-" }
            "surfaceCase=$case output=$output pair=$pair pid=${Process.myPid()} idleWindow=$readyWindow " +
                "analysisMs=$elapsed readMs=$completedReadMs " +
                "progress=${progress.joinToString(",").ifEmpty { "-" }} timeout=${result.quickTimedOut} " +
                "failures=$failures matchedUs=$offset separate=$separate retained=$retained " +
                "rawOutputs=${engine.cloudQuickRawOutputs} inWindow=${engine.cloudSurfacePts.size} " +
                "pts=$ptsHash codec=$codec fallbacks=${reads.sumOf { it.fallbackWindows.size }} evidence=$hashes " +
                "source=1920x1080 " + scanStart.reportSince(idleStart, "idle") + " " +
                scanEnd.reportSince(scanStart, "scan")
        } finally {
            playback.close()
        }
        Log.i("GA-ImageSurface", receipt)
    }

GA_IMAGE_SURFACE_TEST_END */

/* GA_QUICK_STAGE_TEST_BEGIN
    @Test fun stagesOfUnchangedQuick(): Unit = runBlocking {
        val mode = requireNotNull(InstrumentationRegistry.getArguments().getString("gaQuickProfile"))
        require(mode == "control" || mode == "hd")
        val hd = mode == "hd"
        val prefix = if (hd) "hd/" else ""
        val duration = if (hd) 72_000L else 36_000L
        val reference = fixture("${prefix}reference.mp4", duration)
        val companions = buildList {
            add(fixture("${prefix}shift-500ms.mp4", duration + 500L))
            if (hd) add(fixture("hd/shift-250ms.mp4", duration + 250L))
            add(fixture("${prefix}unrelated.mp4", duration))
            if (hd) {
                add(fixture("hd/shift-1000ms.mp4", duration + 1_000L))
                add(fixture("hd/shift-1500ms.mp4", duration + 1_500L))
            }
        }
        val playback = if (hd) PlaybackProbe(fixture("hd/playback.mp4", duration)) else null
        val profile = CloudQuickStages()
        val engine = StackPictureAlign(instrumentation.targetContext).apply { cloudQuickStages = profile }
        val progress = mutableListOf<Int>()
        try {
            playback?.start()
            if (hd) delay(500)
            val idleStart = playback?.snapshot()
            if (hd) delay(2_000)
            val scanStart = playback?.snapshot()
            val pid = Process.myPid()
            Log.i("GA-QuickStages", "QUICK_PROFILE_BEGIN mode=$mode pid=$pid")
            val start = SystemClock.elapsedRealtimeNanos()
            val result = engine.estimateAll(reference, companions, StackPictureSearch.QUICK, progress::add)
            val elapsed = SystemClock.elapsedRealtimeNanos() - start
            val scanEnd = playback?.snapshot()
            val load = if (hd) {
                "playback=1920x1080 " + requireNotNull(scanStart).reportSince(requireNotNull(idleStart), "idle") +
                    " " + requireNotNull(scanEnd).reportSince(scanStart, "scan")
            } else "playback=off"
            val failures = (listOf(reference) + companions).joinToString(",") { result.failures[it.path]?.name ?: "-" }
            val offsets = companions.joinToString(",") { result.matches[it.path]?.takeIf { match -> match.confident }?.offsetUs.toString() }
            for (take in profile.takes) Log.i("GA-QuickStages", take.report(pid))
            Log.i("GA-QuickStages", "QUICK_PROFILE_RECEIPT mode=$mode pid=$pid analysisNs=$elapsed " +
                "timeout=${result.quickTimedOut} progress=${progress.joinToString(",").ifEmpty { "-" }} " +
                "failures=$failures offsetsUs=$offsets $load")
        } finally {
            playback?.close()
        }
    }
GA_QUICK_STAGE_TEST_END */

/* GA_QUICK_STAGE_TYPES_BEGIN
internal enum class CloudQuickStage {
    IO_DISPATCH, MUTEX, SOURCE_OPEN, CODEC_CREATE, CODEC_START, CODEC_RELEASE, FLUSH, SEEK, IDR,
    INPUT_STATUS, INPUT_EMPTY, OUTPUT_STATUS, OUTPUT_EMPTY, GET_INPUT, EXTRACT_READ, EXTRACT_ADVANCE,
    QUEUE, GET_IMAGE, FRAME_SAMPLE, RELEASE_OUTPUT, SCORE,
}

internal class CloudQuickStages {
    val takes = ArrayList<CloudQuickTake>()

    fun begin() = CloudQuickTake(takes.size).also(takes::add)
    fun current() = takes.last()
}

internal class CloudQuickTake(private val index: Int) {
    private val began = SystemClock.elapsedRealtimeNanos()
    private var acquireNs = 0L
    private var status = "CANCELLED"
    private var retained = 0
    private var fallbacks = 0
    private val wallNs = LongArray(CloudQuickStage.entries.size)
    private val cpuNs = LongArray(wallNs.size)
    private val calls = IntArray(wallNs.size)
    val codecs = linkedSetOf<String>()
    var packets = 0
    var decoded = 0
    var inWindow = 0
    var samplesObserved = 0
    var windowAttempts = 0
    var windowsDone = 0
    var scored = 0
    var scoreDone = false

    fun record(stage: CloudQuickStage, wall: Long, cpu: Long) {
        val slot = stage.ordinal
        wallNs[slot] += wall
        if (cpu < 0 || cpuNs[slot] < 0) cpuNs[slot] = -1 else cpuNs[slot] += cpu
        calls[slot]++
    }

    fun elapsed(stage: CloudQuickStage, start: Long) {
        record(stage, SystemClock.elapsedRealtimeNanos() - start, -1L)
    }

    fun capture(result: StackPictureReadResult) {
        when (result) {
            is StackPictureReadResult.Ready -> {
                status = "READY"
                retained = result.samples.frames.size
                fallbacks = result.samples.fallbackWindows.size
            }
            is StackPictureReadResult.Failed -> status = result.reason.name
        }
    }

    fun finish() { acquireNs = SystemClock.elapsedRealtimeNanos() - began }

    fun report(pid: Int) = buildString {
        append("QUICK_PROFILE_TAKE pid=$pid take=$index status=$status acquireNs=$acquireNs ")
        append("packets=$packets decoded=$decoded inWindow=$inWindow samplesObserved=$samplesObserved ")
        append("retained=$retained windowsDone=$windowsDone windowAttempts=$windowAttempts fallbacks=$fallbacks ")
        append("scored=$scored scoreDone=$scoreDone codec=${codecs.joinToString(",").ifEmpty { "-" }}")
        for (stage in CloudQuickStage.entries) {
            val i = stage.ordinal
            append(" ${stage.name}=${wallNs[i]},${cpuNs[i]},${calls[i]}")
        }
    }
}

private inline fun <T> CloudQuickTake?.measure(stage: CloudQuickStage, block: () -> T): T {
    if (this == null) return block()
    val start = SystemClock.elapsedRealtimeNanos()
    val cpuStart = android.os.Debug.threadCpuTimeNanos()
    try {
        return block()
    } finally {
        val cpuEnd = android.os.Debug.threadCpuTimeNanos()
        record(stage, SystemClock.elapsedRealtimeNanos() - start,
            if (cpuStart < 0 || cpuEnd < cpuStart) -1L else cpuEnd - cpuStart)
    }
}

private inline fun CloudQuickTake?.dequeue(status: CloudQuickStage, empty: CloudQuickStage, block: () -> Int): Int {
    if (this == null) return block()
    val start = SystemClock.elapsedRealtimeNanos()
    val cpuStart = android.os.Debug.threadCpuTimeNanos()
    var stage = status
    try {
        return block().also { if (it == MediaCodec.INFO_TRY_AGAIN_LATER) stage = empty }
    } finally {
        val cpuEnd = android.os.Debug.threadCpuTimeNanos()
        record(stage, SystemClock.elapsedRealtimeNanos() - start,
            if (cpuStart < 0 || cpuEnd < cpuStart) -1L else cpuEnd - cpuStart)
    }
}
GA_QUICK_STAGE_TYPES_END */

/* GA_QUICK_CALLBACK_TEST_BEGIN
    @Test fun callbackDecoderProbe(): Unit = runBlocking {
        val arguments = InstrumentationRegistry.getArguments()
        val arm = requireNotNull(arguments.getString("gaCallbackArm"))
        val pair = requireNotNull(arguments.getString("gaCallbackPair")).toInt()
        val route = requireNotNull(arguments.getString("gaCallbackCodec"))
        require(arm in listOf("poll", "callback") && pair in 1..2)
        require(route in listOf("local", "platform"))
        val reference = fixture("hd/reference.mp4", 72_000)
        val trace = CloudCallbackTrace()
        val engine = StackPictureAlign(instrumentation.targetContext).apply {
            cloudUseCallbacks = arm == "callback"
            cloudCallbackTrace = trace
        }
        val playback = PlaybackProbe(fixture("hd/playback.mp4", 72_000))
        try {
            playback.start()
            delay(500)
            var idleStart = playback.snapshot()
            var scanStart = idleStart
            var steady = false
            val pid = Process.myPid()
            for (attempt in 1..3) {
                delay(2_000)
                scanStart = playback.snapshot()
                val ms = scanStart.ms - idleStart.ms
                val position = scanStart.position - idleStart.position
                val rendered = scanStart.rendered - idleStart.rendered
                val dropped = scanStart.dropped - idleStart.dropped
                steady = ms in 1_900L..2_800L && position * 10 in (ms * 9)..(ms * 11) &&
                    rendered * 1_000L >= ms * 22 && dropped >= 0 && dropped * 20 <= rendered + dropped &&
                    scanStart.gaps == idleStart.gaps && scanStart.bufs == idleStart.bufs &&
                    scanStart.missing == idleStart.missing
                Log.i("GA-QuickCallback", "CALLBACK_IDLE pair=$pair arm=$arm pid=$pid attempt=$attempt ready=$steady " +
                    scanStart.reportSince(idleStart, "idle"))
                if (steady) break
                idleStart = scanStart
            }
            if (!steady) {
                Log.i("GA-QuickCallback", "CALLBACK_PRECHECK_BLOCKED pair=$pair arm=$arm pid=$pid")
                return@runBlocking
            }
            val start = SystemClock.elapsedRealtimeNanos()
            val read = withTimeoutOrNull(45_000L) {
                engine.readSamples(reference, StackPictureSearch.QUICK, allowLocalAvc = route == "local")
            }
            val elapsed = SystemClock.elapsedRealtimeNanos() - start
            val scanEnd = playback.snapshot()
            val samples = (read as? StackPictureReadResult.Ready)?.samples
            val status = when (read) {
                is StackPictureReadResult.Ready -> "ready"
                is StackPictureReadResult.Failed -> read.reason.name
                null -> "deadline"
            }
            val windowBounds = samples?.windows?.joinToString(",") { "${it.startUs}:${it.endUs}" } ?: "-"
            val evidence = samples?.let { fingerprint(it, includeCodecs = false) } ?: "-"
            val anchors = samples?.let { prepareStackPictureReference(it.frames)?.anchors?.size } ?: 0
            Log.i("GA-QuickCallback", "CALLBACK_TRIAL pair=$pair arm=$arm pid=$pid route=$route status=$status " +
                "elapsedNs=$elapsed source=1920x1080 windows=$windowBounds " +
                "codec=${samples?.decoderNames?.joinToString(",") ?: "-"} fallbacks=${samples?.fallbackWindows?.size ?: -1} " +
                "retained=${samples?.frames?.size ?: 0} anchors=$anchors evidence=$evidence ${trace.receipt()} " +
                scanStart.reportSince(idleStart, "idle") + " " + scanEnd.reportSince(scanStart, "scan"))
        } finally {
            playback.close()
        }
    }
GA_QUICK_CALLBACK_TEST_END */

/* GA_QUICK_CALLBACK_TYPES_BEGIN
/** Read-only counters; both arms use the same hash work on the same pictures. */
internal class CloudCallbackTrace {
    private val packetTimes = MessageDigest.getInstance("SHA-256")
    private val pictures = MessageDigest.getInstance("SHA-256")
    private val timeBytes = ByteBuffer.allocate(Long.SIZE_BYTES)
    private val pictureBytes = ByteBuffer.allocate(Long.SIZE_BYTES + STACK_PICTURE_GRID * STACK_PICTURE_GRID)
    private var packets = 0
    private var inWindow = 0
    var decoded = 0
    var eos = 0
    var windows = 0
    var polls = 0
    var emptyPolls = 0
    var inputEvents = 0
    var outputEvents = 0

    fun packet(timeUs: Long) {
        timeBytes.putLong(0, timeUs)
        packetTimes.update(timeBytes.array())
        packets++
    }

    fun picture(timeUs: Long, luma: FloatArray) {
        pictureBytes.clear()
        pictureBytes.putLong(timeUs)
        for (value in luma) pictureBytes.put(value.toInt().toByte())
        pictures.update(pictureBytes.array())
        inWindow++
    }

    fun receipt(): String {
        val inputHash = packetTimes.digest().joinToString("") { "%02x".format(it.toInt() and 255) }
        val rawHash = pictures.digest().joinToString("") { "%02x".format(it.toInt() and 255) }
        return "packets=$packets decoded=$decoded inWindow=$inWindow eos=$eos windowAttempts=$windows " +
            "pollCalls=$polls emptyPolls=$emptyPolls inputEvents=$inputEvents outputEvents=$outputEvents " +
            "packetHash=$inputHash rawHash=$rawHash"
    }
}

/** The callback thread hands out indices only. The decode coroutine owns all buffer and extractor calls. */
private class CloudCallbackDelivery : MediaCodec.Callback() {
    sealed interface Event
    data class Input(val index: Int) : Event
    data class Output(val index: Int, val info: MediaCodec.BufferInfo) : Event

    private val thread = HandlerThread("ga-picture-callbacks").apply { start() }
    val handler = Handler(thread.looper)
    private val dispatcher = handler.asCoroutineDispatcher()
    private val events = Channel<Event>(64)

    private fun send(event: Event) {
        val offered = events.trySend(event)
        if (offered.isFailure && !offered.isClosed) {
            events.close(IllegalStateException("Codec callback queue exceeded the probe limit"))
        }
    }

    override fun onInputBufferAvailable(codec: MediaCodec, index: Int) = send(Input(index))

    override fun onOutputBufferAvailable(codec: MediaCodec, index: Int, info: MediaCodec.BufferInfo) {
        val copy = MediaCodec.BufferInfo()
        copy.set(info.offset, info.size, info.presentationTimeUs, info.flags)
        send(Output(index, copy))
    }

    override fun onError(codec: MediaCodec, error: MediaCodec.CodecException) {
        events.close(error)
    }

    override fun onOutputFormatChanged(codec: MediaCodec, format: MediaFormat) = Unit

    suspend fun receive(): Event = events.receive()

    suspend fun restart(codec: MediaCodec) {
        codec.flush()
        withContext(dispatcher) {
            // Run after callback messages posted before flush. Their indices
            // are invalid and must not cross the new start boundary.
            while (true) {
                val old = events.tryReceive()
                if (old.isSuccess) continue
                old.exceptionOrNull()?.let { throw it }
                break
            }
            codec.start()
        }
    }

    fun close() {
        events.cancel()
        thread.quitSafely()
    }
}
GA_QUICK_CALLBACK_TYPES_END */

/* GA_DIRECT_AVC_JVM_BEGIN
package com.local.listentomusic.playback

import java.io.DataInputStream
import java.nio.ByteBuffer
import java.nio.file.Files
import java.nio.file.Path
import java.security.MessageDigest
import java.util.concurrent.TimeUnit
import kotlin.math.roundToLong
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.FixMethodOrder
import org.junit.Test
import org.junit.runners.MethodSorters

/** Hosted Linux feasibility test, not an Android player test. */
@FixMethodOrder(MethodSorters.NAME_ASCENDING)
class CloudDirectAvcTest {
    private val quick = StackPictureSearch.QUICK
    private val wide = StackPictureSearch.WIDE
    private val root: Path
        get() {
            check(System.getenv("GITHUB_ACTIONS") == "true" && System.getenv("RUNNER_ENVIRONMENT") == "github-hosted")
            val root = Path.of(requireNotNull(System.getenv("GA_DIRECT_AVC_SCRATCH"))).toRealPath()
            check(root.startsWith(Path.of(requireNotNull(System.getenv("RUNNER_TEMP"))).toRealPath()))
            return root
        }

    private data class Read(
        val frames: List<StackPictureFrame>, val packets: Int, val output: Int, val raw: Int,
        val packetHash: String, val rawHash: String, val nativeNs: Long, val sampleNs: Long,
        val seekNs: Long, val demuxNs: Long, val decodeNs: Long, val lumaNs: Long,
    )

    @Test fun allSixUseTheSameEvidenceBudgetAndMatcher() {
        val began = System.nanoTime()
        val deadline = began + 45_000_000_000L
        val windows = stackPictureWindows(72_000_000L, quick)
        assertEquals(3, windows.size)
        val reference = read("hd/reference.mp4", windows, deadline)
        assertEquals(594, reference.packets)
        assertEquals(594, reference.output)
        assertEquals(576, reference.raw)
        assertEquals("fa939a4df5447e05ed289c8559ed3d0063c66a6ee52b3bdf73e9554c236fc858", reference.packetHash)
        assertEquals("12ac141396adb719a787945a5209478471a5ffb5718f8b832adb4d7be8e6e8e3", reference.rawHash)
        val selected = selectedHash(windows, reference.frames)
        assertEquals("56bea6122f9edaf50972a9a13a3a294c3aa4537c34b10c5e5764d8db07e9fd5f", selected)
        val reads = mutableListOf(reference)
        val evidence = mutableListOf(selected)
        val expected = listOf(500_000L, 250_000L, null, 1_000_000L, 1_500_000L)
        val files = listOf("shift-500ms", "shift-250ms", "unrelated", "shift-1000ms", "shift-1500ms")
        var scoreNs = 0L
        val scoreStart = System.nanoTime()
        val anchors = requireNotNull(prepareStackPictureReference(reference.frames) { checkDeadline(deadline) })
        scoreNs += System.nanoTime() - scoreStart
        val offsets = files.zip(expected).map { (name, target) ->
            val plan = stackPictureCompanionWindows(windows, 72_000_000L + (target ?: 0L), quick)
            val result = read("hd/$name.mp4", plan, deadline)
            assertEquals(882, result.packets)
            assertEquals(882, result.output)
            assertEquals(864, result.raw)
            reads += result
            evidence += selectedHash(plan, result.frames)
            val start = System.nanoTime()
            val offset = estimateStackPictureOffset(anchors, result.frames, quick) { checkDeadline(deadline) }
            scoreNs += System.nanoTime() - start
            assertEquals(name, target, offset?.offsetUs?.roundToLong())
            offset?.offsetUs?.roundToLong()
        }
        checkDeadline(deadline)
        val elapsed = System.nanoTime() - began
        val scored = reads.sumOf { it.frames.size }
        assertEquals(4_896, scored)
        println("DIRECT_AVC_REFERENCE_PARITY packets=594 outputs=594 frames=576 " +
            "packetHash=${reference.packetHash} rawHash=${reference.rawHash} selectedHash=$selected")
        println("DIRECT_AVC_QUICK totalNs=$elapsed nativeNs=${reads.sumOf { it.nativeNs }} " +
            "seekNs=${reads.sumOf { it.seekNs }} demuxNs=${reads.sumOf { it.demuxNs }} " +
            "decodeNs=${reads.sumOf { it.decodeNs }} lumaNs=${reads.sumOf { it.lumaNs }} " +
            "sampleNs=${reads.sumOf { it.sampleNs }} scoreNs=$scoreNs " +
            "packets=${reads.sumOf { it.packets }} outputs=${reads.sumOf { it.output }} scored=$scored " +
            "offsetsUs=${offsets.joinToString(",")} evidence=${evidence.joinToString(",")} " +
            "readWallNs=${reads.joinToString(",") { it.nativeNs.toString() }}")
    }

    @Test fun rejectionControlsRejectConflictsAndOffsetsOutsideQuick() {
        val editDeadline = System.nanoTime() + 45_000_000_000L
        val hd = stackPictureWindows(72_000_000L, quick)
        val reference = read("hd/reference.mp4", hd, editDeadline)
        val edited = read("hd/edited-offsets.mp4", stackPictureCompanionWindows(hd, 72_000_000L, quick), editDeadline)
        assertNull(estimateStackPictureOffset(reference.frames, edited.frames, quick) { checkDeadline(editDeadline) })
        val quickDeadline = System.nanoTime() + 45_000_000_000L
        val small = stackPictureWindows(36_000_000L, quick)
        val quickRef = read("small/reference.mp4", small, quickDeadline)
        val quickLate = read("small/shift-27s.mp4", stackPictureCompanionWindows(small, 63_000_000L, quick), quickDeadline)
        assertNull(estimateStackPictureOffset(quickRef.frames, quickLate.frames, quick) { checkDeadline(quickDeadline) })
        val wideDeadline = System.nanoTime() + 90_000_000_000L
        val wideRef = read("small/reference.mp4", stackPictureWindows(36_000_000L, wide), wideDeadline)
        val wideLate = read("small/shift-27s.mp4", stackPictureWindows(63_000_000L, wide), wideDeadline)
        val far = estimateStackPictureOffset(wideRef.frames, wideLate.frames, wide) { checkDeadline(wideDeadline) }
        assertEquals(27_000_000L, far?.offsetUs?.roundToLong())
        println("DIRECT_AVC_NEGATIVE_CONTROLS=PASS")
    }

    private fun checkDeadline(deadline: Long) = check(System.nanoTime() < deadline) { "Direct AVC scan reached its time limit" }

    private fun read(name: String, windows: List<StackPictureWindow>, deadline: Long): Read {
        checkDeadline(deadline)
        val home = root
        val source = home.resolve(name)
        val hd = name.startsWith("hd/")
        val args = listOf(home.resolve("direct-avc").toString(), source.toString(),
            if (hd) "1920" else "320", if (hd) "1080" else "192") +
            windows.flatMap { listOf(it.startUs.toString(), it.endUs.toString()) }
        val temp = Files.createTempFile(home, "direct-", ".frames")
        try {
            val start = System.nanoTime()
            val process = ProcessBuilder(args).redirectOutput(temp.toFile()).redirectError(ProcessBuilder.Redirect.INHERIT).start()
            if (!process.waitFor((deadline - System.nanoTime()).coerceAtLeast(0), TimeUnit.NANOSECONDS)) {
                process.destroyForcibly()
                error("Direct AVC scan reached its time limit while decoding")
            }
            check(process.exitValue() == 0) { "Direct AVC decode failed for $name" }
            val nativeNs = System.nanoTime() - start
            DataInputStream(Files.newInputStream(temp).buffered()).use { input ->
                return parse(input, windows, deadline).copy(nativeNs = nativeNs)
            }
        } finally {
            Files.deleteIfExists(temp)
        }
    }

    private fun parse(input: DataInputStream, windows: List<StackPictureWindow>, deadline: Long): Read {
        val parseStart = System.nanoTime()
        val frames = ArrayList<StackPictureFrame>()
        val packets = MessageDigest.getInstance("SHA-256")
        val raw = MessageDigest.getInstance("SHA-256")
        val stamp = ByteBuffer.allocate(8)
        val y = ByteArray(STACK_PICTURE_GRID * STACK_PICTURE_GRID)
        val pixels = FloatArray(y.size)
        var inputs = 0
        var outputs = 0
        var rawPictures = 0
        var finished = 0
        var last = Long.MIN_VALUE
        var sampler: StackPictureNearestSampler? = null
        val timing = linkedMapOf('S' to -1L, 'R' to -1L, 'C' to -1L, 'L' to -1L)
        while (true) {
            checkDeadline(deadline)
            val tag = input.readUnsignedByte().toChar()
            val value = input.readLong()
            when (tag) {
                'W' -> {
                    check(sampler == null && value == finished.toLong() && finished < windows.size)
                    sampler = StackPictureNearestSampler(30, windows[finished].endUs) { time, grid ->
                        stackPictureFrame(time, grid)?.let(frames::add)
                    }
                    last = Long.MIN_VALUE
                }
                'P' -> {
                    check(sampler != null)
                    packets.update(stamp.putLong(0, value).array())
                    inputs++
                }
                'D' -> {
                    check(sampler != null && value > last)
                    last = value
                    outputs++
                }
                'F' -> {
                    val window = windows[finished]
                    check(value == last && value in window.startUs until window.endUs)
                    input.readFully(y)
                    raw.update(stamp.putLong(0, value).array())
                    raw.update(y)
                    for (i in y.indices) pixels[i] = (y[i].toInt() and 255).toFloat()
                    requireNotNull(sampler).offer(value, pixels)
                    rawPictures++
                }
                'E' -> {
                    check(value == finished.toLong())
                    requireNotNull(sampler).finish()
                    sampler = null
                    finished++
                }
                'S', 'R', 'C', 'L' -> {
                    check(finished == windows.size && value >= 0 && timing[tag] == -1L)
                    timing[tag] = value
                }
                'Z' -> {
                    check(finished == windows.size && sampler == null && value == 0L)
                    check(timing.values.all { it >= 0 } && input.read() == -1)
                    break
                }
                else -> error("Invalid native picture receipt")
            }
        }
        check(frames.isNotEmpty() && frames.size <= rawPictures && rawPictures <= outputs && outputs <= inputs)
        return Read(frames, inputs, outputs, rawPictures, hex(packets), hex(raw), 0, System.nanoTime() - parseStart,
            timing.getValue('S'), timing.getValue('R'), timing.getValue('C'), timing.getValue('L'))
    }

    private fun selectedHash(windows: List<StackPictureWindow>, frames: List<StackPictureFrame>): String {
        val hash = MessageDigest.getInstance("SHA-256")
        hash.update(windows.toString().toByteArray(Charsets.UTF_8))
        val bytes = ByteBuffer.allocate(16 + STACK_PICTURE_GRID * STACK_PICTURE_GRID * 4)
        for (frame in frames) {
            bytes.clear()
            bytes.putLong(frame.timeUs).putLong(frame.edges)
            frame.pixels.forEach { bytes.putFloat(it) }
            hash.update(bytes.array())
        }
        return hex(hash)
    }

    private fun hex(digest: MessageDigest) = digest.digest().joinToString("") { "%02x".format(it.toInt() and 255) }
}
GA_DIRECT_AVC_JVM_END */

/* GA_DIRECT_AVC_CADENCE_BEGIN
    @Test fun mixedCadenceUsesOnlyDecodedPicturesAndTimestamps() {
        val start = System.nanoTime()
        val deadline = start + 45_000_000_000L
        val windows = stackPictureWindows(72_000_000L, quick)
        assertEquals(3, windows.size)
        val reference = read("hd/cadence-0.mp4", windows, deadline)
        val anchors = requireNotNull(prepareStackPictureReference(reference.frames) { checkDeadline(deadline) })
        val plans = stackPictureCompanionWindows(windows, 72_000_000L, quick)
        // Every companion uses the same windows; no expected delay or generator data enters scoring.
        for (id in 1..5) {
            val result = read("hd/cadence-$id.mp4", plans, deadline)
            val match = estimateStackPictureOffset(anchors, result.frames, quick) { checkDeadline(deadline) }
            println("CADENCE_SCORE id=$id offsetUs=${match?.offsetUs?.roundToLong()} " +
                "packets=${result.packets} outputs=${result.output} raw=${result.raw} " +
                "scored=${result.frames.size} hash=${selectedHash(plans, result.frames)}")
        }
        checkDeadline(deadline)
        println("CADENCE_REFERENCE packets=${reference.packets} outputs=${reference.output} raw=${reference.raw} " +
            "scored=${reference.frames.size} anchors=${anchors.totals.joinToString(",")} " +
            "hash=${selectedHash(windows, reference.frames)} totalNs=${System.nanoTime() - start}")
    }
GA_DIRECT_AVC_CADENCE_END */

/* GA_DIRECT_AVC_CUT_BOUNDS_BEGIN
    private data class CutEstimate(val us: Long?, val status: String, val counts: IntArray = IntArray(3),
                                   val low: Long? = null, val high: Long? = null)

    private fun cutBounds(primary: List<StackPictureFrame>, other: List<StackPictureFrame>,
                          windows: List<StackPictureWindow>, initial: Long?, deadline: Long): CutEstimate {
        if (initial == null) return CutEstimate(null, "original-rejection")
        fun period(frames: List<StackPictureFrame>): Long {
            val steps = frames.zipWithNext { a, b -> b.timeUs - a.timeUs }.filter { it in 1..125_000 }.sorted()
            return steps[steps.size / 2]
        }
        val rp = period(primary)
        val cp = period(other)
        if (kotlin.math.abs(rp - cp) <= 2_000) return CutEstimate(initial, "original-cadence")
        fun similarity(a: StackPictureFrame, b: StackPictureFrame): Float {
            var dot = 0f
            for (i in a.pixels.indices) dot += a.pixels[i] * b.pixels[i]
            return dot
        }
        // An abrupt, persistent picture change: two stable images on each side, no seek gaps or fades.
        fun cuts(frames: List<StackPictureFrame>, step: Long) = (2 until frames.size - 1).filter { i ->
            (i - 1..i + 1).all { j -> frames[j].timeUs - frames[j - 1].timeUs in step / 2..step * 3 / 2 } &&
                similarity(frames[i-1], frames[i]) < .50f &&
                similarity(frames[i-2], frames[i-1]) >= .98f && similarity(frames[i], frames[i+1]) >= .98f
        }
        val targets = cuts(other, cp)
        val used = HashSet<Int>()
        val counts = IntArray(windows.size)
        var low = Long.MIN_VALUE
        var high = Long.MAX_VALUE
        for (i in cuts(primary, rp)) {
            checkDeadline(deadline)
            val region = windows.indexOfFirst { primary[i-1].timeUs >= it.startUs && primary[i].timeUs < it.endUs }
            if (region < 0) continue
            val matches = targets.filter { j ->
                kotlin.math.abs(other[j].timeUs - primary[i].timeUs - initial) <= 2 * maxOf(rp, cp) &&
                    similarity(primary[i-1], other[j-1]) >= .94f && similarity(primary[i], other[j]) >= .94f
            }
            if (matches.isEmpty()) continue
            if (matches.size != 1 || !used.add(matches.single())) return CutEstimate(null, "ambiguous", counts)
            val j = matches.single()
            // Each event happened strictly after the old PTS and no later than the new PTS.
            low = maxOf(low, other[j-1].timeUs - primary[i].timeUs)
            high = minOf(high, other[j].timeUs - primary[i-1].timeUs)
            counts[region]++
        }
        if (counts.any { it < 6 }) return CutEstimate(null, "unsupported", counts)
        if (low >= high) return CutEstimate(null, "conflict", counts, low, high)
        if (high - low > minOf(rp, cp)) return CutEstimate(null, "too-wide", counts, low, high)
        return CutEstimate((low + high) / 2, "bounded", counts, low, high)
    }

    @Test fun independentCutIntervalsRefineOnlyAcceptedPictures() {
        val windows = stackPictureWindows(72_000_000L, quick)
        val plans = stackPictureCompanionWindows(windows, 72_000_000L, quick)
        for (family in listOf("cadence", "holdout")) {
            val start = System.nanoTime()
            val deadline = start + 45_000_000_000L
            val ref = read("hd/$family-0.mp4", windows, deadline)
            val anchors = requireNotNull(prepareStackPictureReference(ref.frames) { checkDeadline(deadline) })
            val refHash = selectedHash(windows, ref.frames)
            for (id in 1..5) {
                val read = read("hd/$family-$id.mp4", plans, deadline)
                val coarse = estimateStackPictureOffset(anchors, read.frames, quick) { checkDeadline(deadline) }
                    ?.offsetUs?.roundToLong()
                val before = System.nanoTime()
                val fit = cutBounds(ref.frames, read.frames, windows, coarse, deadline)
                val fitNs = System.nanoTime() - before
                println("CUT_SCORE family=$family id=$id original=$coarse offsetUs=${fit.us} status=${fit.status} " +
                    "low=${fit.low} high=${fit.high} cuts=${fit.counts.joinToString(",")} fitNs=$fitNs " +
                    "packets=${read.packets} outputs=${read.output} raw=${read.raw} scored=${read.frames.size} " +
                    "hash=${selectedHash(plans, read.frames)}")
                if (family == "cadence" && id == 2) {
                    val middle = plans[1]
                    val changed = read.frames.map { frame -> if (frame.timeUs in middle.startUs until middle.endUs)
                        frame.copy(timeUs = frame.timeUs + 55_000L) else frame }
                    val absent = read.frames.filterNot { it.timeUs in middle.startUs until middle.endUs }
                    assertEquals("conflict", cutBounds(ref.frames, changed, windows, 0L, deadline).status)
                    assertEquals("unsupported", cutBounds(ref.frames, absent, windows, 0L, deadline).status)
                    assertEquals("original-rejection", cutBounds(ref.frames, read.frames, windows, null, deadline).status)
                    println("CUT_CHALLENGES=PASS")
                }
            }
            checkDeadline(deadline)
            println("CUT_REFERENCE family=$family packets=${ref.packets} outputs=${ref.output} raw=${ref.raw} " +
                "scored=${ref.frames.size} hash=$refHash totalNs=${System.nanoTime()-start}")
        }
    }
GA_DIRECT_AVC_CUT_BOUNDS_END */

/* GA_DIRECT_AVC_EDIT_MIX_BEGIN
    @Test fun qualifyNewEditsWithTheUnchangedCutEstimator() {
        val windows = stackPictureWindows(72_000_000L, quick)
        val plans = stackPictureCompanionWindows(windows, 72_000_000L, quick)
        for ((group, size) in listOf(6, 2, 2).withIndex()) {
            val start = System.nanoTime()
            val deadline = start + 45_000_000_000L
            val ref = read("hd/editmix-$group-0.mp4", windows, deadline)
            val anchors = prepareStackPictureReference(ref.frames) { checkDeadline(deadline) }
            for (id in 1 until size) {
                val other = read("hd/editmix-$group-$id.mp4", plans, deadline)
                val coarse = anchors?.let {
                    estimateStackPictureOffset(it, other.frames, quick) { checkDeadline(deadline) }
                }?.offsetUs?.roundToLong()
                val fit = cutBounds(ref.frames, other.frames, windows, coarse, deadline)
                println("EDIT_SCORE group=$group id=$id original=$coarse offsetUs=${fit.us} status=${fit.status} " +
                    "low=${fit.low} high=${fit.high} cuts=${fit.counts.joinToString(",")} " +
                    "packets=${other.packets} outputs=${other.output} raw=${other.raw} scored=${other.frames.size} " +
                    "hash=${selectedHash(plans, other.frames)}")
            }
            checkDeadline(deadline)
            println("EDIT_REFERENCE group=$group packets=${ref.packets} outputs=${ref.output} raw=${ref.raw} " +
                "scored=${ref.frames.size} hash=${selectedHash(windows, ref.frames)} totalNs=${System.nanoTime()-start}")
        }
    }
GA_DIRECT_AVC_EDIT_MIX_END */

/* GA_DIRECT_AVC_SOFT_MATCH_BEGIN
    private data class Ramp(val old: StackPictureFrame, val new: StackPictureFrame, val times: DoubleArray)
    private data class SoftFit(val us: Long?, val reason: String, val counts: IntArray = IntArray(3),
                               val holdError: Long = -1L)

    private fun softFit(primary: List<StackPictureFrame>, other: List<StackPictureFrame>,
                        windows: List<StackPictureWindow>, original: Long?, hard: CutEstimate, deadline: Long): SoftFit {
        if (original == null) return SoftFit(null, "hard-original-rejection")
        if (hard.status != "unsupported" || hard.counts.any { it != 0 })
            return SoftFit(hard.us, "hard-" + hard.status)
        fun dot(a: StackPictureFrame, b: StackPictureFrame): Double {
            var total = 0.0
            for (i in a.pixels.indices) total += a.pixels[i] * b.pixels[i]
            return total
        }
        fun middle(values: List<Double>): Double {
            val s = values.sorted()
            return (s[(s.size-1)/2] + s[s.size/2]) / 2
        }
        fun cadence(frames: List<StackPictureFrame>): Long? {
            val intervals = frames.zipWithNext { a,b -> b.timeUs-a.timeUs }.filter { it in 1..125_000 }.sorted()
            return intervals.getOrNull(intervals.size/2)
        }
        fun ramps(frames: List<StackPictureFrame>, step: Long): List<Ramp> {
            fun ramp(left: Int, right: Int): Ramp? {
                if (left < 0 || right > frames.lastIndex || frames[right].timeUs-frames[left].timeUs !in 120_000..850_000 ||
                    (left+1..right).any { frames[it].timeUs-frames[it-1].timeUs !in step/2..step*3/2 }) return null
                val a = frames[left]
                val b = frames[right]
                val span = 1.0-dot(a,b)
                if (span < .45 || dot(a,frames[left+1]) < .985 || dot(b,frames[right-1]) < .985) return null
                val p = (left..right).map { .5 + .5*(dot(frames[it],b)-dot(frames[it],a))/span }
                if (p.count { it in .06.. .94 } < 3 || p.zipWithNext().any { (x,y) -> y-x !in -.025.. .53 }) return null
                val times = DoubleArray(3)
                for (q in times.indices) {
                    val v = .25*(q+1)
                    val j = (1 until p.size).singleOrNull { p[it-1] < v && p[it] >= v } ?: return null
                    val t = frames[left+j-1].timeUs
                    times[q] = t+(frames[left+j].timeUs-t)*(v-p[j-1])/(p[j]-p[j-1])
                }
                return Ramp(a,b,times)
            }
            val result = ArrayList<Ramp>()
            var last = -1
            for (i in 1 until frames.size) {
                if (i % 32 == 0) checkDeadline(deadline)
                if (frames[i].timeUs-frames[i-1].timeUs !in step/2..step*3/2) { last = -1; continue }
                if (dot(frames[i],frames[i-1]) < .997) continue
                if (last >= 1 && i-last >= 4) ramp(last-2, i+2)?.let(result::add)
                last = i
            }
            return result
        }
        val matched = List(windows.size) { ArrayList<Double>() }
        val counts = IntArray(windows.size)
        val rp = cadence(primary) ?: return SoftFit(null,"soft-unsupported",counts)
        val cp = cadence(other) ?: return SoftFit(null,"soft-unsupported",counts)
        val candidates = ramps(other, cp)
        val used = HashSet<Long>()
        for (a in ramps(primary, rp)) {
            checkDeadline(deadline)
            val region = windows.indexOfFirst { a.old.timeUs >= it.startUs && a.new.timeUs < it.endUs }
            if (region < 0) continue
            // Check all visually plausible copies within Quick, not just those near the coarse answer.
            val matches = candidates.filter { kotlin.math.abs(it.times[1]-a.times[1]) <= quick.maxShiftUs &&
                dot(a.old,it.old) >= .94 && dot(a.new,it.new) >= .94 }
            if (matches.isEmpty()) continue
            if (matches.size != 1 || !used.add(matches.single().old.timeUs)) return SoftFit(null,"soft-ambiguous",counts)
            val b = matches.single()
            val shifts = a.times.indices.map { b.times[it]-a.times[it] }
            if (shifts.max()-shifts.min() > 8_000) return SoftFit(null,"soft-shape-conflict",counts)
            val center = middle(shifts)
            if (kotlin.math.abs(center-original) > 2 * maxOf(rp,cp)) return SoftFit(null,"soft-time-conflict",counts)
            matched[region].add(center)
            counts[region]++
        }
        if (counts.any { it < 6 }) return SoftFit(null,"soft-unsupported",counts)
        val estimate = middle(matched.map { events -> middle(events.filterIndexed { i,_ -> i % 2 == 0 }) })
        val hold = matched.maxOf { events -> events.filterIndexed { i,_ -> i % 2 == 1 }.maxOf { kotlin.math.abs(it-estimate) } }
        if (matched.any { events -> events.any { kotlin.math.abs(it-estimate) > 6_000 } } ||
            kotlin.math.abs(estimate) > quick.maxShiftUs) return SoftFit(null,"soft-inconsistent",counts,hold.roundToLong())
        return SoftFit(estimate.roundToLong(),"gradual",counts,hold.roundToLong())
    }

    @Test fun gradualWitnessesUseOnlyDecodedPicturesAndHoldOutAlternateEvents() {
        val windows = stackPictureWindows(72_000_000L, quick)
        val plans = stackPictureCompanionWindows(windows, 72_000_000L, quick)
        for ((group, size) in listOf(6, 2, 2, 6).withIndex()) {
            val start = System.nanoTime()
            val deadline = start + 45_000_000_000L
            val ref = read("hd/editmix-$group-0.mp4", windows, deadline)
            val anchors = prepareStackPictureReference(ref.frames) { checkDeadline(deadline) }
            for (id in 1 until size) {
                val other = read("hd/editmix-$group-$id.mp4", plans, deadline)
                val coarse = anchors?.let { estimateStackPictureOffset(it, other.frames, quick) { checkDeadline(deadline) } }
                    ?.offsetUs?.roundToLong()
                val hard = cutBounds(ref.frames, other.frames, windows, coarse, deadline)
                val t = System.nanoTime()
                val fit = softFit(ref.frames, other.frames, windows, coarse, hard, deadline)
                println("SOFT_SCORE group=$group id=$id original=$coarse hard=${hard.us} hardStatus=${hard.status} " +
                    "us=${fit.us} reason=${fit.reason} events=${fit.counts.joinToString(",")} holdError=${fit.holdError} " +
                    "fitNs=${System.nanoTime()-t} packets=${other.packets} outputs=${other.output} raw=${other.raw} " +
                    "scored=${other.frames.size} hash=${selectedHash(plans, other.frames)}")
                fun challenge(label: String, source: List<StackPictureFrame>, seed: Long?, prior: CutEstimate) {
                    val check = softFit(ref.frames, source, windows, seed, prior, deadline)
                    println("SOFT_GUARD label=$label us=${check.us} reason=${check.reason}")
                }
                if (group == 2) {
                    val absent = other.frames.filterNot { it.timeUs in plans[1].startUs until plans[1].endUs }
                    challenge("missing-region", absent, coarse, hard)
                    challenge("declined-coarse", other.frames, null, CutEstimate(null,"original-rejection"))
                    challenge("declined-hard", other.frames, coarse, CutEstimate(null,"conflict"))
                }
                if (group == 3 && (id == 4 || id == 5)) {
                    // Counterfactual: if a bad coarse hypothesis passed, could the new step still reject it?
                    challenge(if (id == 4) "same-midpoint" else "changed-region", other.frames, 20_000L, CutEstimate(null,"unsupported"))
                }
            }
            checkDeadline(deadline)
            println("SOFT_REFERENCE group=$group packets=${ref.packets} outputs=${ref.output} raw=${ref.raw} " +
                "scored=${ref.frames.size} hash=${selectedHash(windows, ref.frames)} totalNs=${System.nanoTime()-start}")
        }
    }
GA_DIRECT_AVC_SOFT_MATCH_END */

/* GA_DIRECT_AVC_ANDROID_IMPORTS_BEGIN
import android.os.Build
import android.os.ParcelFileDescriptor
import android.os.Process
import android.util.Log
import androidx.test.platform.app.InstrumentationRegistry
import com.local.listentomusic.model.MediaFile
import com.local.listentomusic.model.MediaKind
import java.io.File
import kotlinx.coroutines.delay
import kotlinx.coroutines.runBlocking
GA_DIRECT_AVC_ANDROID_IMPORTS_END */

/* GA_DIRECT_AVC_ANDROID_PLAYBACK_BEGIN
    private val instrumentation = InstrumentationRegistry.getInstrumentation()
    private val executable = "/data/local/tmp/ga-direct-avc"

    private fun emit(message: String) { Log.i("GA-DirectAvc", message) }

    @Test fun allSixWhileNativeVideoPlays(): Unit = runBlocking {
        checkHost()
        val file = File.createTempFile("ga-direct-playback-", ".mp4", instrumentation.targetContext.cacheDir)
        try {
            instrumentation.context.assets.open("ga-cloud-picture/hd/playback.mp4").use { input ->
                file.outputStream().use { output -> input.copyTo(output) }
            }
            val playback = CloudPictureProbeTest.PlaybackProbe(
                MediaFile(file.path, file.name, 72_000, file.length(), file.lastModified(), MediaKind.VIDEO)
            )
            try {
                playback.start()
                delay(500)
                val idleStart = playback.snapshot()
                delay(2_000)
                val scanStart = playback.snapshot()
                emit("DIRECT_AVC_ANDROID_BEGIN pid=${Process.myPid()} source=1920x1080")
                allSixUseTheSameEvidenceBudgetAndMatcher()
                val after = playback.snapshot()
                emit("DIRECT_AVC_PLAYBACK pid=${Process.myPid()} source=1920x1080 " +
                    scanStart.reportSince(idleStart, "idle") + " " + after.reportSince(scanStart, "scan"))
            } finally {
                playback.close()
            }
        } finally {
            file.delete()
        }
    }

    private fun checkHost() {
        check(InstrumentationRegistry.getArguments().getString("gaCloudPicture") == "generated-only" &&
            Build.VERSION.SDK_INT == 36 && Build.SUPPORTED_ABIS.firstOrNull() == "x86_64" &&
            Build.HARDWARE.startsWith("ranchu")) { "Only the hosted synthetic AVD is supported" }
    }
GA_DIRECT_AVC_ANDROID_PLAYBACK_END */

/* GA_DIRECT_AVC_ANDROID_READER_BEGIN
    private fun read(name: String, windows: List<StackPictureWindow>, deadline: Long): Read {
        checkHost()
        check(Regex("(hd|small)/[a-z0-9-]+\\.mp4").matches(name))
        checkDeadline(deadline)
        val hd = name.startsWith("hd/")
        val dimensions = if (hd) "1920 1080" else "320 192"
        val times = windows.joinToString(" ") { "${it.startUs} ${it.endUs}" }
        val began = System.nanoTime()
        val timeoutSeconds = ((deadline - began + 999_999_999L) / 1_000_000_000L).coerceIn(1, 90)
        // Read only generated fixtures owned by the isolated runner's shell.
        val command = "timeout -s KILL $timeoutSeconds $executable/direct-avc $executable/$name $dimensions $times"
        val fd = instrumentation.uiAutomation.executeShellCommand(command)
        DataInputStream(ParcelFileDescriptor.AutoCloseInputStream(fd).buffered()).use { input ->
            val result = parse(input, windows, deadline)
            checkDeadline(deadline)
            // parse time includes waiting on native output; it is not additive.
            return result.copy(nativeNs = System.nanoTime() - began)
        }
    }

GA_DIRECT_AVC_ANDROID_READER_END */

/* GA_DIRECT_AVC_STACK_TEST_BEGIN
package com.local.listentomusic.playback

import android.content.ContentValues
import android.content.Intent
import android.media.MediaExtractor
import android.media.MediaFormat
import android.net.Uri
import android.os.Build
import android.os.Environment
import android.os.Handler
import android.os.HandlerThread
import android.os.ParcelFileDescriptor
import android.os.Process
import android.os.SystemClock
import android.os.Trace
import android.provider.MediaStore
import android.util.Log
import android.view.FrameMetrics
import android.view.Window
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.semantics.SemanticsActions
import androidx.compose.ui.semantics.SemanticsProperties
import androidx.compose.ui.test.SemanticsNodeInteraction
import androidx.compose.ui.test.assertIsDisplayed
import androidx.compose.ui.test.assertIsEnabled
import androidx.compose.ui.test.assertIsNotEnabled
import androidx.compose.ui.test.assertIsSelected
import androidx.compose.ui.test.assertTextContains
import androidx.compose.ui.test.click
import androidx.compose.ui.test.junit4.v2.createEmptyComposeRule
import androidx.compose.ui.test.onAllNodesWithContentDescription
import androidx.compose.ui.test.onAllNodesWithText
import androidx.compose.ui.test.onNodeWithContentDescription
import androidx.compose.ui.test.onNodeWithTag
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.performClick
import androidx.compose.ui.test.performScrollTo
import androidx.compose.ui.test.performScrollToKey
import androidx.compose.ui.test.performSemanticsAction
import androidx.compose.ui.test.performTouchInput
import androidx.compose.ui.test.swipeUp
import androidx.lifecycle.ViewModelProvider
import androidx.media3.common.PlaybackException
import androidx.media3.common.Player
import androidx.media3.common.util.UnstableApi
import androidx.media3.exoplayer.ExoPlayer
import androidx.test.core.app.ActivityScenario
import androidx.test.platform.app.InstrumentationRegistry
import com.local.listentomusic.MainActivity
import com.local.listentomusic.MainViewModel
import com.local.listentomusic.data.AppBackgroundMode
import com.local.listentomusic.data.AppLanguage
import com.local.listentomusic.data.AppPreferences
import com.local.listentomusic.data.BackgroundScaleMode
import com.local.listentomusic.data.FloatingWindowMode
import com.local.listentomusic.model.MediaFile
import com.local.listentomusic.model.MediaKind
import com.local.listentomusic.ui.ListScrollBudget
import com.local.listentomusic.ui.components.VideoSurfaceOwner
import java.io.DataInputStream
import java.io.DataOutputStream
import java.io.File
import java.security.MessageDigest
import java.util.concurrent.FutureTask
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicLong
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.collect
import kotlinx.coroutines.launch
import kotlinx.coroutines.runBlocking
import org.junit.Rule
import org.junit.Test

@androidx.annotation.OptIn(UnstableApi::class)
class CloudDirectAvcStackTest {
    @get:Rule val compose = createEmptyComposeRule()
    private val instrumentation = InstrumentationRegistry.getInstrumentation()
    private val context = instrumentation.targetContext
    private val owned = mutableListOf<Uri>()
    private val tag = "GA-DirectAvcStack"

    private class SwipeDecodeGate {
        val ready = AtomicBoolean()
        val release = CompletableDeferred<Unit>()
        val firstDuringScroll = AtomicInteger()
        val duringScroll = AtomicInteger()
    }

    @Test fun quickReviewAndApplyInMainActivity() {
        check(InstrumentationRegistry.getArguments().getString("gaCloudPicture") == "generated-only" &&
            Build.HARDWARE == "ranchu" && Build.SUPPORTED_ABIS.first() == "x86_64" && Build.VERSION.SDK_INT == 36)
        val args = InstrumentationRegistry.getArguments()
        val arm = args.getString("gaStackJankArm")
        val scanArm = args.getString("gaStackScanArm")
        val surfaceArm = args.getString("gaStackSurfaceArm")
        val staleArm = args.getString("gaStackStaleReview")
        val steadyArm = args.getString("gaStackSteady")
        val cutUi = args.getString("gaStackCutBounds") == "true"
        val fadeUi = args.getString("gaStackSoftMatch") == "true"
        val traceStack = args.getString("gaStackTrace") == "true"
        val controls = args.getString("gaStackControls") == "true" || surfaceArm != null
        check(arm == null || arm in setOf("close", "apply"))
        check(scanArm == null || (arm == null && scanArm in setOf("decode", "replay")))
        check(surfaceArm == null || surfaceArm in setOf("detach", "hold"))
        check(!controls || (arm == null && scanArm == null))
        check(staleArm == null || (arm == null && scanArm == null && !controls &&
            staleArm in setOf("paths-only-source", "guarded-source", "guarded-primary")))
        check(!traceStack || (arm == "apply" && Trace.isEnabled()))
        check(steadyArm == null || (steadyArm in setOf("play", "quick") && arm == null &&
            scanArm == null && !controls && staleArm == null && !traceStack))
        check(!(cutUi && fadeUi))
        check(!(cutUi || fadeUi) || (arm == null && scanArm == null && steadyArm == null && staleArm == null && !controls && !traceStack))
        val measureJank = arm != null || scanArm != null || steadyArm != null || cutUi || fadeUi
        val settleMs = if (measureJank) 5_000L else 2_000L
        if (arm != null) Log.i(tag, "STACK_JANK_ARM arm=$arm pid=${Process.myPid()}")
        if (scanArm != null) Log.i(tag, "STACK_SCAN_ARM arm=$scanArm pid=${Process.myPid()}")
        if (surfaceArm != null) Log.i(tag, "STACK_SURFACE_ARM arm=$surfaceArm pid=${Process.myPid()}")
        if (staleArm != null) Log.i(tag, "STACK_REVIEW_ARM arm=$staleArm pid=${Process.myPid()}")
        if (steadyArm != null) Log.i(tag, "STACK_STEADY_ARM arm=$steadyArm pid=${Process.myPid()}")
        val replayFile = context.cacheDir.resolve("ga-direct-avc-scan-control-v1.bin")
        // Read in a fresh process before the activity and all timed windows.
        val replay = if (scanArm == "replay") loadReplay(replayFile) else emptyList()
        val prefs = AppPreferences(context)
        val previous = runBlocking {
            val saved = prefs.current()
            prefs.setAppLanguage(AppLanguage.ENGLISH)
            prefs.setBackgroundMode(AppBackgroundMode.CURRENT_VIDEO)
            prefs.setBackgroundScaleMode(BackgroundScaleMode.CROP)
            prefs.setResumePlayback(false)
            prefs.setAutoPictureInPicture(false)
            prefs.setFloatingWindowMode(FloatingWindowMode.NONE)
            saved
        }
        var reviewApply: (() -> Unit)? = null
        try {
            CloudDirectStackProbe.holdStackScrollVideo = surfaceArm == "hold"
            CloudDirectStackProbe.pathsOnlyReviewControl = staleArm == "paths-only-source"
            if (staleArm != null) CloudDirectStackProbe.reviewApplyObserver = { reviewApply = it }
            val specs = if (fadeUi) (0..5).map { "editmix-3-$it" to 72_000L }
            else if (cutUi) listOf(0, 1, 2, 5, 3, 4).map { "cadence-$it" to 72_000L }
            else listOf("reference" to 72_000L, "shift-500ms" to 72_500L, "shift-250ms" to 72_250L,
                "unrelated" to 72_000L, "shift-1000ms" to 73_000L, "shift-1500ms" to 73_500L)
            val files = specs.map { (name, ms) -> fixture("$name.mp4", ms) }
            val primary = files.first()
            val companions = files.drop(1)
            val unmatched = if (fadeUi) files[4] else files[3]
            val expected = if (fadeUi) listOf(132.0, 24_225.0, -17_676.0, null, null)
                else if (cutUi) listOf(0.0, 0.0, null, 20_833.0, -20_833.0)
                else listOf(500_000.0, 250_000.0, null, 1_000_000.0, 1_500_000.0)
            val matchedCount = expected.count { it != null }
            val applied = if (fadeUi) listOf(null, 132.0, 24_225.0, -17_676.0, 125_000.0, -75_000.0)
                else if (cutUi) listOf(null, 0.0, 0.0, 125_000.0, 20_833.0, -20_833.0)
                else listOf(null, 500_000.0, 250_000.0, 125_000.0, 1_000_000.0, 1_500_000.0)
            fun offsets() = StackPlayback.state.value.slots.map { it.alignmentOffsetUs }
            ActivityScenario.launch(MainActivity::class.java).use { scenario ->
                lateinit var window: Window
                lateinit var app: MainViewModel
                scenario.onActivity {
                    window = it.window
                    app = ViewModelProvider(it)[MainViewModel::class.java]
                }
                check(context.checkSelfPermission(android.Manifest.permission.POST_NOTIFICATIONS) ==
                    android.content.pm.PackageManager.PERMISSION_DENIED)
                val power = context.getSystemService(android.os.PowerManager::class.java)
                val lock = context.getSystemService(android.app.KeyguardManager::class.java)
                try {
                    compose.waitUntil(timeoutMillis = 12_000) {
                        power?.isInteractive == true && lock?.isKeyguardLocked == false &&
                            onMain { window.decorView.hasWindowFocus() } &&
                            compose.onAllNodesWithContentDescription("Stack")
                                .fetchSemanticsNodes(atLeastOneRootRequired = false).size == 1
                    }
                } catch (failure: Exception) {
                    val rootPackage = instrumentation.uiAutomation.rootInActiveWindow?.packageName
                    Log.i(tag, "STACK_AVC_FOREGROUND interactive=${power?.isInteractive} " +
                        "locked=${lock?.isKeyguardLocked} state=${scenario.state} " +
                        "focus=${onMain { window.decorView.hasWindowFocus() }} root=$rootPackage")
                    throw failure
                }
                Log.i(tag, "STACK_AVC_FOREGROUND confirmed=true notification=denied")
                val tab = compose.onNodeWithContentDescription("Stack").assertIsDisplayed()
                tab.performClick()
                // The pager uses a Compose animation. Do not freeze it with a
                // wall-clock-only wait while it still reserves Library's surface.
                val emptyStack = "0 / ${StackPlayback.MAX_TRACKS}"
                compose.waitUntil(timeoutMillis = 12_000) {
                    compose.onAllNodesWithText(emptyStack).fetchSemanticsNodes(atLeastOneRootRequired = false).size == 1 &&
                        CloudDirectStackProbe.primary != null && StackPlayback.startCommand != null &&
                        app.settings.value.backgroundMode == AppBackgroundMode.CURRENT_VIDEO
                }
                tab.assertIsSelected()
                compose.onNodeWithText(emptyStack).assertIsDisplayed()
                Log.i(tag, "STACK_AVC_TAB selected=true backgroundMode=${app.settings.value.backgroundMode}")
                val player = requireNotNull(CloudDirectStackProbe.primary)
                onMain {
                    check(StackPlayback.start(files))
                    StackPlayback.setLoop(true)
                }
                fun playingAll() = onMain {
                    val state = StackPlayback.state.value
                    state.runningTracks == 6 && state.slots.none { it.error != null } &&
                        state.primaryPath == primary.path && !state.synchronizing &&
                        player.isPlaying && player.currentMediaItem?.mediaId == primary.path &&
                        VideoSurfaceOwner.state.value.owner == "BACKGROUND" && VideoSurfaceOwner.state.value.firstFrame
                }
                try {
                    compose.waitUntil(timeoutMillis = 20_000) { playingAll() }
                } catch (failure: Exception) {
                    onMain {
                        val session = StackPlayback.state.value
                        val lease = VideoSurfaceOwner.state.value
                        Log.i(tag, "STACK_AVC_STARTUP tracks=${session.runningTracks} slots=${session.slots.size} " +
                            "errors=${session.slots.count { it.error != null }} gated=${session.synchronizing} " +
                            "ready=${player.playbackState} playing=${player.isPlaying} error=${player.playerError?.errorCodeName} " +
                            "owner=${lease.owner} expected=${VideoSurfaceOwner.expectedOwner} firstFrame=${lease.firstFrame} " +
                            "modelStack=${app.playback.value.stackCount} video=${app.playback.value.isVideo} " +
                            "reserved=${PlayerWindowVisibility.dockSurfaceReserved.value}")
                    }
                    throw failure
                }
                // An unrelated clip must keep an existing, nonzero offset after Apply.
                onMain { StackPlayback.setOffsets(if (fadeUi)
                    mapOf(companions[0].path to 60L, companions[1].path to -60L,
                        unmatched.path to 125L, companions.last().path to -75L)
                    else if (cutUi)
                    mapOf(companions[0].path to 60L, companions[1].path to -60L, unmatched.path to 125L)
                    else mapOf(unmatched.path to 125L)) }
                val seeded = if (fadeUi) listOf(null, 60_000.0, -60_000.0, null, 125_000.0, -75_000.0)
                    else if (cutUi) listOf(null, 60_000.0, -60_000.0, 125_000.0, null, null)
                    else listOf(null, null, null, 125_000.0, null, null)
                await("Fixture offsets applied and group ready") { offsets() == seeded && playingAll() }
                val original = offsets()
                check(original == seeded)
                if (cutUi) Log.i(tag, "STACK_CUT_SEED us=${original.us()}")
                if (fadeUi) {
                    val fps = onMain { requireNotNull(player.videoFormat).frameRate }
                    check(kotlin.math.abs(fps - 30f) < .1f)
                    Log.i(tag, "STACK_FADE_SEED us=${original.us()} playbackFps=$fps")
                }
                val reader = CloudDirectAvcAndroidTest()
                val deadline = AtomicLong()
                val reads = mutableListOf<CloudDirectAvcAndroidTest.Read>()
                val hashes = mutableListOf<String>()
                val suppliedAt = mutableListOf<Long>()
                var liveReads = 0
                val steadyReadStarts = AtomicInteger()
                val nativeTake = AtomicInteger()
                val decoded = AtomicInteger()
                val swipeGate = if (surfaceArm != null) SwipeDecodeGate() else null
                if (controls) reader.onStackOutput = {
                    val output = decoded.incrementAndGet()
                    if (swipeGate != null && swipeGate.release.isCompleted && ListScrollBudget.scrolling.value) {
                        swipeGate.firstDuringScroll.compareAndSet(0, output)
                        swipeGate.duringScroll.incrementAndGet()
                    }
                }
                CloudDirectStackProbe.read = { file, reference ->
                    val index = files.indexOfFirst { it.path == file.path && it.sourcePath == file.sourcePath }
                    check(index == reads.size && index in files.indices && file.clipStartMs == 0L && file.clipEndMs == null) {
                        "Non-fixture or unexpected Stack analysis order"
                    }
                    // Same measured video-track duration, verified when importing the bytes.
                    val durationUs = specs[index].second * 1_000L
                    val windows = if (reference == null) stackPictureWindows(durationUs, StackPictureSearch.QUICK)
                        else stackPictureCompanionWindows(reference, durationUs, StackPictureSearch.QUICK)
                    val input = if (scanArm == "replay") {
                        val saved = replay[index]
                        val start = System.nanoTime()
                        // Same scorer input and per-take wait, without running the native reader.
                        delay((saved.nativeNs + 999_999L) / 1_000_000L)
                        check(System.nanoTime() < deadline.get())
                        saved.copy(nativeNs = System.nanoTime() - start)
                    } else {
                        if (index == 1 && swipeGate != null && !swipeGate.release.isCompleted) {
                            check(decoded.get() == 594 && nativeTake.get() == 0)
                            swipeGate.ready.set(true)
                            swipeGate.release.await()
                        }
                        liveReads++
                        if (steadyArm != null) steadyReadStarts.incrementAndGet()
                        if (controls) nativeTake.set(liveReads)
                        try {
                            reader.read("hd/${files[index].name}", windows, deadline.get())
                        } finally {
                            if (controls) nativeTake.set(0)
                        }
                    }
                    val mixed30 = cutUi && index >= 2
                    check(input.packets == (if (fadeUi && index == 0) 744 else if (index == 0) 594 else if (mixed30) 1212 else 882))
                    check(input.output == input.packets && input.raw == (if (fadeUi && index == 0) 720 else if (index == 0) 576 else if (mixed30) 1080 else 864))
                    if (index == 0 && !fadeUi) {
                        check(input.packetHash == "fa939a4df5447e05ed289c8559ed3d0063c66a6ee52b3bdf73e9554c236fc858")
                        if (!cutUi) check(input.rawHash == "12ac141396adb719a787945a5209478471a5ffb5718f8b832adb4d7be8e6e8e3")
                    }
                    reads += input
                    hashes += reader.selectedHash(windows, input.frames)
                    suppliedAt += (System.nanoTime() - (deadline.get() - 45_000_000_000L)) / 1_000_000L
                    StackPictureSamples(windows, input.frames, setOf("direct-avc-low-cpu"), emptySet())
                }
                val stats = StackVideoStats(player, window, measureJank || surfaceArm != null)
                stats.attach()
                try {
                    if (controls) {
                        checkLiveControls(player, stats, deadline, nativeTake, decoded, ::playingAll, ::offsets,
                            swipeGate)
                        reads.clear()
                        hashes.clear()
                        suppliedAt.clear()
                        liveReads = 0
                        decoded.set(0)
                    }
                    val align = compose.onNodeWithText("Align by picture").assertIsDisplayed()
                    Thread.sleep(500)
                    if (steadyArm != null) {
                        // Fixed preconditioning. Never choose a favorable frame window after seeing the results.
                        Thread.sleep(30_000)
                        val seekAt = SystemClock.elapsedRealtime()
                        onMain { StackPlayback.seek(1_000L) }
                        await("Same scene ready on all six tracks") {
                            onMain { player.currentPosition in 900L..4_000L } && playingAll() &&
                                stats.lastVideoMs.get() > seekAt
                        }
                        val untilPre = 10_000L - onMain { player.currentPosition }
                        if (untilPre > 100L) Thread.sleep(untilPre - 100L)
                        await("Reach fixed ten-second scene") { onMain { player.currentPosition >= 10_000L } }
                        check(playingAll() && offsets() == original && !StackAlignmentController.state.value.running)
                    }
                    val sceneLease = if (steadyArm != null) VideoSurfaceOwner.state.value.generation else -1L
                    val sceneHz = if (steadyArm != null) onMain { requireNotNull(window.decorView.display).refreshRate } else 0f
                    val idleStart = stats.snapshot()
                    if (traceStack) Trace.beginAsyncSection("GA_STACK_IDLE", 1)
                    Thread.sleep(settleMs)
                    if (traceStack) Trace.endAsyncSection("GA_STACK_IDLE", 1)
                    val scanStart = stats.snapshot()
                    var sceneEnd: Sample? = null
                    var sceneRunning = false
                    var sceneReads = 0
                    fun finishScene() {
                        sceneEnd = stats.snapshot()
                        sceneRunning = StackAlignmentController.state.value.running
                        sceneReads = steadyReadStarts.get()
                        check(playingAll() && VideoSurfaceOwner.state.value.generation == sceneLease &&
                            offsets() == original && onMain { requireNotNull(window.decorView.display).refreshRate == sceneHz }) {
                            "Fixed-scene tracks, surface, display rate or timings changed"
                        }
                    }
                    fun reportScene() {
                        val end = sceneEnd ?: run {
                            Log.i(tag, "STACK_STEADY_SHORT arm=$steadyArm")
                            return
                        }
                        Log.i(tag, "STACK_STEADY_SCENE voices=6 source=1920x1080 warmMs=30000 hz=$sceneHz " +
                            "preAt=${idleStart.counts.position} workAt=${scanStart.counts.position} endAt=${end.counts.position} " +
                            "runningEnd=$sceneRunning starts=$sceneReads prePause=${scanStart.pauses - idleStart.pauses} " +
                            "workPause=${end.pauses - scanStart.pauses} " + scanStart.counts.reportSince(idleStart.counts, "pre") +
                            " " + end.counts.reportSince(scanStart.counts, "work"))
                        stats.reportWindow("pre", idleStart, scanStart, marker = "STACK_STEADY_UI")
                        stats.reportWindow("work", scanStart, end, marker = "STACK_STEADY_UI")
                    }
                    if (steadyArm == "play") {
                        Thread.sleep(5_000)
                        finishScene()
                        check(!sceneRunning && sceneReads == 0 && reads.isEmpty())
                        Thread.sleep(350) // Drain callbacks for intended vsync before the measured boundary.
                        reportScene()
                        return@use
                    }
                    val tap = SystemClock.elapsedRealtime()
                    deadline.set(System.nanoTime() + 45_000_000_000L)
                    if (traceStack) Trace.beginAsyncSection("GA_STACK_SCAN", 2)
                    align.performClick()
                    await("Picture analysis started", 5_000) { StackAlignmentController.state.value.running }
                    await("Six-clip Quick result", 47_000) {
                        if (steadyArm == "quick" && sceneEnd == null && System.nanoTime() - scanStart.nanos >= 5_000_000_000L) {
                            finishScene()
                        }
                        !StackAlignmentController.state.value.running
                    }
                    if (traceStack) Trace.endAsyncSection("GA_STACK_SCAN", 2)
                    val scanMs = SystemClock.elapsedRealtime() - tap
                    val scanEnd = stats.snapshot()
                    val review = StackAlignmentController.state.value
                    Log.i(tag, "STACK_AVC_SCAN scanMs=$scanMs timeout=${review.quickPictureTimedOut} " +
                        "completed=${review.completed} failures=${review.pictureFailures.values.joinToString(",").ifEmpty { "-" }}")
                    Log.i(tag, "STACK_AVC_VIDEO idlePause=${scanStart.pauses - idleStart.pauses} " +
                        "scanPause=${scanEnd.pauses - scanStart.pauses} " +
                        scanStart.counts.reportSince(idleStart.counts, "idle") + " " +
                        scanEnd.counts.reportSince(scanStart.counts, "scan"))
                    check(scanMs in 1..45_000 && !review.failed && !review.quickPictureTimedOut &&
                        review.completed == 5 && review.matched == matchedCount && review.pictureFailures.isEmpty())
                    check(review.belongsTo(StackPlayback.state.value) && offsets() == original)
                    val proposed = companions.map { review.proposal[it.path]?.offsetUs }
                    check(proposed == expected && review.proposal.values.all { it.timeScale == 1.0 }) {
                        "Unexpected real Stack proposal: $proposed"
                    }
                    compose.waitUntil(timeoutMillis = 5_000) {
                        compose.onAllNodesWithText("Review offsets").fetchSemanticsNodes(atLeastOneRootRequired = false).size == 1
                    }
                    val reviewMs = SystemClock.elapsedRealtime() - tap
                    compose.onNodeWithText("Review offsets").performClick()
                    compose.onNodeWithTag("STACK_ALIGNMENT_STATUS").assertTextContains("Suggested offsets: $matchedCount/5")
                    val reviewList = compose.onNodeWithTag("STACK_ALIGNMENT_REVIEW_LIST").assertIsDisplayed()
                    for ((file, value) in companions.zip(expected)) {
                        // Bring the lazy item into layout before asking Compose to reveal its timing text.
                        reviewList.performScrollToKey(file.path)
                        val timing = compose.onNodeWithTag("STACK_ALIGNMENT_TIMING_${file.path}")
                            .performScrollTo().assertIsDisplayed()
                        if (value == null) {
                            timing.assertTextContains("Offset (ms): " + if (fadeUi && file == companions.last()) "-75" else "+125")
                            compose.onNodeWithTag("STACK_ALIGNMENT_REASON_${file.path}")
                                .performScrollTo().assertIsDisplayed()
                                .assertTextContains("Kept unchanged · Could not establish one consistent picture offset.")
                        } else if (fadeUi) {
                            val transition = when (file.path) {
                                companions[0].path -> "+60 → +0.132"
                                companions[1].path -> "-60 → +24.225"
                                companions[2].path -> "+0 → -17.676"
                                else -> error("Unexpected accepted fade row")
                            }
                            timing.assertTextContains("Current → proposed: $transition ms")
                        } else if (cutUi) {
                            val transition = when (file.path) {
                                companions[0].path -> "+60 → +0"
                                companions[1].path -> "-60 → +0"
                                companions[3].path -> "+0 → +20.833"
                                companions[4].path -> "+0 → -20.833"
                                else -> error("Unexpected review row")
                            }
                            timing.assertTextContains("Current → proposed: $transition ms")
                        } else timing.assertTextContains("Current → proposed: +0 → +${(value / 1_000).toInt()} ms")
                    }
                    check(offsets() == original && playingAll())
                    val apply = compose.onNodeWithTag("STACK_ALIGNMENT_APPLY").assertTextContains("Apply timing ($matchedCount)")
                    if (fadeUi) Log.i(tag, "STACK_FADE_REVIEW checkedRows=5 proposals=${proposed.us()} before=${offsets().us()}")
                    if (staleArm != null) {
                        Log.i(tag, "STACK_STALE_SCAN pid=${Process.myPid()} scannedMs=$scanMs tapToReviewMs=$reviewMs " +
                            "source=1920x1080 voices=6 beforeUs=${original.us()} proposedUs=${proposed.us()} " +
                            "packets=${reads.sumOf { it.packets }} outputs=${reads.sumOf { it.output }} " +
                            "scored=${reads.sumOf { it.frames.size }} evidence=${hashes.joinToString(",")}")
                        apply.assertIsDisplayed()
                        val lateApply = onMain {
                            CloudDirectStackProbe.reviewApplyObserver = null
                            requireNotNull(reviewApply).also { reviewApply = null }
                        }
                        checkStaleReview(staleArm, player, stats, files, apply, lateApply)
                        return@use
                    }
                    val action = if (arm == "close") compose.onNodeWithText("Close").assertIsDisplayed() else apply
                    val shouldApply = arm != "close"
                    val expectedOffsets = if (shouldApply) applied else original
                    val applyStart = stats.snapshot()
                    val applyAt = SystemClock.elapsedRealtime()
                    action.performClick()
                    if (!shouldApply) compose.onNodeWithTag("STACK_ALIGNMENT_STATUS").assertDoesNotExist()
                    await("Review dismissal completed and all six voices and video continued", 10_000) {
                        StackAlignmentController.state.value.applied == shouldApply &&
                            playingAll() && stats.lastVideoMs.get() > applyAt
                    }
                    val resumeMs = SystemClock.elapsedRealtime() - applyAt
                    val applyEnd = stats.snapshot()
                    check(offsets() == expectedOffsets && StackPlayback.state.value.slots.all { it.alignmentScale == 1.0 })
                    if (shouldApply) compose.onNodeWithText("Timing applied: $matchedCount/5", substring = true).assertIsDisplayed()
                    compose.onNodeWithText("Align by picture").assertIsDisplayed()
                    val postStart = stats.snapshot()
                    if (surfaceArm != null) {
                        val remainingMs = onMain { player.duration } - postStart.counts.position
                        Log.i(tag, "STACK_SCROLL_HEADROOM remainingMs=$remainingMs windowMs=$settleMs")
                        check(remainingMs >= settleMs + 1_000L) { "Post-Apply window would cross the fixture's loop point" }
                    }
                    Thread.sleep(settleMs)
                    val postEnd = stats.snapshot()
                    check(playingAll() && offsets() == expectedOffsets)
                    Log.i(tag, "STACK_AVC_POST applyPause=${applyEnd.pauses - applyStart.pauses} " +
                        "postPause=${postEnd.pauses - postStart.pauses} " +
                        applyEnd.counts.reportSince(applyStart.counts, "apply") + " " +
                        postEnd.counts.reportSince(postStart.counts, "post"))
                    Log.i(tag, "STACK_AVC_RECEIPT pid=${Process.myPid()} source=1920x1080 notesScope=generated " +
                        "view=MainActivity owner=BACKGROUND voices=6 beforeUnmatchedUs=${original[files.indexOf(unmatched)]?.toLong()} " +
                        "scannedMs=$scanMs tapToReviewMs=$reviewMs applyToMotionMs=$resumeMs " +
                        "packets=${reads.sumOf { it.packets }} outputs=${reads.sumOf { it.output }} " +
                        "scored=${reads.sumOf { it.frames.size }} nativeNs=${reads.sumOf { it.nativeNs }} " +
                        "seekNs=${reads.sumOf { it.seekNs }} decodeNs=${reads.sumOf { it.decodeNs }} " +
                        "lumaNs=${reads.sumOf { it.lumaNs }} " +
                        "proposedUs=${proposed.us()} appliedUs=${offsets().us()} evidence=${hashes.joinToString(",")}")
                    if (measureJank) {
                        if (traceStack) Trace.beginAsyncSection("GA_STACK_SETTLED", 3)
                        Thread.sleep(settleMs)
                        if (traceStack) Trace.endAsyncSection("GA_STACK_SETTLED", 3)
                        val settledEnd = stats.snapshot()
                        check(playingAll() && offsets() == expectedOffsets)
                        Thread.sleep(350) // Allow callbacks for frames started before the last boundary to arrive.
                        Log.i(tag, "STACK_JANK_SETTLED pause=${settledEnd.pauses - postEnd.pauses} " +
                            settledEnd.counts.reportSince(postEnd.counts, "settled"))
                        stats.reportWindow("idle", idleStart, scanStart)
                        stats.reportWindow("scan", scanStart, scanEnd)
                        stats.reportWindow("post", postStart, postEnd)
                        stats.reportWindow("settled", postEnd, settledEnd)
                        if (steadyArm == "quick") reportScene()
                    }
                    if (scanArm != null) {
                        val sourceReads = if (scanArm == "decode") reads else replay
                        check(liveReads == if (scanArm == "decode") 6 else 0)
                        Log.i(tag, "STACK_SCAN_SOURCE liveReads=$liveReads " +
                            "sourceWallNs=${sourceReads.joinToString(",") { it.nativeNs.toString() }} " +
                            "suppliedMs=${suppliedAt.joinToString(",")}")
                    }
                    // No file writes during playback measurements. Only the isolated test owns this cache.
                    if (scanArm == "decode") saveReplay(replayFile, reads)
                } finally {
                    stats.close()
                }
            }
        } finally {
            CloudDirectStackProbe.holdStackScrollVideo = false
            CloudDirectStackProbe.pathsOnlyReviewControl = false
            CloudDirectStackProbe.reviewApplyObserver = null
            CloudDirectStackProbe.read = null
            onMain { StackAlignmentController.cancel(); StackPlayback.stop() }
            context.stopService(Intent(context, PlaybackService::class.java))
            for (uri in owned) check(context.contentResolver.delete(uri, null, null) == 1)
            runBlocking {
                prefs.setAppLanguage(previous.appLanguage)
                prefs.setBackgroundMode(previous.backgroundMode)
                prefs.setBackgroundScaleMode(previous.backgroundScaleMode)
                prefs.setResumePlayback(previous.resumePlayback)
                prefs.setAutoPictureInPicture(previous.autoPictureInPicture)
                prefs.setFloatingWindowMode(previous.floatingWindowMode)
            }
        }
    }

    private fun checkStaleReview(
        arm: String,
        player: ExoPlayer,
        stats: StackVideoStats,
        files: List<MediaFile>,
        apply: SemanticsNodeInteraction,
        lateApply: () -> Unit,
    ) {
        val pathsOnly = arm == "paths-only-source"
        val replaceSource = arm != "guarded-primary"
        val oldPrimary = files.first()
        val rejected = files[3]
        val pending = StackAlignmentController.state.value
        val before = StackPlayback.state.value
        val changedPrimary = if (replaceSource) oldPrimary.copy(sourcePath = rejected.sourcePath) else files[1]
        val newUri = Uri.parse(changedPrimary.sourcePath)
        check(pending.proposal.size == 4 && pending.belongsTo(before))
        check(onMain {
            player.currentMediaItem?.mediaId == oldPrimary.path &&
                player.currentMediaItem?.localConfiguration?.uri == Uri.parse(oldPrimary.sourcePath)
        })
        val changedAt = SystemClock.elapsedRealtime()
        onMain {
            if (replaceSource) {
                // Restart through the real playback service with all IDs intact, but different bytes for the reference.
                check(StackPlayback.start(listOf(changedPrimary) + files.drop(1)))
                StackPlayback.setLoop(true)
            } else {
                // Deliver the real transport command while the modal is open, without a dismissal tap.
                StackPlayback.setPrimary(changedPrimary.path)
            }
        }
        fun readyAfterChange() = onMain {
            val session = StackPlayback.state.value
            session.runningTracks == 6 && session.slots.none { it.error != null } &&
                session.primaryPath == changedPrimary.path && !session.synchronizing &&
                player.isPlaying && player.currentMediaItem?.mediaId == changedPrimary.path &&
                player.currentMediaItem?.localConfiguration?.uri == newUri &&
                VideoSurfaceOwner.state.value.owner == "BACKGROUND" && VideoSurfaceOwner.state.value.firstFrame &&
                stats.lastVideoMs.get() > changedAt
        }
        compose.waitUntil(timeoutMillis = 20_000) { readyAfterChange() }
        if (replaceSource) {
            onMain { StackPlayback.setOffsets(mapOf(rejected.path to 125L)) }
            compose.waitUntil(timeoutMillis = 12_000) { readyAfterChange() }
        }
        val rebound = StackPlayback.state.value
        val sameIds = rebound.slots.map { it.file.path } == before.slots.map { it.file.path }
        val samePrimary = rebound.primaryPath == before.primaryPath
        val changedDuration = rebound.slots.first { it.file.path == changedPrimary.path }.fileForAlignment().durationMs
        val oldDuration = before.slots.first { it.file.path == oldPrimary.path }.fileForAlignment().durationMs
        check(sameIds && samePrimary == replaceSource &&
            rebound.slots.map { it.file } == (if (replaceSource) listOf(changedPrimary) + files.drop(1) else files))
        if (replaceSource) check(changedDuration == oldDuration)
        if (pathsOnly) {
            apply.assertIsDisplayed()
        } else {
            apply.assertDoesNotExist()
            compose.onNodeWithTag("STACK_ALIGNMENT_STATUS").assertDoesNotExist()
            compose.onNodeWithText("Review offsets").assertDoesNotExist()
        }
        fun timings() = StackPlayback.state.value.slots.map {
            (it.alignmentOffsetUs ?: it.offsetMs * 1_000.0) to it.alignmentScale
        }
        val beforeOldApply = timings()
        check(beforeOldApply == listOf(0.0, 0.0, 0.0, 125_000.0, 0.0, 0.0).map { it to 1.0 })
        val queued = StackAlignmentController.state.value.proposal
        // The primary-change UI effect can discard the pending map before a queued click arrives.
        check((queued == pending.proposal || !pathsOnly && queued.isEmpty()) && pending.belongsTo(rebound) == pathsOnly)
        val (writes, matchingWrite) = onMain {
            val real = requireNotNull(StackPlayback.alignmentsCommand)
            var count = 0
            var exact = false
            StackPlayback.alignmentsCommand = {
                count++
                exact = it == pending.proposal
                real(it)
            }
            try {
                // Deliver the app action captured at the original button, after its view is gone.
                lateApply()
                count to exact
            } finally {
                StackPlayback.alignmentsCommand = real
            }
        }
        val finished = StackAlignmentController.state.value
        val newTimings = timings()
        check(finished.proposal.isEmpty() && finished.applied == pathsOnly)
        if (pathsOnly) {
            check(writes == 1 && matchingWrite &&
                newTimings == listOf(0.0, 500_000.0, 250_000.0, 125_000.0, 1_000_000.0, 1_500_000.0).map { it to 1.0 })
        } else {
            check(writes == 0 && !matchingWrite && newTimings == beforeOldApply && finished.matched == null)
        }
        compose.onNodeWithTag("STACK_ALIGNMENT_APPLY").assertDoesNotExist()
        compose.waitUntil(timeoutMillis = 15_000) { readyAfterChange() }
        stats.snapshot() // Require the actual 1080p primary video to remain on the real background owner.
        check(timings() == newTimings)
        Log.i(tag, "STACK_STALE_ACTION sameIds=$sameIds samePrimary=$samePrimary replacedSource=$replaceSource " +
            "visibleBeforeStaleClick=$pathsOnly pendingAtClick=${queued.size} entry=app-button-onClick invoked=true " +
            "writes=$writes matchingWrite=$matchingWrite applied=${finished.applied} " +
            "source=1920x1080 voices=6 beforeUs=${beforeOldApply.map { it.first }.us()} " +
            "afterUs=${newTimings.map { it.first }.us()}")
    }

    private fun checkLiveControls(
        player: ExoPlayer,
        stats: StackVideoStats,
        deadline: AtomicLong,
        nativeTake: AtomicInteger,
        decoded: AtomicInteger,
        playingAll: () -> Boolean,
        offsets: () -> List<Double?>,
        swipeGate: SwipeDecodeGate?,
    ) {
        val measureScroll = swipeGate != null
        val controller = StackAlignmentController.state
        val original = offsets()
        val slider = compose.onNodeWithTag("GA_STACK_QA_TIMELINE").assertIsEnabled()
        val list = compose.onNodeWithTag("GA_STACK_QA_TRACKS").assertIsDisplayed()
        fun scrollRange() = list.fetchSemanticsNode().config[SemanticsProperties.VerticalScrollAxisRange]
        val initialRange = scrollRange()
        // Ensure the six fixture rows have actual scroll travel on this viewport.
        if (onMain { initialRange.maxValue() <= initialRange.value() }) {
            compose.onNodeWithText("reference").performClick()
        }
        val beforeRange = scrollRange()
        val initialScroll = onMain { beforeRange.value().also { check(it < beforeRange.maxValue()) } }
        val revision = onMain { StackPlayback.transportRevision }
        val align = compose.onNodeWithText("Align by picture").assertIsDisplayed()
        val idleStart = if (measureScroll) stats.snapshot() else null
        val idleEnd = idleStart?.let {
            Thread.sleep(2_000)
            stats.snapshot()
        }
        deadline.set(System.nanoTime() + 45_000_000_000L)
        align.performClick()
        if (swipeGate != null) {
            compose.waitUntil(timeoutMillis = 15_000) {
                controller.value.running && swipeGate.ready.get() && decoded.get() == 594
            }
        } else {
            await("Direct reader has emitted real video frames during the scan", 8_000) {
                controller.value.running && nativeTake.get() > 0 && decoded.get() > 0
            }
        }
        slider.assertIsNotEnabled().performTouchInput {
            click(Offset(width * .55f, height / 2f))
        }
        check(controller.value.running && onMain { StackPlayback.transportRevision } == revision)

        val scrollStart = stats.snapshot()
        val generation = VideoSurfaceOwner.state.value.generation
        val scrollBudgetObserved = AtomicBoolean()
        val scrollWatch = if (measureScroll) CoroutineScope(Dispatchers.Main.immediate).launch {
            ListScrollBudget.scrolling.collect { if (it) scrollBudgetObserved.set(true) }
        } else null
        var decodedAtSwipe = 0
        var heightPx = 0
        try {
            list.performTouchInput {
                heightPx = height
                decodedAtSwipe = decoded.get()
                if (swipeGate != null) {
                    check(decodedAtSwipe == 594 && swipeGate.ready.get() && swipeGate.release.complete(Unit))
                }
                swipeUp(durationMillis = 350)
            }
            compose.waitUntil(timeoutMillis = 7_000) { !ListScrollBudget.scrolling.value && playingAll() }
        } finally {
            scrollWatch?.cancel()
        }
        val afterRange = scrollRange()
        val finalScroll = onMain { afterRange.value() }
        val scrollEnd = stats.snapshot()
        val generations = VideoSurfaceOwner.state.value.generation - generation
        Log.i(tag, "STACK_CONTROLS_SCROLL active=${controller.value.running} from=$initialScroll to=$finalScroll " +
            "generationDelta=$generations pause=${scrollEnd.pauses - scrollStart.pauses} " +
            scrollEnd.counts.reportSince(scrollStart.counts, "scroll"))
        check(finalScroll > initialScroll && controller.value.running && offsets() == original)
        if (swipeGate != null) {
            Log.i(tag, "STACK_SCROLL_LOAD decodedAtSwipe=$decodedAtSwipe viewportHeight=$heightPx " +
                "swipeMs=350 scrollBudget=${scrollBudgetObserved.get()} nativeWhileScrolling=${swipeGate.duringScroll.get()} " +
                "firstNativeWhileScrolling=${swipeGate.firstDuringScroll.get()} " +
                "holding=${CloudDirectStackProbe.holdStackScrollVideo}")
        }

        val cancelAction = requireNotNull(compose.onNodeWithText("Cancel").assertIsDisplayed()
            .fetchSemanticsNode().config[SemanticsActions.OnClick].action)
        fun duringTake(take: Int, frames: Int): Boolean {
            val prior = if (take == 1) 0 else 594 + (take - 2) * 882
            return take in 1..6 && frames in prior + 1 until (if (take == 1) 594 else prior + 882)
        }
        await("Cancel can overlap decoded output from a live take", 2_000) {
            controller.value.running && duringTake(nativeTake.get(), decoded.get())
        }
        // Observe an active read on the same UI-thread turn that invokes Cancel.
        val (cancelAt, cancelledTake, frameCount) = onMain {
            val take = nativeTake.get()
            val frames = decoded.get()
            check(controller.value.running && duringTake(take, frames))
            Triple(SystemClock.elapsedRealtime(), take, frames).also { check(cancelAction()) }
        }
        await("Cancelled scan and native reader left the acquisition slot", 10_000) {
            !controller.value.running && nativeTake.get() == 0
        }
        val cancelledMs = SystemClock.elapsedRealtime() - cancelAt
        val afterCancel = stats.snapshot()
        val cancelledCount = decoded.get()
        Thread.sleep(1_250)
        check(controller.value == StackAlignmentProgress() && playingAll() && offsets() == original &&
            decoded.get() == cancelledCount && nativeTake.get() == 0 &&
            onMain { StackPlayback.transportRevision } == revision)
        compose.onNodeWithText("Review offsets").assertDoesNotExist()
        compose.onNodeWithTag("STACK_ALIGNMENT_APPLY").assertDoesNotExist()
        align.assertIsDisplayed()
        val settled = stats.snapshot()
        if (idleStart != null && idleEnd != null) {
            val idleReport = idleEnd.counts.reportSince(idleStart.counts, "beforeScroll")
            Log.i(tag, "STACK_SCROLL_IDLE pause=${idleEnd.pauses - idleStart.pauses} $idleReport")
            // Late frame callbacks have time to arrive during the Cancel observation window.
            stats.reportWindow("beforeScroll", idleStart, idleEnd, optional = true)
            stats.reportWindow("swipeSettle", scrollStart, scrollEnd, optional = true)
        }
        val processes = instrumentation.uiAutomation.executeShellCommand("pidof direct-avc")
        ParcelFileDescriptor.AutoCloseInputStream(processes).bufferedReader().use {
            check(it.readText().isBlank()) { "A native decoder is still alive after Cancel" }
        }
        Log.i(tag, "STACK_CONTROLS_CANCEL pid=${Process.myPid()} take=$cancelledTake framesAtTap=$frameCount " +
            "framesAtClose=$cancelledCount cleanupMs=$cancelledMs offsets=${offsets().us()} activeReads=0 " +
            "nativeProcesses=0 noProposal=true noApply=true pause=${settled.pauses - scrollEnd.pauses} " +
            settled.counts.reportSince(afterCancel.counts, "cancelled"))

        val targetMs = if (measureScroll) 1_000L else 33_000L
        if (measureScroll) {
            await("Enough real playhead movement to test a clear backwards seek", 12_000) {
                playingAll() && onMain { player.currentPosition >= 9_000L }
            }
        }
        val oldPosition = onMain { player.currentPosition }
        val seekAt = SystemClock.elapsedRealtime()
        slider.assertIsEnabled().performSemanticsAction(SemanticsActions.SetProgress) { seek ->
            check(seek(targetMs.toFloat()))
        }
        await("All six tracks and primary video resumed at the new seek position", 10_000) {
            playingAll() && stats.lastVideoMs.get() > seekAt &&
                onMain { player.currentPosition in (targetMs - 500)..(targetMs + 2_500) &&
                    StackPlayback.transportRevision == revision + 1 }
        }
        val (seekPosition, seekRevision, duration) = onMain {
            Triple(player.currentPosition, StackPlayback.transportRevision, player.duration)
        }
        stats.snapshot() // Confirm the original video size and presentation owner after the seek.
        check(offsets() == original && controller.value == StackAlignmentProgress())
        Log.i(tag, "STACK_CONTROLS_SEEK blockedDuringScan=true fromMs=$oldPosition targetMs=$targetMs " +
            "positionMs=$seekPosition resumeMs=${SystemClock.elapsedRealtime() - seekAt} " +
            "revisionDelta=${seekRevision - revision} remainingMs=${duration - seekPosition} voices=6 source=1920x1080")
    }

    private fun saveReplay(file: File, reads: List<CloudDirectAvcAndroidTest.Read>) {
        check(reads.size == 6 && file.createNewFile())
        DataOutputStream(file.outputStream().buffered()).use { out ->
            for (read in reads) {
                out.writeLong(read.nativeNs)
                out.writeUTF(read.packetHash)
                out.writeUTF(read.rawHash)
                out.writeInt(read.frames.size)
                for (frame in read.frames) {
                    out.writeLong(frame.timeUs)
                    out.writeLong(frame.edges)
                    check(frame.pixels.size == STACK_PICTURE_GRID * STACK_PICTURE_GRID)
                    frame.pixels.forEach { out.writeInt(it.toRawBits()) }
                }
            }
        }
    }

    private fun loadReplay(file: File): List<CloudDirectAvcAndroidTest.Read> =
        DataInputStream(file.inputStream().buffered()).use { input ->
            List(6) { index ->
                val wallNs = input.readLong()
                val packetHash = input.readUTF()
                val rawHash = input.readUTF()
                val count = input.readInt()
                check(wallNs in 1..45_000_000_000L && count == if (index == 0) 576 else 864)
                val frames = List(count) {
                    val time = input.readLong()
                    val edges = input.readLong()
                    val pixels = FloatArray(STACK_PICTURE_GRID * STACK_PICTURE_GRID) { Float.fromBits(input.readInt()) }
                    StackPictureFrame(time, pixels, edges)
                }
                CloudDirectAvcAndroidTest.Read(frames, count + 18, count + 18, count,
                    packetHash, rawHash, wallNs, 0, 0, 0, 0, 0)
            }.also { check(input.read() == -1) }
        }

    private fun fixture(name: String, durationMs: Long): MediaFile {
        val resolver = context.contentResolver
        val uri = requireNotNull(resolver.insert(
            MediaStore.Video.Media.getContentUri(MediaStore.VOLUME_EXTERNAL_PRIMARY),
            ContentValues().apply {
                put(MediaStore.MediaColumns.DISPLAY_NAME, "ga-direct-stack-$name")
                put(MediaStore.MediaColumns.MIME_TYPE, "video/mp4")
                put(MediaStore.MediaColumns.RELATIVE_PATH, "${Environment.DIRECTORY_MOVIES}/GaCloudDirectStack")
                put(MediaStore.MediaColumns.IS_PENDING, 1)
            },
        ))
        owned += uri
        val wanted = MessageDigest.getInstance("SHA-256")
        val size = instrumentation.context.assets.open("ga-cloud-picture/direct-stack/$name").use { file ->
            java.security.DigestInputStream(file, wanted).use { input ->
                requireNotNull(resolver.openOutputStream(uri)).use { output -> input.copyTo(output) }
            }
        }
        val published = ContentValues().apply { put(MediaStore.MediaColumns.IS_PENDING, 0) }
        check(size > 0 && resolver.update(uri, published, null, null) == 1)
        val found = MessageDigest.getInstance("SHA-256")
        requireNotNull(resolver.openInputStream(uri)).use { input ->
            val chunk = ByteArray(64 * 1024)
            while (true) {
                val count = input.read(chunk)
                if (count < 0) break
                found.update(chunk, 0, count)
            }
        }
        check(found.digest().contentEquals(wanted.digest())) { "Stack source differs from the generated analysis asset" }
        val extractor = MediaExtractor()
        try {
            extractor.setDataSource(context, uri, null)
            val format = (0 until extractor.trackCount).map(extractor::getTrackFormat)
                .single { it.getString(MediaFormat.KEY_MIME) == "video/avc" }
            check(format.getInteger(MediaFormat.KEY_WIDTH) == 1920 && format.getInteger(MediaFormat.KEY_HEIGHT) == 1080 &&
                format.getLong(MediaFormat.KEY_DURATION) == durationMs * 1_000)
        } finally { extractor.release() }
        return MediaFile(uri.toString(), name, durationMs, size, System.currentTimeMillis(), MediaKind.VIDEO)
    }

    private fun List<Double?>.us() = joinToString(",") { it?.toLong().toString() }

    private fun <T> onMain(block: () -> T): T {
        val task = FutureTask(block)
        instrumentation.runOnMainSync(task)
        return task.get(5, TimeUnit.SECONDS)
    }

    private fun await(label: String, timeout: Long = 15_000, ready: () -> Boolean) {
        val limit = SystemClock.elapsedRealtime() + timeout
        while (!ready()) {
            check(SystemClock.elapsedRealtime() < limit) { "Timed out: $label" }
            Thread.sleep(25)
        }
    }

    private data class Sample(val counts: CloudPictureProbeTest.Counts, val pauses: Int, val nanos: Long)

    private data class UiTiming(val startNs: Long, val budgetNs: Long, val totalNs: Long, val delayNs: Long,
        val layoutNs: Long, val drawNs: Long, val syncNs: Long, val gpuNs: Long, val swapNs: Long)

    private inner class StackVideoStats(private val player: ExoPlayer, private val window: Window, private val detail: Boolean) {
        private val worker = HandlerThread("ga-stack-frame-metrics").apply { start() }
        private val metricsLock = Any()
        private val uiTimings = ArrayList<UiTiming>()
        private var ui = 0
        private var late = 0
        private var missing = 0
        private var buffering = 0
        private var pauses = 0
        private var failed = false
        val lastVideoMs = AtomicLong()
        private val gaps = AtomicInteger()
        private val frames: () -> Unit = {
            val now = SystemClock.elapsedRealtime()
            val last = lastVideoMs.getAndSet(now)
            if (last != 0L && now - last > 250L) gaps.incrementAndGet()
        }
        private val timing = Window.OnFrameMetricsAvailableListener { _, frame, missedReports ->
            val limit = frame.getMetric(FrameMetrics.DEADLINE)
            val total = frame.getMetric(FrameMetrics.TOTAL_DURATION)
            synchronized(metricsLock) {
                missing += missedReports
                if (limit > 0 && total >= 0 && frame.getMetric(FrameMetrics.FIRST_DRAW_FRAME) == 0L) {
                    ui++
                    if (total >= limit) late++
                    if (detail && uiTimings.size < 8_000) {
                        uiTimings += UiTiming(frame.getMetric(FrameMetrics.INTENDED_VSYNC_TIMESTAMP), limit, total,
                            frame.getMetric(FrameMetrics.UNKNOWN_DELAY_DURATION),
                            frame.getMetric(FrameMetrics.LAYOUT_MEASURE_DURATION), frame.getMetric(FrameMetrics.DRAW_DURATION),
                            frame.getMetric(FrameMetrics.SYNC_DURATION), frame.getMetric(FrameMetrics.GPU_DURATION),
                            frame.getMetric(FrameMetrics.SWAP_BUFFERS_DURATION))
                    }
                }
            }
        }
        private val state = object : Player.Listener {
            override fun onPlaybackStateChanged(playbackState: Int) {
                if (playbackState == Player.STATE_BUFFERING) buffering++
            }
            override fun onIsPlayingChanged(isPlaying: Boolean) { if (!isPlaying) pauses++ }
            override fun onPlayerError(error: PlaybackException) { failed = true }
        }
        fun attach() = onMain {
            window.addOnFrameMetricsAvailableListener(timing, Handler(worker.looper))
            CloudDirectStackProbe.onFrame = frames
            player.addListener(state)
        }
        fun snapshot() = onMain {
            val format = requireNotNull(player.videoFormat)
            check(!failed && format.width == 1920 && format.height == 1080 &&
                VideoSurfaceOwner.state.value.owner == "BACKGROUND")
            val counters = requireNotNull(player.videoDecoderCounters)
            counters.ensureUpdated()
            synchronized(metricsLock) {
                Sample(CloudPictureProbeTest.Counts(SystemClock.elapsedRealtime(), player.currentPosition,
                    counters.renderedOutputBufferCount, counters.droppedBufferCount, ui, late, missing, buffering, gaps.get()),
                    pauses, System.nanoTime())
            }
        }
        fun reportWindow(phase: String, before: Sample, after: Sample, optional: Boolean = false,
                         marker: String = "STACK_JANK_WINDOW") {
            val measured = synchronized(metricsLock) {
                check(uiTimings.size < 8_000)
                uiTimings.filter { it.startNs in before.nanos until after.nanos }
            }
            if (optional && measured.size < 12) {
                Log.i(tag, "STACK_SCROLL_SHORT phase=$phase frames=${measured.size}")
                return
            }
            check(measured.size >= 12) { "Not enough intended-vsync measurements for $phase: ${measured.size}" }
            fun percentile(percent: Int, field: (UiTiming) -> Long): Long {
                val sorted = measured.map(field).sorted()
                return sorted[(percent * sorted.size + 99) / 100 - 1]
            }
            val missed = measured.count { it.totalNs >= it.budgetNs }
            val p95 = listOf("total" to UiTiming::totalNs, "budget" to UiTiming::budgetNs,
                "mainDelay" to UiTiming::delayNs, "layout" to UiTiming::layoutNs, "draw" to UiTiming::drawNs,
                "sync" to UiTiming::syncNs, "gpu" to UiTiming::gpuNs, "swap" to UiTiming::swapNs)
                .joinToString(" ") { (name, field) -> "${name}P95Ns=${percentile(95, field)}" }
            Log.i(tag, "$marker phase=$phase frames=${measured.size} late=$missed " +
                "durationMs=${(after.nanos - before.nanos) / 1_000_000} " +
                "overrunP50Ns=${percentile(50) { it.totalNs - it.budgetNs }} " +
                "overrunP95Ns=${percentile(95) { it.totalNs - it.budgetNs }} " +
                "budgetP50Ns=${percentile(50, UiTiming::budgetNs)} gpuSamples=${measured.count { it.gpuNs > 0 }} $p95")
        }
        fun close() {
            try {
                onMain {
                    player.removeListener(state)
                    CloudDirectStackProbe.onFrame = null
                    window.removeOnFrameMetricsAvailableListener(timing)
                }
            } finally { worker.quitSafely() }
        }
    }
}
GA_DIRECT_AVC_STACK_TEST_END */

/* GA_OPTIMIZED_PLAY_BEGIN
package com.local.listentomusic.playback

import android.content.ContentValues
import android.content.pm.ApplicationInfo
import android.media.MediaExtractor
import android.media.MediaFormat
import android.os.Build
import android.os.Environment
import android.os.Handler
import android.os.HandlerThread
import android.os.SystemClock
import android.provider.MediaStore
import android.util.Log
import android.view.FrameMetrics
import android.view.Window
import androidx.lifecycle.lifecycleScope
import androidx.media3.common.PlaybackException
import androidx.media3.common.Player
import androidx.media3.common.util.UnstableApi
import androidx.media3.exoplayer.ExoPlayer
import com.local.listentomusic.BuildConfig
import com.local.listentomusic.MainActivity
import com.local.listentomusic.MainViewModel
import com.local.listentomusic.data.AppBackgroundMode
import com.local.listentomusic.data.AppLanguage
import com.local.listentomusic.data.AppPreferences
import com.local.listentomusic.data.BackgroundScaleMode
import com.local.listentomusic.data.FloatingWindowMode
import com.local.listentomusic.model.MediaFile
import com.local.listentomusic.model.MediaKind
import com.local.listentomusic.ui.components.VideoSurfaceOwner
import java.security.DigestInputStream
import java.security.MessageDigest
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicLong
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import kotlinx.coroutines.withTimeout

@androidx.annotation.OptIn(UnstableApi::class)
internal object CloudOptimizedPlay {
    var primary: ExoPlayer? = null
    var stackVisible = false
    val scans = AtomicInteger()
    private val previousFrame = AtomicLong()
    private val gaps = AtomicInteger()
    fun rendered() {
        val now = SystemClock.elapsedRealtime()
        val previous = previousFrame.getAndSet(now)
        if (previous > 0 && now - previous > 250) gaps.incrementAndGet()
    }
    private data class Sample(val time: Long, val pos: Long, val rendered: Int, val drops: Int,
        val gaps: Int, val buffer: Int, val pause: Int, val missing: Int)
    private data class Timing(val intended: Long, val deadline: Long, val overrun: Long)
    private const val TAG = "GA-OptStack"

    fun start(activity: MainActivity, model: MainViewModel) {
        activity.lifecycleScope.launch {
            try {
                check(!BuildConfig.DEBUG && (activity.applicationInfo.flags and ApplicationInfo.FLAG_DEBUGGABLE) == 0 &&
                    Build.VERSION.SDK_INT == 36 && Build.SUPPORTED_ABIS.first() == "x86_64" &&
                    Build.HARDWARE == "ranchu") { "wrong test environment" }
                val prefs = AppPreferences(activity)
                prefs.setAppLanguage(AppLanguage.ENGLISH)
                prefs.setBackgroundMode(AppBackgroundMode.CURRENT_VIDEO)
                prefs.setBackgroundScaleMode(BackgroundScaleMode.CROP)
                prefs.setResumePlayback(false)
                prefs.setAutoPictureInPicture(false)
                prefs.setFloatingWindowMode(FloatingWindowMode.NONE)
                val files = withContext(Dispatchers.IO) { (0..5).map { importSource(activity, it) } }
                Log.i(TAG, "OPT_READY sources=6 width=1920 height=1080 rates=30,24,24,24,24,24")
                withTimeout(65_000) {
                    while (!stackVisible || primary == null || StackPlayback.startCommand == null ||
                        !activity.window.decorView.hasWindowFocus() ||
                        model.settings.value.backgroundMode != AppBackgroundMode.CURRENT_VIDEO) delay(70)
                }
                val player = requireNotNull(primary)
                check(StackPlayback.start(files))
                StackPlayback.setLoop(true)
                fun ready(): Boolean {
                    val s = StackPlayback.state.value
                    val lease = VideoSurfaceOwner.state.value
                    return stackVisible && s.runningTracks == 6 && s.slots.none { it.error != null || it.muted } &&
                        !s.synchronizing && s.primaryPath == files.first().path && player.isPlaying &&
                        player.currentMediaItem?.mediaId == files.first().path && lease.owner == "BACKGROUND" && lease.firstFrame
                }
                withTimeout(30_000) { while (!ready()) delay(50) }
                StackPlayback.setOffsets(mapOf(files[1].path to 60L, files[2].path to -60L, files[4].path to 125L, files[5].path to -75L))
                val offsets = listOf(null, 60_000.0, -60_000.0, null, 125_000.0, -75_000.0)
                fun seeded() = StackPlayback.state.value.slots.map { it.alignmentOffsetUs } == offsets
                withTimeout(20_000) { while (!ready() || !seeded()) delay(50) }
                Log.i(TAG, "OPT_PLAY voices=6 playing=true offsetsSeeded=true warmMs=30000")
                delay(30_000)
                val seekAt = SystemClock.elapsedRealtime()
                StackPlayback.seek(1_000)
                withTimeout(15_000) { while (!ready() || player.currentPosition !in 900L..4_000L || previousFrame.get() <= seekAt) delay(50) }
                val window = activity.window
                val lease = VideoSurfaceOwner.state.value.generation
                val hz = requireNotNull(window.decorView.display).refreshRate
                var buffer = 0
                var pause = 0
                var errors = 0
                val listener = object : Player.Listener {
                    override fun onPlaybackStateChanged(state: Int) { if (state == Player.STATE_BUFFERING) buffer++ }
                    override fun onIsPlayingChanged(isPlaying: Boolean) { if (!isPlaying) pause++ }
                    override fun onPlayerError(error: PlaybackException) { errors++ }
                }
                val worker = HandlerThread("ga-opt-window").apply { start() }
                val metrics = ArrayList<Timing>()
                val missing = AtomicInteger()
                val observer = Window.OnFrameMetricsAvailableListener { _, frame, lost ->
                    missing.addAndGet(lost)
                    val deadline = frame.getMetric(FrameMetrics.DEADLINE)
                    val total = frame.getMetric(FrameMetrics.TOTAL_DURATION)
                    if (deadline > 0 && total >= 0 && frame.getMetric(FrameMetrics.FIRST_DRAW_FRAME) == 0L) {
                        synchronized(metrics) { if (metrics.size < 4000) metrics.add(Timing(
                            frame.getMetric(FrameMetrics.INTENDED_VSYNC_TIMESTAMP), deadline, total - deadline)) }
                    }
                }
                suspend fun at(target: Long): Sample {
                    withTimeout(14_000) {
                        while (player.currentPosition < target) delay((target - player.currentPosition - 18).coerceIn(2, 5_000))
                    }
                    val vf = requireNotNull(player.videoFormat)
                    check(ready() && seeded() && errors == 0 && scans.get() == 0 && !StackAlignmentController.state.value.running &&
                        activity.window.decorView.hasWindowFocus() && lease == VideoSurfaceOwner.state.value.generation &&
                        hz == requireNotNull(window.decorView.display).refreshRate && vf.width == 1920 && vf.height == 1080 &&
                        kotlin.math.abs(vf.frameRate - 30f) < 0.2f && player.playbackParameters.speed == 1f) { "scene changed" }
                    val c = requireNotNull(player.videoDecoderCounters)
                    c.ensureUpdated()
                    return Sample(System.nanoTime(), player.currentPosition, c.renderedOutputBufferCount,
                        c.droppedBufferCount, gaps.get(), buffer, pause, missing.get())
                }
                player.addListener(listener)
                window.addOnFrameMetricsAvailableListener(observer, Handler(worker.looper))
                try {
                    val start = at(10_000)
                    val middle = at(15_000)
                    val end = at(20_000)
                    delay(500)
                    val rows = synchronized(metrics) { metrics.toList() }
                    check(rows.size < 4000)
                    listOf(start to middle, middle to end).forEachIndexed { i, (a, b) ->
                        val frames = rows.filter { it.intended >= a.time && it.intended < b.time }
                        check(frames.isNotEmpty()) { "no window frame timing" }
                        fun pct(values: List<Long>, p: Int) = values.sorted()[(values.size * p + 99) / 100 - 1]
                        val over = frames.map { it.overrun }
                        Log.i(TAG, "OPT_WINDOW i=$i from=${a.pos} to=${b.pos} ms=${(b.time-a.time)/1_000_000} hz=$hz " +
                            "render=${b.rendered-a.rendered} drops=${b.drops-a.drops} gaps=${b.gaps-a.gaps} buffer=${b.buffer-a.buffer} " +
                            "pause=${b.pause-a.pause} missing=${b.missing-a.missing} frames=${frames.size} late=${over.count { it >= 0 }} " +
                            "p50=${pct(over,50)} p95=${pct(over,95)} budget=${pct(frames.map { it.deadline },50)}")
                    }
                    Log.i(TAG, "OPT_DONE voices=6 scans=${scans.get()} geometry=1920x1080 nativeFps=30 speed=1 focus=stack")
                } finally {
                    window.removeOnFrameMetricsAvailableListener(observer)
                    player.removeListener(listener)
                    worker.quitSafely()
                }
            } catch (e: Exception) {
                Log.e(TAG, "OPT_ERROR " + e.javaClass.simpleName + " " + e.message?.take(170))
            }
        }
    }

    private fun importSource(a: MainActivity, i: Int): MediaFile {
        val name = "editmix-3-$i.mp4"
        val store = a.contentResolver
        val uri = requireNotNull(store.insert(MediaStore.Video.Media.EXTERNAL_CONTENT_URI, ContentValues().apply {
            put(MediaStore.MediaColumns.DISPLAY_NAME, name)
            put(MediaStore.MediaColumns.MIME_TYPE, "video/mp4")
            put(MediaStore.MediaColumns.RELATIVE_PATH, "${Environment.DIRECTORY_MOVIES}/GaCloudOptimized")
            put(MediaStore.MediaColumns.IS_PENDING, 1)
        }))
        val expected = MessageDigest.getInstance("SHA-256")
        val size = DigestInputStream(a.assets.open("ga-opt-play/$name"), expected).use { input ->
            requireNotNull(store.openOutputStream(uri)).use { input.copyTo(it) }
        }
        check(size > 0 && store.update(uri, ContentValues().apply { put(MediaStore.MediaColumns.IS_PENDING, 0) }, null, null) == 1)
        val actual = MessageDigest.getInstance("SHA-256")
        DigestInputStream(requireNotNull(store.openInputStream(uri)), actual).use { s ->
            val bytes = ByteArray(65536)
            while (s.read(bytes) >= 0) { }
        }
        check(expected.digest().contentEquals(actual.digest()))
        val extractor = MediaExtractor()
        try {
            extractor.setDataSource(a, uri, null)
            val f = (0 until extractor.trackCount).map(extractor::getTrackFormat).single { it.getString(MediaFormat.KEY_MIME) == "video/avc" }
            check(f.getInteger(MediaFormat.KEY_WIDTH) == 1920 && f.getInteger(MediaFormat.KEY_HEIGHT) == 1080 &&
                f.getLong(MediaFormat.KEY_DURATION) == 72_000_000L && f.getInteger(MediaFormat.KEY_FRAME_RATE) == (if (i == 0) 30 else 24))
        } finally { extractor.release() }
        return MediaFile(uri.toString(), name, 72_000L, size, System.currentTimeMillis(), MediaKind.VIDEO)
    }
}
GA_OPTIMIZED_PLAY_END */

/* GA_DIRECT_AVC_URI_BRIDGE_BEGIN
package com.local.listentomusic.playback

import android.content.ContentResolver
import android.content.res.AssetFileDescriptor
import android.net.Uri
import java.io.FileNotFoundException
import java.util.concurrent.Executors
import java.util.function.BooleanSupplier
import kotlinx.coroutines.Job
import kotlinx.coroutines.asCoroutineDispatcher
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.withContext

// Hosted test build only. The approved descriptor is the decoder's only input.
internal object CloudUriAvc {
    init { System.loadLibrary("ga_uri") }

    private external fun readSlice(fd: Int, start: Long, length: Long, times: LongArray,
        deadline: Long, cancel: BooleanSupplier): ByteArray?

    suspend fun fromAsset(asset: AssetFileDescriptor, windows: List<StackPictureWindow>,
            deadline: Long, stop: BooleanSupplier = BooleanSupplier { false }): ByteArray? {
        val job = currentCoroutineContext()[Job]
        val times = windows.flatMap { listOf(it.startUs, it.endUs) }.toLongArray()
        // Native analysis uses nice 5. Never change the priority of a shared worker.
        return Executors.newSingleThreadExecutor { task -> Thread(task, "ga-picture-fd") }
            .asCoroutineDispatcher().use { worker ->
                withContext(worker) {
                    val bytes = readSlice(asset.parcelFileDescriptor.fd, asset.startOffset,
                        asset.declaredLength, times, deadline, BooleanSupplier {
                            job?.isActive == false || stop.asBoolean
                        })
                    currentCoroutineContext().ensureActive()
                    bytes?.takeIf { System.nanoTime() < deadline }
                }
            }
    }

    suspend fun read(resolver: ContentResolver, uri: Uri, windows: List<StackPictureWindow>,
            deadline: Long): ByteArray? {
        if (uri.scheme != ContentResolver.SCHEME_CONTENT) return null
        return try {
            resolver.openAssetFileDescriptor(uri, "r")?.use { fromAsset(it, windows, deadline) }
        } catch (_: FileNotFoundException) { null }
        catch (_: SecurityException) { null }
    }
}
GA_DIRECT_AVC_URI_BRIDGE_END */

/* GA_DIRECT_AVC_URI_READER_BEGIN
    internal suspend fun readUri(context: android.content.Context, uri: android.net.Uri,
            windows: List<StackPictureWindow>, deadline: Long): Read {
        val began = System.nanoTime()
        val bytes = requireNotNull(CloudUriAvc.read(context.contentResolver, uri, windows, deadline)) {
            "The selected source did not supply complete picture evidence"
        }
        val result = DataInputStream(bytes.inputStream()).use { parse(it, windows, deadline) }
        checkDeadline(deadline)
        return result.copy(nativeNs = System.nanoTime() - began)
    }

    internal fun rawSignature(bytes: ByteArray, windows: List<StackPictureWindow>, deadline: Long): String =
        DataInputStream(bytes.inputStream()).use { parse(it, windows, deadline).rawHash }
GA_DIRECT_AVC_URI_READER_END */

/* GA_DIRECT_AVC_URI_CONTROLS_BEGIN
    private fun descriptorControls(files: List<MediaFile>) = runBlocking {
        val reader = CloudDirectAvcAndroidTest()
        val windows = listOf(StackPictureWindow(10_000_000L, 11_000_000L))
        fun deadline() = System.nanoTime() + 10_000_000_000L
        suspend fun signature(file: MediaFile) =
            reader.readUri(context, Uri.parse(file.sourcePath), windows, deadline()).rawHash
        val actual = signature(files.first())
        check(signature(files.first().copy(name = "same-display-name.mp4")) == actual)
        check(signature(files[4].copy(name = "same-display-name.mp4")) != actual)
        val resolver = context.contentResolver
        val src = Uri.parse(files.first().sourcePath)
        // A test of Android's sub-file descriptor contract, after all timed measurements.
        val envelope = java.io.File.createTempFile("ga-range-", ".bin", context.cacheDir)
        try {
            val length = envelope.outputStream().use { out ->
                out.write(ByteArray(4093) { 0x5a.toByte() })
                val count = requireNotNull(resolver.openInputStream(src)).use { it.copyTo(out) }
                out.write(ByteArray(997) { 0x51.toByte() })
                count
            }
            suspend fun slice(start: Long, size: Long,
                    stop: java.util.function.BooleanSupplier = java.util.function.BooleanSupplier { false }): ByteArray? {
                val fd = ParcelFileDescriptor.open(envelope, ParcelFileDescriptor.MODE_READ_ONLY)
                return android.content.res.AssetFileDescriptor(fd, start, size).use {
                    CloudUriAvc.fromAsset(it, windows, deadline(), stop)
                }
            }
            check(reader.rawSignature(requireNotNull(slice(4093, length)), windows, deadline()) == actual)
            check(slice(4093, 32) == null)
            check(slice(0, 4093) == null)
            val polls = AtomicInteger()
            check(slice(4093, length, java.util.function.BooleanSupplier { polls.incrementAndGet() >= 2 }) == null && polls.get() >= 2)
        } finally { check(envelope.delete()) }
        val pipe = ParcelFileDescriptor.createPipe()
        pipe[1].use {
            android.content.res.AssetFileDescriptor(pipe[0], 0, -1).use { asset ->
                check(CloudUriAvc.fromAsset(asset, windows, deadline()) == null)
            }
        }
        check(CloudUriAvc.read(resolver, src, windows, System.nanoTime() - 1) == null)
        val missing = android.content.ContentUris.withAppendedId(
            MediaStore.Video.Media.getContentUri(MediaStore.VOLUME_EXTERNAL_PRIMARY), Long.MAX_VALUE)
        check(CloudUriAvc.read(resolver, missing, windows, deadline()) == null)
        Log.i(tag, "STACK_URI_CONTROLS aliasSame=true duplicateNameDifferent=true sliceExact=true " +
            "truncatedRefused=true wrongRangeRefused=true cancelRefused=true pipeRefused=true expiredRefused=true missingRefused=true")
    }
GA_DIRECT_AVC_URI_CONTROLS_END */

/* GA_DIRECT_AVC_URI_PREPARED_BEGIN
            // Separate control: do not grade this warm Review/Apply test as a cold scan.
            descriptorControls(files)
            val prepared = runBlocking {
                val inputReader = CloudDirectAvcAndroidTest()
                val base = stackPictureWindows(files.first().durationMs * 1_000L, StackPictureSearch.QUICK)
                files.mapIndexed { index, file ->
                    val windows = if (index == 0) base else stackPictureCompanionWindows(
                        base, file.durationMs * 1_000L, StackPictureSearch.QUICK)
                    val read = inputReader.readUri(context, Uri.parse(file.sourcePath), windows,
                        System.nanoTime() + 45_000_000_000L)
                    file.sourcePath to (windows to read)
                }.toMap()
            }
            check(prepared.size == 6)
            Log.i(tag, "STACK_URI_PREPARED sources=6 beforeActivity=true duringPlaybackDecodes=0 coldTimingEligible=false")
GA_DIRECT_AVC_URI_PREPARED_END */

/* GA_DIRECT_AVC_URI_USER_REVIEW_BEGIN
                    // Visit labels in reading order. A semantics object offscreen is not a pass.
                    fun reveal(tagName: String): SemanticsNodeInteraction {
                        val node = compose.onNodeWithTag(tagName)
                        for (attempt in 0..15) {
                            if (node.isDisplayed()) return node.assertIsDisplayed()
                            if (attempt < 15) reviewList.performTouchInput {
                                swipeUp(startY = height * .77f, endY = height * .53f, durationMillis = 310)
                            }
                        }
                        error("Timed Review text not visible after user scroll: $tagName")
                    }
                    for ((file, value) in companions.zip(expected)) {
                        if (value == null) reveal("STACK_ALIGNMENT_REASON_${file.path}")
                            .assertTextContains("Kept unchanged · Could not establish one consistent picture offset.")
                        val timing = reveal("STACK_ALIGNMENT_TIMING_${file.path}")
                        if (value == null) {
                            timing.assertTextContains("Offset (ms): " + if (file == companions.last()) "-75" else "+125")
                        } else {
                            val transition = when (file.path) {
                                companions[0].path -> "+60 → +0.132"
                                companions[1].path -> "-60 → +24.225"
                                companions[2].path -> "+0 → -17.676"
                                else -> error("Unexpected accepted fade row")
                            }
                            timing.assertTextContains("Current → proposed: $transition ms")
                        }
                        Log.i(tag, "STACK_URI_VISIBLE slot=${companions.indexOf(file) + 1} verified=true")
                    }
GA_DIRECT_AVC_URI_USER_REVIEW_END */

/* GA_DIRECT_AVC_URI_CONFIRMATION_BEGIN
                    if (shouldApply) {
                        // Keep the original assertion first. Observe a failure while the real window still exists.
                        val statusText = "Timing applied: $matchedCount/5"
                        val failure = try {
                            compose.onNodeWithText(statusText, substring = true).assertIsDisplayed()
                            null
                        } catch (e: AssertionError) { e }
                        Log.i(tag, "STACK_CONFIRM_APPLY firstVisible=${failure == null} motionMs=$resumeMs " +
                            "storedUs=${offsets().us()} allPlaying=${playingAll()} " +
                            "nativeAfterTap=${stats.lastVideoMs.get() > applyAt} hashes=${hashes.joinToString(",")}")
                        val started = SystemClock.elapsedRealtime()
                        for (delayMs in if (failure == null) listOf(0L) else listOf(0L, 250L, 1000L, 2500L)) {
                            val wait = started + delayMs - SystemClock.elapsedRealtime()
                            if (wait > 0) Thread.sleep(wait)
                            val fullLabel = "Align by picture · $statusText"
                            val exact = compose.onAllNodesWithText(fullLabel)
                                .fetchSemanticsNodes(atLeastOneRootRequired = false)
                            val generic = compose.onAllNodesWithText(statusText, substring = true)
                                .fetchSemanticsNodes(atLeastOneRootRequired = false)
                            val sheet = compose.onAllNodesWithTag("STACK_ALIGNMENT_REVIEW_LIST")
                                .fetchSemanticsNodes(atLeastOneRootRequired = false)
                            val button = compose.onAllNodesWithText("Align by picture")
                                .fetchSemanticsNodes(atLeastOneRootRequired = false)
                            val state = StackAlignmentController.state.value
                            val display = exact.size == 1 && compose.onNodeWithText(fullLabel).isDisplayed()
                            val bounds = exact.singleOrNull()?.boundsInRoot
                            val focused = onMain { window.decorView.hasWindowFocus() }
                            Log.i(tag, "STACK_CONFIRM_OBSERVE ageMs=${SystemClock.elapsedRealtime()-started} " +
                                "exact=${exact.size} generic=${generic.size} visible=$display sheet=${sheet.size} " +
                                "alignButton=${button.size} appFocus=$focused applied=${state.applied} " +
                                "matched=${state.matched} total=${state.total} belongs=${state.belongsTo(StackPlayback.state.value)} " +
                                "bounds=${bounds?.let { "${it.left},${it.top},${it.right},${it.bottom}" } ?: "none"}")
                            if (display) break
                        }
                        if (failure != null) throw failure
                    }
GA_DIRECT_AVC_URI_CONFIRMATION_END */

/* GA_DIRECT_AVC_BOUNDARY_BEGIN
                    val armName = requireNotNull(args.getString("gaBoundary"))
                    check(armName == "middle" || armName == "edge")
                    val target = if (armName == "middle") 29_000L else 69_250L
                    val applyButton = compose.onNodeWithTag("STACK_ALIGNMENT_APPLY")
                        .assertTextContains("Apply timing (3)").assertIsDisplayed()
                    val button = applyButton.fetchSemanticsNode()
                    val center = button.positionOnScreen + Offset(button.size.width * .5f, button.size.height * .5f)
                    check(center.x.isFinite() && center.y.isFinite() && button.size.width > 0 && button.size.height > 0)
                    val expectedUs = applied.us()
                    data class Point(val ms: Long, val pos: Long, val native: Int, val dropped: Int, val bits: String,
                        val states: String, val positions: String, val offsets: String, val running: Int,
                        val gate: Boolean, val primary: Int, val valid: Boolean, val faults: Boolean,
                        val decoderPresent: Boolean, val format: String, val epochCount: Int) {
                        fun fields() = "pos=$pos native=$native dropped=$dropped play=$bits states=$states positions=$positions " +
                            "offsets=$offsets running=$running gate=$gate primary=${this.primary} quality=$valid faults=$faults " +
                            "decoder=$decoderPresent format=${this.format} epochs=$epochCount"
                    }
                    // A renderer transition can remove the counter object temporarily. Preserve real deltas only.
                    val counterEpochs = java.util.IdentityHashMap<androidx.media3.exoplayer.DecoderCounters, Pair<Int, Int>>()
                    var renderedSeen = 0
                    var droppedSeen = 0
                    var counterMissing = 0
                    var counterRegressed = false
                    // This function runs only on the app main looper. Look up players by ID, never by display name.
                    fun point(): Point {
                        val group = StackPlayback.state.value
                        val live = requireNotNull(CloudDirectStackProbe.boundaryPlayers).invoke().toMap()
                        val voices = files.map { live[it.path] }
                        val fmt = player.videoFormat
                        val counters = player.videoDecoderCounters
                        if (counters == null) {
                            counterMissing++
                        } else {
                            counters.ensureUpdated()
                            val rendered = counters.renderedOutputBufferCount
                            val dropped = counters.droppedBufferCount
                            val last = counterEpochs.put(counters, rendered to dropped)
                            val frameDelta = rendered - (last?.first ?: 0)
                            val dropDelta = dropped - (last?.second ?: 0)
                            if (frameDelta < 0 || dropDelta < 0) counterRegressed = true
                            renderedSeen += frameDelta.coerceAtLeast(0)
                            droppedSeen += dropDelta.coerceAtLeast(0)
                        }
                        return Point(SystemClock.elapsedRealtime(), player.currentPosition, renderedSeen,
                            droppedSeen, voices.joinToString("") { if (it?.isPlaying == true) "1" else "0" },
                            voices.joinToString(",") { (it?.playbackState ?: -1).toString() },
                            voices.joinToString(",") { (it?.currentPosition ?: -1).toString() },
                            group.slots.map { it.alignmentOffsetUs }.us(), group.runningTracks, group.synchronizing,
                            files.indexOfFirst { it.path == group.primaryPath && it.path == player.currentMediaItem?.mediaId },
                            fmt?.width == 1920 && fmt.height == 1080 && kotlin.math.abs(fmt.frameRate - 30f) < .1f &&
                                player.playbackParameters.speed == 1f && VideoSurfaceOwner.state.value.owner == "BACKGROUND",
                            voices.any { it == null || it.playerError != null } || group.slots.size != 6 ||
                                group.slots.any { it.error != null || it.alignmentScale != 1.0 },
                            counters != null, fmt?.let { "${it.width}x${it.height}@${it.frameRate}" } ?: "-", counterEpochs.size)
                    }
                    val handler = Handler(android.os.Looper.getMainLooper())
                    val done = java.util.concurrent.CountDownLatch(1)
                    val samples = ArrayList<Point>()
                    val wraps = mutableListOf<String>()
                    var invoked = 0
                    var enter: Point? = null
                    val listener = object : Player.Listener {
                        override fun onPositionDiscontinuity(oldPosition: Player.PositionInfo, newPosition: Player.PositionInfo, reason: Int) {
                            val origin = enter ?: return
                            if (oldPosition.positionMs > 66_000 && newPosition.positionMs < 5_000) {
                                wraps += "${SystemClock.elapsedRealtime()-origin.ms}:${oldPosition.positionMs}:${newPosition.positionMs}:$reason"
                            }
                        }
                    }
                    val poll = object : Runnable {
                        override fun run() {
                            val first = enter ?: return
                            val sample = point()
                            samples += sample
                            if (sample.ms - first.ms >= 8_000L) done.countDown() else handler.postDelayed(this, 75L)
                        }
                    }
                    val originalWrite = onMain { requireNotNull(StackPlayback.alignmentsCommand) }
                    val physicalTap = { type: Int, down: Long ->
                        val event = android.view.MotionEvent.obtain(down, SystemClock.uptimeMillis(), type, center.x, center.y, 0)
                        try {
                            event.source = android.view.InputDevice.SOURCE_TOUCHSCREEN
                            check(instrumentation.uiAutomation.injectInputEvent(event, true)) { "Android did not inject the button touch" }
                        } finally { event.recycle() }
                    }
                    try {
                        val seekAt = SystemClock.elapsedRealtime()
                        onMain { StackPlayback.seek(target) }
                        await("six voices resume after production seek ($armName)", 10_000) {
                            playingAll() && stats.lastVideoMs.get() > seekAt && onMain {
                                player.currentPosition in (target - 100)..(target + 1_600) && player.duration == 72_000L
                            }
                        }
                        onMain {
                            check(offsets() == original && StackAlignmentController.state.value.belongsTo(StackPlayback.state.value))
                            player.addListener(listener)
                            StackPlayback.alignmentsCommand = { values ->
                                invoked++
                                val first = point()
                                enter = first
                                originalWrite(values)
                                handler.post(poll)
                            }
                        }
                        val tapMs = SystemClock.elapsedRealtime()
                        val down = SystemClock.uptimeMillis()
                        physicalTap(android.view.MotionEvent.ACTION_DOWN, down)
                        Thread.sleep(55)
                        physicalTap(android.view.MotionEvent.ACTION_UP, down)
                        check(done.await(14, TimeUnit.SECONDS)) { "Apply callback or timed per-voice samples missing ($armName)" }
                        val first = requireNotNull(enter)
                        val observations = onMain { samples.toList() }
                        val crossed = onMain { wraps.toList() }
                        val firstFrame = observations.firstOrNull { it.native > first.native }
                        fun allMotion(s: Point) = s.bits == "111111" && s.running == 6 && !s.gate &&
                            s.native > first.native && s.primary == 0 && !s.faults
                        val motion = observations.firstOrNull(::allMotion)
                        Log.i(tag, "STACK_BOUNDARY_BEGIN arm=$armName pid=${Process.myPid()} target=$target duration=72000 " +
                            "tapToCommand=${first.ms-tapMs} commits=$invoked proposal=${proposed.us()} " +
                            "evidence=${hashes.joinToString(",")} ${first.fields()}")
                        for (mark in listOf(0L, 250L, 1000L, 3000L, 5000L, 6500L, 8000L)) {
                            val s = observations.first { it.ms-first.ms >= mark }
                            Log.i(tag, "STACK_BOUNDARY_SAMPLE arm=$armName mark=$mark measured=${s.ms-first.ms} ${s.fields()}")
                        }
                        val backwards = (listOf(first) + observations).zipWithNext().count { (a,b) -> a.pos > 66_000 && b.pos < 5_000 }
                        var previous = ""
                        for (s in listOf(first) + observations) {
                            val flags = "${s.bits}/${s.states}/${s.running}/${s.gate}/${s.primary}/${s.faults}/${s.decoderPresent}/${s.epochCount}"
                            if (flags != previous) Log.i(tag, "STACK_BOUNDARY_CHANGE arm=$armName measured=${s.ms-first.ms} ${s.fields()}")
                            previous = flags
                        }
                        Log.i(tag, "STACK_BOUNDARY_END arm=$armName firstFrameMs=${firstFrame?.let { it.ms-first.ms } ?: -1} " +
                            "allMotionMs=${motion?.let { it.ms-first.ms } ?: -1} wrapSamples=$backwards wraps=${crossed.joinToString(",").ifEmpty { "-" }} " +
                            "offsetErrors=${observations.count { it.offsets != expectedUs }} samples=${observations.size} " +
                            "ownerApplied=${StackAlignmentController.state.value.applied} touch=android " +
                            "nullCounters=$counterMissing counterRegressed=$counterRegressed epochs=${counterEpochs.size}")
                    } finally {
                        onMain {
                            handler.removeCallbacks(poll)
                            player.removeListener(listener)
                            StackPlayback.alignmentsCommand = originalWrite
                        }
                    }
GA_DIRECT_AVC_BOUNDARY_END */

/* GA_DIRECT_AVC_CLUE_BEGIN
    // A single broad search proposes a time. Only the unchanged multi-scene scorer can accept it.
    private data class PictureClue(val windows: List<StackPictureWindow>, val lead: Int)
    private fun clueDot(a: StackPictureFrame, b: StackPictureFrame): Double {
        var sum = 0.0
        for (i in a.pixels.indices) sum += a.pixels[i] * b.pixels[i]
        return sum.coerceIn(-1.0, 1.0)
    }
    private fun clueNearest(frames: List<StackPictureFrame>, time: Long): StackPictureFrame? {
        val raw = frames.binarySearchBy(time) { it.timeUs }
        if (raw >= 0) return frames[raw]
        val i = -raw - 1
        val left = frames.getOrNull(i-1)
        val right = frames.getOrNull(i)
        return (if (left != null && (right == null || time-left.timeUs <= right.timeUs-time)) left else right)
            ?.takeIf { kotlin.math.abs(it.timeUs-time) <= 55_000L }
    }
    private fun clueSignature(frames: List<StackPictureFrame>, w: StackPictureWindow): List<StackPictureFrame> =
        (w.startUs+65_000L until w.endUs-65_000L step 125_000L).mapNotNull { clueNearest(frames,it) }
    private fun choosePictureClue(frames: List<StackPictureFrame>, original: List<StackPictureWindow>,
                                  checkTime: () -> Unit, sixSeconds: Boolean = false, beforeAfter: Boolean = false): PictureClue? {
        if (original.size != 3) return null
        val choices = original.map { w ->
            val block = frames.filter { it.timeUs in w.startUs until w.endUs }
            if (block.size < 24) return null
            // Count separated changes rather than letting one long strobe or dissolve win by size.
            var prior = Long.MIN_VALUE / 2
            val changes = ArrayList<Long>()
            for ((a,b) in block.zipWithNext()) {
                if (b.timeUs-a.timeUs <= 100_000L && 1.0-clueDot(a,b) > .006) {
                    if (b.timeUs-prior > 180_000L) changes.add(b.timeUs)
                    prior = b.timeUs
                }
            }
            if (beforeAfter) {
                val stable=pairedCutIndices(block).map { block[it].timeUs }
                // Do not double-count the first cut in a fast sequence as a motion event.
                changes.removeAll { t->stable.any { kotlin.math.abs(it-t)<=55_000L } }
                changes.addAll(stable)
            }
            var best = w
            var merit = Double.NEGATIVE_INFINITY
            var enoughChanges = false
            val lengths = if (sixSeconds) listOf(6_000_000L) else listOf(3_000_000L,4_000_000L,5_000_000L,6_000_000L,7_000_000L,8_000_000L)
            for (length in lengths) {
                if (length>w.endUs-w.startUs) continue
                var found = false
                for (begin in w.startUs..w.endUs-length step 250_000L) {
                    checkTime()
                    val span = StackPictureWindow(begin,begin+length)
                    val events = changes.count { it in begin+200_000L until span.endUs-200_000L }
                    if (!sixSeconds && events<8 && length<w.endUs-w.startUs) continue
                    val sig = clueSignature(block,span)
                    if (sig.size<16) continue
                    // A sequence also visible a little earlier/later is a poor identifying clue.
                    val rival = (250_000L..2_000_000L step 125_000L).flatMap { listOf(-it,it) }.maxOf { lag ->
                        val sims = sig.mapNotNull { a -> clueNearest(block,a.timeUs+lag)?.let { clueDot(a,it) } }
                        if (sims.size*2 >= sig.size) sims.average() else -1.0
                    }
                    val v = 1.0-rival + minOf(events,12)*.002
                    if ((!sixSeconds || (events>=8)==enoughChanges) && v>merit ||
                        (sixSeconds && events>=8 && !enoughChanges)) {
                        merit=v; best=span; enoughChanges=events>=8
                    }
                    found = true
                }
                if (found) break
            }
            if (sixSeconds && (best.endUs-best.startUs!=6_000_000L || !merit.isFinite())) return null
            Triple(best,merit,enoughChanges)
        }
        val lead = choices.indices.filter { !sixSeconds || choices[it].third }.maxByOrNull { choices[it].second } ?: return null
        if (!choices[lead].second.isFinite()) return null
        return PictureClue(choices.map { it.first },lead)
    }
    private fun findPictureClue(primary: List<StackPictureFrame>, lead: StackPictureWindow,
                                other: List<StackPictureFrame>, max: Long, checkTime: () -> Unit,
                                receipt: ((String)->Unit)? = null): Long? {
        val sig=clueSignature(primary,lead)
        if (sig.size<16) return null
        val scores=(-max..max step 20_000L).map { shift ->
            checkTime()
            val sims=sig.mapNotNull { a -> clueNearest(other,a.timeUs+shift)?.let { clueDot(a,it) } }
            shift to if (sims.size*10>=sig.size*9) sims.average() else -1.0
        }
        val best=scores.maxBy { it.second }
        val rival=scores.filter { kotlin.math.abs(it.first-best.first)>=250_000L }.maxBy { it.second }
        if (receipt!=null) {
            val witness=sig.mapNotNull { a ->
                val hit=clueNearest(other,a.timeUs+best.first) ?: return@mapNotNull null
                val alt=clueNearest(other,a.timeUs+rival.first) ?: return@mapNotNull null
                (clueDot(a,hit)-clueDot(a,alt)) to listOf(a.timeUs,hit.timeUs,alt.timeUs)
            }.maxByOrNull { it.first }
            receipt(listOf(best.first,best.second,rival.first,rival.second).joinToString(":")+":"+
                (witness?.second?.joinToString(":") ?: "no-common-frame"))
        }
        return best.first.takeIf { best.second>=.76 && best.second-rival.second>=.065 }
    }
GA_DIRECT_AVC_CLUE_END */

/* GA_DIRECT_AVC_CLUE_CUT_FADE_BEGIN
    private var keepFadePixels=false
    // Only the test candidate retains the already decoded 16x16 luma bytes. Never a second decode.
    private val fadePixels=java.util.IdentityHashMap<StackPictureFrame,ByteArray>()
    private fun pictureMedian(v: List<Double>):Double {
        val s=v.sorted()
        return (s[(s.size-1)/2]+s[s.size/2])/2
    }
    private fun measuredStep(f:List<StackPictureFrame>):Long? {
        val s=f.zipWithNext { x,y -> y.timeUs-x.timeUs }.filter { it in 1L..125_000L }.sorted()
        return s.getOrNull(s.size/2)
    }
    private fun pairedCutIndices(f:List<StackPictureFrame>):List<Int> {
        val dt=measuredStep(f) ?: return emptyList()
        return (2 until f.size-1).filter { i ->
            (i-1..i+1).all { j->f[j].timeUs-f[j-1].timeUs in dt/2..3*dt/2 } &&
                clueDot(f[i-1],f[i])<.50 && clueDot(f[i-2],f[i-1])>=.98 && clueDot(f[i],f[i+1])>=.98
        }
    }
    // Equal cadence only. A unique ordered pair identifies a cut; a timestamp alone cannot.
    private fun fastCutFit(ref:List<StackPictureFrame>,other:List<StackPictureFrame>,plan:List<StackPictureWindow>,
                           original:Long,deadline:Long):SoftFit? {
        val cuts=pairedCutIndices(ref)
        if (cuts.zipWithNext().count { (x,y)->ref[y].timeUs-ref[x].timeUs in 1L..180_000L }<6) return null
        val targets=pairedCutIndices(other)
        val shifts=List(plan.size) { mutableListOf<Double>() }
        val used=HashSet<Int>()
        for (i in cuts) {
            checkDeadline(deadline)
            val r=plan.indexOfFirst { ref[i-1].timeUs>=it.startUs && ref[i].timeUs<it.endUs }
            if (r<0) continue
            val hits=targets.filter { j->
                kotlin.math.abs(other[j].timeUs-ref[i].timeUs)<=quick.maxShiftUs &&
                    clueDot(ref[i-1],other[j-1])>=.94 && clueDot(ref[i],other[j])>=.94
            }
            if (hits.isEmpty()) continue
            if (hits.size!=1 || !used.add(hits.single())) return SoftFit(null,"cutpair-ambiguous")
            shifts[r].add((other[hits.single()].timeUs-ref[i].timeUs).toDouble())
        }
        val counts=IntArray(plan.size) { shifts[it].size }
        if (counts.any { it<6 }) return SoftFit(null,"cutpair-unsupported",counts)
        val center=pictureMedian(shifts.map(::pictureMedian))
        val within=shifts.flatten().maxOf { kotlin.math.abs(it-center) }
        if (within>1_000 || kotlin.math.abs(center-original)>(measuredStep(ref) ?: 0))
            return SoftFit(null,"cutpair-inconsistent",counts)
        return SoftFit(center.roundToLong(),"cutpair",counts,within.roundToLong())
    }
    // The median of 16 local measurements prevents a moving caption from setting the fade clock.
    private fun tileMiddle(v:DoubleArray,n:Int):Double {
        java.util.Arrays.sort(v,0,n)
        return (v[(n-1)/2]+v[n/2])/2
    }
    private fun observedFades(f:List<StackPictureFrame>,deadline:Long):List<Ramp> {
        val dt=measuredStep(f) ?: return emptyList()
        val px=f.map { fadePixels.getValue(it) }
        val side=STACK_PICTURE_GRID
        check(side==16)
        val tiles=DoubleArray(16)
        fun index(tile:Int,k:Int)=((tile/4)*4+k/4)*side+(tile%4)*4+k%4
        fun pixel(p:ByteArray,i:Int)=p[i].toInt() and 255
        fun stable(a:ByteArray,b:ByteArray):Boolean {
            for (t in tiles.indices) {
                var delta=0
                for (k in 0 until 16) { val j=index(t,k); delta+=kotlin.math.abs(pixel(b,j)-pixel(a,j)) }
                tiles[t]=delta/16.0
            }
            return tileMiddle(tiles,16)<=3.0
        }
        fun ramp(l:Int,r:Int):Ramp? {
            if (l<0 || r>f.lastIndex || f[r].timeUs-f[l].timeUs !in 120_000L..850_000L ||
                clueDot(f[l],f[r])>.55 || (l+1..r).any { f[it].timeUs-f[it-1].timeUs !in dt/2..dt*3/2 }) return null
            val a=px[l];val b=px[r]
            val norms=IntArray(16)
            val delta=IntArray(side*side) { j->pixel(b,j)-pixel(a,j) }
            for (t in norms.indices) for (k in 0 until 16) { val d=delta[index(t,k)];norms[t]+=d*d }
            if (norms.count { it>=1600 }<8) return null
            val levels=(l..r).map { i->
                var n=0
                for (t in norms.indices) if (norms[t]>=1600) {
                    var projection=0
                    for (k in 0 until 16) { val j=index(t,k);projection+=(pixel(px[i],j)-pixel(a,j))*delta[j] }
                    tiles[n++]=projection.toDouble()/norms[t]
                }
                tileMiddle(tiles,n)
            }
            if (levels.count { it in .06.. .94 }<3 || levels.zipWithNext().any { (x,y)->y-x !in -.025.. .53 })
                return null
            val times=DoubleArray(3)
            for (k in times.indices) {
                val v=(k+1)*.25
                val i=(1 until levels.size).singleOrNull { levels[it-1]<v && levels[it]>=v } ?: return null
                val t=f[l+i-1].timeUs
                times[k]=t+(f[l+i].timeUs-t)*(v-levels[i-1])/(levels[i]-levels[i-1])
            }
            return Ramp(f[l],f[r],times)
        }
        val result=ArrayList<Ramp>()
        var last=-1
        for (i in 1 until f.size) {
            if (i%32==0) checkDeadline(deadline)
            if (f[i].timeUs-f[i-1].timeUs !in dt/2..dt*3/2) { last=-1;continue }
            if (!stable(px[i-1],px[i])) continue
            if (last>=1 && i-last>=4) ramp(last-1,i)?.let(result::add)
            last=i
        }
        return result
    }
    private data class FadeProof(val fit:SoftFit,val interval:CutEstimate?=null)
    private fun sharedFadeProof(a:List<Ramp>,b:List<Ramp>,plan:List<StackPictureWindow>,
                                hard:CutEstimate,deadline:Long):FadeProof {
        val counts=IntArray(plan.size)
        fun refuse(reason:String)=FadeProof(SoftFit(null,reason,counts))
        val low=hard.low ?: return refuse("fade-no-cut-bound")
        val high=hard.high ?: return refuse("fade-no-cut-bound")
        if (hard.status!="bounded" || hard.counts.size!=plan.size || hard.counts.any { it<6 }) return refuse("fade-no-cut-bound")
        val medians=List(plan.size) { mutableListOf<Double>() }
        val phases=ArrayList<Double>()
        val used=HashSet<Long>()
        for (p in a) {
            checkDeadline(deadline)
            val region=plan.indexOfFirst { p.old.timeUs>=it.startUs && p.new.timeUs<it.endUs }
            if (region<0) continue
            val possible=b.filter { q->kotlin.math.abs(q.times[1]-p.times[1])<=quick.maxShiftUs &&
                clueDot(p.old,q.old)>=.94 && clueDot(p.new,q.new)>=.94 }
            if (possible.isEmpty()) continue
            if (possible.size!=1 || !used.add(possible.single().old.timeUs)) return refuse("fade-ambiguous")
            val q=possible.single()
            val s=p.times.indices.map { k->q.times[k]-p.times[k] }
            if (s.max()-s.min()>8_000) return refuse("fade-shape-conflict")
            val v=pictureMedian(s)
            if (v<=low || v>=high) return refuse("fade-cut-conflict")
            medians[region].add(v);phases.addAll(s);counts[region]++
        }
        // Six cut pairs in EACH region are already mandatory. Now add independent fading events:
        // at least one for estimating and one disjoint event for checking in each region.
        if (counts.any { it<2 }) return refuse("fade-insufficient")
        val estimate=pictureMedian(medians.map { events->pictureMedian(events.filterIndexed { i,_->i%2==0 }) })
        val hold=medians.maxOf { events->events.filterIndexed { i,_->i%2==1 }.maxOf { kotlin.math.abs(it-estimate) } }
        val spread=phases.maxOf { kotlin.math.abs(it-estimate) }
        if (hold>6_000 || spread>6_000) return refuse("fade-inconsistent")
        // Empirical tolerance, not a guarantee about unseen video. Include every observed
        // phase deviation plus 1 ms for sampling/quantization, then require one frame choice.
        val radius=kotlin.math.ceil(spread).toLong()+1_000L
        val center=estimate.roundToLong()
        val lo=maxOf(low,center-radius);val hi=minOf(high,center+radius)
        if (center !in (lo+1) until hi) return refuse("fade-cut-conflict")
        return FadeProof(SoftFit(center,"cut-and-fade",counts,hold.roundToLong()),CutEstimate(center,"bounded",counts,lo,hi))
    }

    @Test fun sharedFadeTimingAndVetoChallenges() {
        val limit=System.nanoTime()+15_000_000_000L
        val rnd=java.util.Random(18721)
        fun image()=IntArray(256) { 35+rnd.nextInt(185) }
        val old=image();val new=image()
        fun sequence(fps:Int,delay:Long,overlay:Boolean):List<StackPictureFrame> = (0 until 2*fps).map { i->
            val t=i*1_000_000L/fps
            val p=((t-delay-310_000)/240_000.0).coerceIn(0.0,1.0)
            val gray=FloatArray(256) { j->
                val v=(old[j]+p*(new[j]-old[j])).roundToLong().toInt()
                (if (overlay && j/16 in 5..6 && j%16 in 3..8) (v+(if (i%3==0) 50 else 210))/2 else v).toFloat()
            }
            requireNotNull(stackPictureFrame(t,gray)).also { f->fadePixels[f]=ByteArray(gray.size) { gray[it].toInt().toByte() } }
        }
        val reference=observedFades(sequence(24,0,false),limit).single()
        val target=observedFades(sequence(30,13_000,true),limit).single()
        check(target.times.indices.all { kotlin.math.abs(target.times[it]-reference.times[it]-13_000)<3_000 })
        fun edge(t:Long):StackPictureFrame {
            val p=image()
            return requireNotNull(stackPictureFrame(t,FloatArray(256) { p[it].toFloat() }))
        }
        val plan=(0..2).map { StackPictureWindow(it*10_000_000L,it*10_000_000L+6_000_000) }
        val lead=plan.flatMap { w->(0..2).map { i->
            val t=w.startUs+500_000+i*900_000L
            Ramp(edge(t),edge(t+250_000),doubleArrayOf(t+62_500.0,t+125_000.0,t+187_500.0))
        } }
        val companion=lead.map { p->Ramp(p.old.copy(timeUs=p.old.timeUs+13_000),p.new.copy(timeUs=p.new.timeUs+13_000),
            DoubleArray(3) { i->p.times[i]+13_000 }) }
        val hard=CutEstimate(15_000,"bounded",intArrayOf(7,8,7),3_000L,26_000L)
        fun checkCase(b:List<Ramp>,bound:CutEstimate=hard)=sharedFadeProof(lead,b,plan,bound,limit)
        check(checkCase(companion).fit.us==13_000L)
        val sameMiddle=companion.map { p->p.copy(times=doubleArrayOf(p.times[0]-12_000,p.times[1],p.times[2]+12_000)) }
        check(checkCase(sameMiddle).fit.reason=="fade-shape-conflict")
        check(checkCase(companion+companion.first()).fit.reason=="fade-ambiguous")
        check(checkCase(companion.filterIndexed { i,_->i!=1 && i!=2 }).fit.reason=="fade-insufficient")
        check(checkCase(companion,hard.copy(counts=intArrayOf(5,8,7))).fit.reason=="fade-no-cut-bound")
        val drifting=companion.mapIndexed { i,p-> if (i in 3..5) p.copy(times=DoubleArray(3) { p.times[it]+9_000 }) else p }
        check(checkCase(drifting).fit.reason=="fade-inconsistent")
        println("CUT_FADE_CHALLENGE rawMixedCadence=true shapeVeto=true duplicateVeto=true missingRegionVeto=true insufficientCutsVeto=true driftVeto=true")
    }
GA_DIRECT_AVC_CLUE_CUT_FADE_END */

/* GA_DIRECT_AVC_CLUE_EXTEND_BEGIN
    private class CluePictureCache(
        private val fetch: (List<StackPictureWindow>) -> List<StackPictureFrame>,
        initial: List<StackPictureWindow> = emptyList(), initialFrames: List<StackPictureFrame> = emptyList()
    ) {
        private val covered = initial.toMutableList()
        private var pictures = initialFrames
        fun get(plan: List<StackPictureWindow>): List<StackPictureFrame> {
            val missing = mutableListOf<StackPictureWindow>()
            for (w in plan.sortedBy { it.startUs }) {
                var start = w.startUs
                for (p in covered.sortedBy { it.startUs }) {
                    if (p.endUs <= start || p.startUs >= w.endUs) continue
                    if (p.startUs > start) missing.add(StackPictureWindow(start, p.startUs))
                    start = maxOf(start, p.endUs)
                }
                if (start < w.endUs) missing.add(StackPictureWindow(start,w.endUs))
                covered.add(w)
            }
            if (missing.isNotEmpty()) pictures = (pictures + fetch(missing)).sortedBy { it.timeUs }
            return pictures.filter { f -> plan.any { f.timeUs in it.startUs until it.endUs } }
        }
    }

    // Bounds from a hard cut are open. Compare displayed pictures on measured timestamps,
    // not rounded frame numbers; never use the independent test windows here.
    private fun clueFrameCertain(ref:List<StackPictureFrame>, other:List<StackPictureFrame>,
                                 plan:List<StackPictureWindow>, fit:CutEstimate): Boolean {
        val low=fit.low ?: return false
        val high=fit.high ?: return false
        if (high-low < 2L) return false
        fun displayed(t:Long):Int {
            val hit=other.binarySearchBy(t) { it.timeUs }
            val at=if (hit>=0) hit else -hit-2
            if (at<0 || at>=other.lastIndex || other[at+1].timeUs-other[at].timeUs>125_000L) return -1
            return at
        }
        return plan.all { w ->
            var compared=0
            for (f in ref) {
                if (f.timeUs !in w.startUs until w.endUs) continue
                val start=displayed(f.timeUs+low+1L)
                val end=displayed(f.timeUs+high-1L)
                if (start<0 || end<0) continue
                if (start!=end) return false
                compared++
            }
            compared>=6
        }
    }

    private data class AdaptiveClueResult(val shift:Long?, val reason:String, val steps:String)

    private fun extendWeakClue(refCache:CluePictureCache, companion:CluePictureCache,
                               choice:PictureClue, guess:Long, duration:Long, deadline:Long, cutFade:Boolean=false):AdaptiveClueResult {
        val plan=choice.windows.toMutableList()
        val steps=mutableListOf<String>()
        val clock={ checkDeadline(deadline) }
        check(plan.all { it.endUs-it.startUs==6_000_000L })
        while (true) {
            clock()
            val ref=refCache.get(plan)
            val targets=plan.mapIndexed { i,w ->
                val a=if (i==choice.lead) minOf(w.startUs+guess-150_000L,choice.windows[i].startUs-quick.maxShiftUs) else w.startUs+guess-150_000L
                val b=if (i==choice.lead) maxOf(w.endUs+guess+150_000L,choice.windows[i].endUs+quick.maxShiftUs) else w.endUs+guess+150_000L
                StackPictureWindow(maxOf(0L,a),minOf(duration,b))
            }
            val other=companion.get(targets)
            val coarse=prepareStackPictureReference(ref,clock)?.let { estimateStackPictureOffset(it,other,quick,clock) }?.offsetUs?.roundToLong()
            val hard=cutBounds(ref,other,plan,coarse,deadline)
            var fit=softFit(ref,other,plan,coarse,hard,deadline)
            var evidence=hard
            var uncertain=hard.status=="bounded" && !clueFrameCertain(ref,other,plan,hard)
            var veto=false
            var proofNote="-"
            var needFades:IntArray?=null
            if (cutFade && hard.status=="original-cadence" && coarse!=null) {
                fastCutFit(ref,other,plan,coarse,deadline)?.let { fit=it;proofNote="fast."+it.counts.joinToString(".") }
            } else if (cutFade && uncertain) {
                val proof=sharedFadeProof(observedFades(ref,deadline),observedFades(other,deadline),plan,hard,deadline)
                val span=proof.interval
                proofNote=proof.fit.reason+"."+proof.fit.counts.joinToString(".")+"."+proof.fit.holdError
                when {
                    span!=null -> {
                        evidence=span
                        uncertain=!clueFrameCertain(ref,other,plan,span)
                        if (!uncertain) fit=proof.fit
                    }
                    proof.fit.reason=="fade-insufficient" -> needFades=proof.fit.counts
                    else -> { veto=true;fit=proof.fit }
                }
            }
            val short=when {
                hard.status=="unsupported" && hard.counts.any { it>0 } -> hard.counts
                fit.reason=="soft-unsupported" && fit.counts.any { it>0 } -> fit.counts
                else -> null
            }
            val lengths=plan.map { (it.endUs-it.startUs)/1_000_000L }
            val counts=if (short!=null) short else if (hard.status=="unsupported") fit.counts else hard.counts
            steps.add(lengths.joinToString(".")+":"+counts.joinToString(".")+":"+fit.reason+":"+
                    (fit.us?.toString() ?: "_")+":"+(evidence.low?.toString() ?: "_")+":"+(evidence.high?.toString() ?: "_")+
                    ":"+(if (uncertain) "multi" else if (hard.status=="bounded") "one" else "_")+":"+proofNote)
            val eligible=plan.indices.filter { lengths[it]<10L }
            val lacking=needFades?.let { n->eligible.filter { n[it]<2 }.minByOrNull { n[it] } }
            val weak=when {
                veto -> null
                short!=null -> eligible.filter { short[it]<6 }.minWithOrNull(compareBy<Int> { short[it] }.thenBy { lengths[it] })
                lacking!=null -> lacking
                uncertain -> {
                    // A region whose own interval already fixes the displayed frame is not weak.
                    eligible.mapNotNull { i ->
                        val w=plan[i]
                        val single=ref.filter { it.timeUs in w.startUs until w.endUs }
                        val bound=cutBounds(single,other,listOf(w),coarse,deadline)
                        if (clueFrameCertain(single,other,listOf(w),bound)) null else
                            i to if (bound.low!=null && bound.high!=null) bound.high-bound.low else Long.MAX_VALUE
                    }.sortedWith(compareByDescending<Pair<Int,Long>> { it.second }.thenBy { lengths[it.first] }.thenBy { it.first }).firstOrNull()?.first
                }
                else -> null
            }
            if (weak==null) {
                return AdaptiveClueResult(if (uncertain) null else fit.us,
                    if (uncertain && !veto) "hard-frame-ambiguous" else fit.reason,steps.joinToString("/"))
            }
            val length=(lengths[weak]+2L)*1_000_000L
            val mid=(choice.windows[weak].startUs+choice.windows[weak].endUs)/2
            val start=(mid-length/2).coerceIn(0L,duration-length)
            plan[weak]=StackPictureWindow(start,start+length)
        }
    }
GA_DIRECT_AVC_CLUE_EXTEND_END */

/* GA_DIRECT_AVC_CLUE_HOST_BEGIN
    @Test fun shortPictureClueProbe() {
        val arm=requireNotNull(System.getenv("GA_CLUE_ARM"))
        check(arm in listOf("baseline","clue","adaptive","cutfade","reuse"))
        keepFadePixels=arm=="cutfade" || arm=="reuse"
        val proofMode=System.getenv("GA_READER_PROOF")
        val prove=proofMode=="exact" || proofMode=="mutate-pts"
        val group=requireNotNull(System.getenv("GA_CLUE_SET"))
        val groups=when(group) {
            "six" -> listOf("3")
            "first" -> listOf("3","0","1","2","clean","edit","wide")
            "mixed" -> listOf("0")
            "mainControls" -> listOf("3","1","2","clean","edit","wide")
            "cutMain" -> listOf("3","1","2","edit","wide")
            "cleanOnly" -> listOf("clean")
            "warm" -> listOf("3","3")
            else -> error("Unknown generated fixture group")
        }
        for (g in groups) {
            fadePixels.clear()
            val originalPaths=when(g) {
                "clean" -> listOf("reference","shift-500ms","shift-250ms","unrelated","shift-1000ms","shift-1500ms").map { "hd/$it.mp4" }
                "edit" -> listOf("hd/reference.mp4","hd/edited-offsets.mp4")
                "wide" -> listOf("small/reference.mp4","small/shift-27s.mp4")
                else -> (0 until if(g=="0" || g=="3") 6 else 2).map { "hd/editmix-$g-$it.mp4" }
            }
            val paths=if (System.getenv("GA_CLUE_BLIND_REPLAY")=="on") originalPaths.mapIndexed { i, path ->
                "${path.substringBefore('/')}/p73-blind/$g-$i.mp4"
            } else originalPaths
            val duration=if(g=="wide") 36_000_000L else 72_000_000L
            val outputFrames=java.util.concurrent.atomic.AtomicInteger()
            val pairedLoad=g=="3" || (System.getenv("GA_CLUE_CUT_FADE")=="on" && g in listOf("0","clean"))
            val load=if (pairedLoad) ProcessBuilder("ffmpeg","-v","error","-nostdin","-stats_period","0.1",
                "-progress","pipe:1","-re","-stream_loop","-1","-threads","1","-i",root.resolve("hd/editmix-3-0.mp4").toString(),
                "-map","0:v:0","-an","-f","null","-").redirectError(ProcessBuilder.Redirect.INHERIT).start() else null
            try {
            if (load!=null) {
                kotlin.concurrent.thread(isDaemon=true,name="generated-play-progress") {
                    load.inputStream.bufferedReader().useLines { lines -> lines.forEach { line ->
                        if (line.startsWith("frame=")) line.substringAfter('=').trim().toIntOrNull()?.let(outputFrames::set)
                    } }
                }
                val limit=System.nanoTime()+12_000_000_000L
                while (outputFrames.get()<45) { check(load.isAlive && System.nanoTime()<limit); Thread.sleep(10) }
            }
            val loadFirst=outputFrames.get()
            val begin=System.nanoTime()
            val deadline=begin+45_000_000_000L
            val clock={ checkDeadline(deadline) }
            val all=ArrayList<Read>()
            val pool=if (arm=="reuse") ActiveReaders(paths.first(),root,deadline) else null
            try {
            val receipts=sortedMapOf<Int,MessageDigest>()
            fun acquire(path:String,plan:List<StackPictureWindow>):List<StackPictureFrame> {
                decodedEvidence=if (prove) MessageDigest.getInstance("SHA-256") else null
                perturbNextObservedPts=proofMode=="mutate-pts"
                val r=pool?.fetch(path,plan) ?: read(path,plan,deadline)
                all.add(r)
                if (prove) {
                    val slot=paths.indexOf(path)
                    check(slot>=0)
                    val hash=receipts.getOrPut(slot) { MessageDigest.getInstance("SHA-256") }
                    // RawHash covers every native luma sample + PTS. D includes preroll; selectedHash covers the scorer input.
                    val line=listOf(plan,r.packets,r.output,r.raw,r.frames.size,r.packetHash,
                        hex(requireNotNull(decodedEvidence)),r.rawHash,selectedHash(plan,r.frames)).joinToString("|")+"\n"
                    hash.update(line.toByteArray(Charsets.UTF_8))
                    decodedEvidence=null
                }
                return r.frames
            }
            val original=stackPictureWindows(duration,quick)
            val ref=acquire(paths.first(),original)
            val choice=if (arm!="baseline") choosePictureClue(ref,original,clock,sixSeconds=arm=="adaptive" || keepFadePixels,
                beforeAfter=keepFadePixels) else null
            val windows=choice?.windows ?: original
            val refUsed=ref.filter { f->windows.any { f.timeUs in it.startUs until it.endUs } }
            val anchors=prepareStackPictureReference(refUsed,clock)
            val offsets=ArrayList<Long?>()
            val reasons=ArrayList<String>()
            val trials=ArrayList<String>()
            val rivals=ArrayList<String>()
            val refCache=CluePictureCache({ w->acquire(paths.first(),w) },original,ref)
            for (path in paths.drop(1)) {
                val other:List<StackPictureFrame>
                if (arm=="baseline") {
                    other=acquire(path,stackPictureCompanionWindows(windows,duration,quick))
                } else {
                    if (choice==null || anchors==null) { offsets.add(null); reasons.add("weak-reference"); continue }
                    val anchor=windows[choice.lead]
                    val near=acquire(path,stackPictureCompanionWindows(listOf(anchor),duration,quick))
                    val rememberRival:((String)->Unit)?=if(keepFadePixels) { proof -> rivals.add("${offsets.size+1}=$proof"); Unit } else null
                    val guess=findPictureClue(refUsed,anchor,near,quick.maxShiftUs,clock,rememberRival)
                    if (guess==null) { offsets.add(null); reasons.add("weak-or-repeated-clue"); continue }
                    if (arm=="adaptive" || keepFadePixels) {
                        val nearPlan=stackPictureCompanionWindows(listOf(anchor),duration,quick)
                        val cache=CluePictureCache({ w->acquire(path,w) },nearPlan,near)
                        val result=extendWeakClue(refCache,cache,choice,guess,duration,deadline,keepFadePixels)
                        trials.add("${offsets.size+1}=${result.steps}")
                        offsets.add(result.shift); reasons.add(result.reason); continue
                    }
                    val confirm=windows.filterIndexed { i,_->i!=choice.lead }.map { w->
                        StackPictureWindow(maxOf(0L,w.startUs+guess-150_000L),minOf(duration,w.endUs+guess+150_000L))
                    }
                    other=(near+acquire(path,confirm)).sortedBy { it.timeUs }
                }
                val coarse=anchors?.let { estimateStackPictureOffset(it,other,quick,clock) }?.offsetUs?.roundToLong()
                val hard=cutBounds(refUsed,other,windows,coarse,deadline)
                val fit=softFit(refUsed,other,windows,coarse,hard,deadline)
                offsets.add(fit.us); reasons.add(fit.reason)
            }
            pool?.close()
            clock()
            val elapsed=System.nanoTime()-begin
            val loadLast=outputFrames.get()
            val pid=java.io.File("/proc/self/stat").readText().substringBefore(' ')
            println("CLUE_RUN arm=$arm group=$g pid=$pid wallNs=$elapsed playbackFirst=$loadFirst playbackLast=$loadLast " +
                "offsetUs=${offsets.joinToString(",")} reasons=${reasons.joinToString(",")} lead=${choice?.lead ?: -1} " +
                "windows=${windows.joinToString(",") { "${it.startUs}:${it.endUs}" }} reads=${all.size} " +
                "packets=${all.sumOf { it.packets }} decoded=${all.sumOf { it.output }} scored=${all.sumOf { it.frames.size }} " +
                "seekNs=${all.sumOf { it.seekNs }} decodeNs=${all.sumOf { it.decodeNs }} gridNs=${all.sumOf { it.lumaNs }} " +
                "outsideReadNs=${elapsed-all.sumOf { it.nativeNs+it.sampleNs }} trials=${trials.joinToString(";").ifEmpty { "-" }} "+
                "rivals=${rivals.joinToString(";").ifEmpty { "-" }} opens=${pool?.opened ?: all.size} " +
                "maxActive=${pool?.peak ?: 1} evidence=${receipts.entries.joinToString(";") { "${it.key}=${hex(it.value)}" }.ifEmpty { "-" }}")
            } finally { pool?.close(); decodedEvidence=null }
            } finally {
                if (load!=null) { load.destroy(); if (!load.waitFor(2,TimeUnit.SECONDS)) load.destroyForcibly().waitFor() }
            }
        }
    }
GA_DIRECT_AVC_CLUE_HOST_END */

/* GA_DIRECT_AVC_READER_POOL_BEGIN
    private var decodedEvidence: MessageDigest? = null
    private var perturbNextObservedPts=false

    // One leader and one companion, in series. A cold trial owns all handles it opens.
    private inner class ActiveReaders(val leader:String, val home:Path, val deadline:Long) : AutoCloseable {
        private val sessions=LinkedHashMap<String,Session>()
        private val watchdog=java.util.concurrent.ScheduledThreadPoolExecutor(1) { r ->
            Thread(r,"synthetic-reader-deadline").apply { isDaemon=true }
        }.apply { removeOnCancelPolicy=true }
        var opened=0
            private set
        var peak=0
            private set
        private var closed=false

        inner class Session(name:String) : AutoCloseable {
            val out=Files.createTempFile(home,"session-", ".frames")
            val process=try {
                val hd=name.startsWith("hd/")
                ProcessBuilder(home.resolve("direct-avc-reader").toString(),home.resolve(name).toString(),
                    if (hd) "1920" else "320",if (hd) "1080" else "192",out.toString())
                    .redirectError(ProcessBuilder.Redirect.INHERIT).start()
            } catch (e:java.io.IOException) { Files.deleteIfExists(out); throw e }
            private val alarm=watchdog.schedule({ process.destroyForcibly(); Unit },
                (deadline-System.nanoTime()).coerceAtLeast(0L),TimeUnit.NANOSECONDS)
            private val commands=process.outputStream.bufferedWriter(Charsets.US_ASCII)
            fun request(plan:List<StackPictureWindow>) {
                require(plan.size in 1..4)
                commands.write(plan.joinToString(" ",prefix="${plan.size} ",postfix="\n") { "${it.startUs} ${it.endUs}" })
                commands.flush()
                check(process.inputStream.read()=='K'.code) { "Reusable native reader refused a window" }
            }
            override fun close() {
                try {
                    commands.close()
                    check(process.waitFor((deadline-System.nanoTime()).coerceAtLeast(0L),TimeUnit.NANOSECONDS)
                        && process.exitValue()==0) { "Native reader did not close inside its scan" }
                } finally {
                    alarm.cancel(false)
                    if (process.isAlive) process.destroyForcibly()
                    process.inputStream.close()
                    Files.deleteIfExists(out)
                }
            }
        }
        fun fetch(name:String,plan:List<StackPictureWindow>):Read {
            check(!closed); checkDeadline(deadline)
            val start=System.nanoTime()
            val session=sessions[name] ?: run {
                if (name!=leader) sessions.keys.firstOrNull { it!=leader }?.let { old ->
                    sessions.remove(old)!!.close()
                }
                Session(name).also { sessions[name]=it; opened++; peak=maxOf(peak,sessions.size); check(peak<=2) }
            }
            session.request(plan)
            val nativeNs=System.nanoTime()-start
            return DataInputStream(Files.newInputStream(session.out).buffered()).use {
                parse(it,plan,deadline).copy(nativeNs=nativeNs)
            }
        }
        override fun close() {
            if (closed) return
            closed=true
            val remaining=sessions.values.toList()
            try { remaining.firstOrNull()?.close() }
            finally { try { remaining.getOrNull(1)?.close() } finally { watchdog.shutdownNow() } }
        }
    }
GA_DIRECT_AVC_READER_POOL_END */
