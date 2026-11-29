package com.local.listentomusic.playback

import android.os.Build
import android.os.Process
import android.os.SystemClock
import android.util.Log
import androidx.test.platform.app.InstrumentationRegistry
import com.local.listentomusic.model.MediaFile
import com.local.listentomusic.model.MediaKind
import java.io.File
import java.lang.reflect.InvocationTargetException
import java.nio.ByteBuffer
import java.security.MessageDigest
import java.util.concurrent.atomic.AtomicInteger
import kotlin.coroutines.Continuation
import kotlin.coroutines.intrinsics.suspendCoroutineUninterceptedOrReturn
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.async
import kotlinx.coroutines.awaitAll
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.sync.Semaphore
import kotlinx.coroutines.sync.withPermit
import kotlinx.coroutines.withTimeout
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test

/** Diagnostic overlay for the cloud runner only. This is not the owned A55 corpus. */
class CloudPictureProbeTest {
    private val instrumentation get() = InstrumentationRegistry.getInstrumentation()
    private val files = mutableListOf<File>()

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
        require(workers in 1..2 && pair in 1..5)
        val reference = fixture("reference.mp4", 36_000)
        val targets = listOf(
            fixture("shift-500ms.mp4", 36_500) to 500_000.0,
            fixture("shift-250ms.mp4", 36_250) to 250_000.0,
            fixture("unrelated.mp4", 36_000) to null,
            fixture("shift-1000ms.mp4", 37_000) to 1_000_000.0,
            fixture("shift-1500ms.mp4", 37_500) to 1_500_000.0,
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
            assertEquals("Both configured worker counts must actually be exercised", workers, peak.get())
            for ((index, target) in targets.withIndex()) {
                val expected = target.second
                if (expected == null) assertEquals("Unrelated control", null, offsets[index])
                else assertEquals("Known offset for ${target.first.name}", expected, requireNotNull(offsets[index]), 2_000.0)
            }
            val evidence = listOf(primary) + results
            val frames = evidence.joinToString(",") { it.frames.size.toString() }
            val hashes = evidence.joinToString(",") { fingerprint(it) }
            val found = offsets.joinToString(",") { it?.toString() ?: "null" }
            Log.i("GA-CloudPictureBench", "pair=$pair workers=$workers pid=${Process.myPid()} peak=${peak.get()} " +
                "analysisMs=$elapsed referenceMs=${referenceEnd - start} companionMs=${companionsEnd - startCompanions} " +
                "retained=$frames offsetsUs=$found hashes=$hashes")
        }
    }

    private fun fingerprint(samples: StackPictureSamples): String {
        val hash = MessageDigest.getInstance("SHA-256")
        hash.update((samples.windows.toString() + samples.decoderNames.sorted() +
            samples.fallbackWindows.sorted()).toByteArray(Charsets.UTF_8))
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
