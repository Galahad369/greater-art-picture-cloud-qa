package com.local.listentomusic.playback

import android.os.Build
import android.os.SystemClock
import android.util.Log
import androidx.test.platform.app.InstrumentationRegistry
import com.local.listentomusic.model.MediaFile
import com.local.listentomusic.model.MediaKind
import java.io.File
import kotlinx.coroutines.runBlocking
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
