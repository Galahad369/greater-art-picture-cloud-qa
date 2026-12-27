package com.local.listentomusic.playback

import android.content.ContentValues
import android.content.Context
import android.graphics.ImageFormat
import android.hardware.HardwareBuffer
import android.media.ImageReader
import android.net.Uri
import android.os.Environment
import android.os.SystemClock
import android.provider.MediaStore
import android.util.Log
import androidx.media3.common.C
import androidx.media3.common.MediaItem
import androidx.media3.common.Player
import androidx.media3.common.MimeTypes
import androidx.media3.decoder.DecoderInputBuffer
import androidx.media3.exoplayer.FormatHolder
import androidx.media3.exoplayer.source.MediaPeriod
import androidx.media3.exoplayer.source.DefaultMediaSourceFactory
import androidx.media3.exoplayer.source.MergingMediaSource
import androidx.media3.exoplayer.source.MediaSource
import androidx.media3.exoplayer.source.SampleStream
import androidx.media3.exoplayer.source.WrappingMediaSource
import androidx.media3.exoplayer.trackselection.ExoTrackSelection
import androidx.media3.exoplayer.upstream.Allocator
import androidx.media3.exoplayer.DefaultLoadControl
import androidx.media3.exoplayer.DefaultRenderersFactory
import androidx.media3.exoplayer.ExoPlayer
import androidx.media3.exoplayer.analytics.AnalyticsListener
import androidx.media3.exoplayer.audio.AudioSink
import androidx.media3.exoplayer.audio.ForwardingAudioSink
import androidx.test.platform.app.InstrumentationRegistry
import com.local.listentomusic.BuildConfig
import com.local.listentomusic.model.MediaFile
import com.local.listentomusic.model.MediaKind
import java.io.File
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.util.UUID
import java.util.concurrent.atomic.AtomicInteger
import kotlin.math.abs
import kotlin.math.roundToInt
import kotlin.random.Random
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.runBlocking
import org.junit.Test

private const val RATE = 48000
private const val SECONDS = 30
private const val TAG = "CloudStack"
private val fixtureMs = listOf(0, 140, -280, 420, -120, 60)

// The left channel contains a shared, aperiodic numerical test sequence.
// Each lane has a different right-channel sentinel. Change its location each
// second so replaying an earlier block cannot masquerade as a successful seek.
private fun marker(second: Int, lane: Int) =
    second * RATE + 4000 + lane * 6700 + (second * 1097 + lane * 211) % 4500

private fun vector(): ShortArray {
    val rng = Random(3721)
    val samples = ShortArray(SECONDS * RATE)
    var level = 0
    for (i in samples.indices) {
        if (i % 960 == 0) level = if (rng.nextInt(5) == 0) rng.nextInt(7000, 14500) else 450
        samples[i] = rng.nextInt(-level, level).toShort()
    }
    return samples
}

private fun stage(context: Context, created: MutableList<Uri>, samples: ShortArray, lane: Int,
    hz: Int = RATE): MediaFile {
    require(samples.size == SECONDS * hz && (hz == RATE || lane == 0))
    val name = "probe-${UUID.randomUUID()}.wav"
    val resolver = context.contentResolver
    val store = MediaStore.Downloads.EXTERNAL_CONTENT_URI
    val uri = requireNotNull(resolver.insert(store, ContentValues().apply {
        put(MediaStore.MediaColumns.DISPLAY_NAME, name)
        put(MediaStore.MediaColumns.MIME_TYPE, "audio/wav")
        put(MediaStore.MediaColumns.RELATIVE_PATH, Environment.DIRECTORY_DOWNLOADS + "/")
        put(MediaStore.MediaColumns.IS_PENDING, 1)
    }))
    created += uri
    val size = samples.size * 4
    val pcm = ByteBuffer.allocate(44 + size).order(ByteOrder.LITTLE_ENDIAN)
    pcm.put("RIFF".toByteArray()).putInt(36 + size).put("WAVEfmt ".toByteArray())
        .putInt(16).putShort(1).putShort(2).putInt(hz).putInt(hz * 4)
        .putShort(4).putShort(16).put("data".toByteArray()).putInt(size)
    val delta = fixtureMs[lane] * RATE / 1000
    for (i in samples.indices) {
        val at = i - delta
        pcm.putShort(samples.getOrElse(at) { 0 })
        pcm.putShort(if (at >= 0 && at == marker(at / RATE, lane)) 24576 else 0)
    }
    requireNotNull(resolver.openOutputStream(uri)).use { it.write(pcm.array()) }
    check(resolver.update(uri, ContentValues().apply { put(MediaStore.MediaColumns.IS_PENDING, 0) }, null, null) == 1)
    val file = File(Environment.getExternalStoragePublicDirectory(Environment.DIRECTORY_DOWNLOADS), name)
    check(file.length() == 44L + size && file.canRead())
    return MediaFile(file.canonicalPath, name, SECONDS * 1000L, file.length(), file.lastModified(), MediaKind.AUDIO)
}

// Score the submitted sample sequence, not the player position or the saved map.
private fun assess(observed: List<Int>, seconds: IntRange, muted: Int? = null): Int {
    val expected = seconds.flatMap { s -> fixtureMs.indices.filter { it != muted }.map { marker(s, it) } }
    check(observed.size == expected.size) { "Missing or extra lane marker: ${observed.size}/${expected.size}" }
    val worst = observed.indices.maxOf { abs(observed[it] - expected[it]) }
    check(worst * 1000 < RATE) { "Worst marker error: $worst frames" }
    return worst
}

// AudioSink may accept only part of a buffer, then request the same buffer again.
// Observe one complete packet on acceptance. No recorder or device permissions.
private class Window(val seconds: IntRange, private val muted: Int? = null) {
    private val start = seconds.first * RATE
    private val left = FloatArray(seconds.count() * RATE)
    private val right = FloatArray(left.size)
    private var next = 0
    var error: String? = null
    fun append(frame: Int, data: ByteBuffer, floatPcm: Boolean) {
        val offset = frame - start
        val stride = if (floatPcm) 8 else 4
        val end = minOf(left.size, offset + data.remaining() / stride)
        if (end <= 0 || offset >= left.size) return
        val first = maxOf(offset, 0)
        if (first != next) error = "Noncontiguous PCM: wanted=$next received=$first"
        data.position(data.position() + (first - offset) * stride)
        for (i in first until end) {
            left[i] = if (floatPcm) data.float else data.short / 32768f
            right[i] = if (floatPcm) data.float else data.short / 32768f
        }
        next = end
    }

    fun verify(reference: ShortArray, route: String) {
        check(error == null) { error.orEmpty() }
        check(next == left.size) { "Insufficient PCM: $next/${left.size}" }
        val peaks = ArrayList<Int>()
        val markerGain = .75f / if (muted == null) 6 else 5
        var gap = 0
        var energy = 0.0
        var residual = 0.0
        for (i in left.indices) {
            check(left[i].isFinite() && right[i].isFinite())
            if (abs(right[i]) > .06f) {
                check(abs(right[i] - markerGain) < .02f) { "Wrong marker gain at ${start + i}" }
                peaks += start + i
            }
            gap = if (left[i] == 0f) gap + 1 else 0
            check(gap < RATE / 1000) { "Unexpected silence at ${start + i}" }
            val wanted = reference[start + i] / 32768.0
            energy += wanted * wanted
            val diff = left[i] - wanted
            if (route == "automatic-suffix" && seconds.first == 19 && i < 1536) {
                check(abs(diff) <= 1.0 / 32768) { "First backing samples differ at $i" }
            }
            residual += diff * diff
        }
        val worst = assess(peaks, seconds, muted)
        // Missing peaks alone can hide a partially attenuated lane. All other
        // lanes are silent around this unique sentinel, including the FIR tail.
        val silentPeak = if (muted == null) 0f else seconds.maxOf { second ->
            val center = marker(second, muted) - start
            (center - 64..center + 64).maxOf { abs(right[it]) }
        }
        Log.i(TAG, "route=$route seconds=$seconds markers=${peaks.size} worstFrames=$worst errorPower=${residual / energy} muted=$muted silentPeak=$silentPeak")
        check(silentPeak <= 1f / 32768) { "Muted marker leaked: $silentPeak" }
        check(energy > 0 && residual < .01 * energy) { "Backing differs from independent reference" }
    }
}

// Diagnostic for identical numerical signals ONLY. Treat silence, competing
// delays or any disagreement as no result. Never use sentinel positions to fit.
private fun sameSignalLag(a: FloatArray, b: FloatArray): Int? {
    if (a.size != b.size || a.size < RATE / 10) return null
    val margin = RATE / 1000
    var found: Int? = null
    for (lag in (1 - margin) until margin) {
        var energy = 0.0
        var difference = 0.0
        for (i in margin until a.size - margin) {
            val x = a[i].toDouble()
            val d = x - b[i + lag]
            energy += x * x
            difference += d * d
        }
        if (energy > 1e-6 && difference < .001 * energy) {
            if (found != null) return null
            found = lag
        }
    }
    return found
}

private suspend fun matchedConstant(context: Context, primary: MediaFile, companion: MediaFile,
    fit: StackAlignment): StackAlignment {
    require(fit.confident)
    suspend fun backing(file: MediaFile, ms: Long): FloatArray {
        val data = decodeStackPcmWindow(file, ms, 250L, null, context)
        check(data.stereo && data.sampleRate == RATE)
        // Native L = mid + side; R is private to the delivery scorer.
        return FloatArray(data.mono.size) { data.mono[it] + data.side[it] }
    }
    suspend fun lag(time: Long) = sameSignalLag(backing(primary, time), backing(companion, time + fit.offsetMs))
    val candidate = checkNotNull(lag(6000L))
    check(lag(12000L) == candidate && lag(26000L) == candidate)
    // Two withheld passages. Neither they nor the three discovery windows
    // overlap the sections used to score the audio submitted to the sink.
    check(lag(9000L) == candidate && lag(17000L) == candidate)
    val offset = fit.offsetMs * 1000.0 + candidate * 1e6 / RATE
    check(abs(offset - fit.offsetUs) < 1000.0)
    check(abs(offset - fit.offsetUs - (fit.timeScale - 1.0) * SECONDS * 1e6) < 1000.0)
    return fit.copy(timeScale = 1.0, offsetUs = offset)
}

// Only the first two accepted PCM packets from each new stream are needed.
private class SeekTrace(private val full: Boolean = false) {
    data class Packet(val frame: Int, val frames: Int, val left: FloatArray, val right: FloatArray)
    @Volatile private var requested = false
    private var collecting = true
    private val packets = java.util.concurrent.LinkedBlockingQueue<Packet>()

    fun arm() { requested = true }
    fun flush() {
        if (!requested) return
        packets.clear()
        collecting = true
        requested = false
    }
    fun accepted(frame: Int, data: ByteBuffer, floats: Boolean) {
        if (!collecting) return
        val stride = if (floats) 8 else 4
        val frames = data.remaining() / stride
        val start = data.position()
        fun channel(n: Int) = FloatArray(if (full) frames else minOf(frames, 1536)) { i ->
            val index = start + i * stride + n * (stride / 2)
            if (floats) data.getFloat(index) else data.getShort(index) / 32768f
        }
        packets.add(Packet(frame, frames, channel(0), channel(1)))
        if (packets.size == 2) collecting = false
    }
    fun pair(): List<Packet> {
        val until = SystemClock.elapsedRealtime() + 15000
        while ((requested || packets.size < 2) && SystemClock.elapsedRealtime() < until) Thread.sleep(10)
        check(!requested && packets.size == 2) { "No fresh pair after command" }
        return packets.toList()
    }
}

@androidx.annotation.OptIn(androidx.media3.common.util.UnstableApi::class)
private class SinkProbe(context: Context, private val opening: Window? = null, private val trace: SeekTrace? = null,
    private val hz: Int = RATE) : DefaultRenderersFactory(context) {
    // The player can queue old audio well ahead of its playhead. Do not score
    // an edited mix until Media3 discards the preceding stream.
    private data class Edit(val window: Window, val landing: Window?, val requestedMs: Long)
    @Volatile private var pendingEdit: Edit? = null
    private var currentEdit: Edit? = null
    private var firstPacket = false

    fun expectAfterReopen(window: Window, landing: Window? = null) {
        check(pendingEdit == null) { "Previous edit never flushed" }
        pendingEdit = Edit(window, landing, SystemClock.elapsedRealtime())
    }

    private fun discardStream() {
        trace?.flush()
        val edit = pendingEdit ?: return
        currentEdit = edit
        firstPacket = true
        pendingEdit = null
    }

    override fun buildAudioSink(context: Context, enableFloatOutput: Boolean,
        enableAudioTrackPlaybackParams: Boolean): AudioSink? =
        super.buildAudioSink(context, enableFloatOutput, enableAudioTrackPlaybackParams)?.let { sink ->
            object : ForwardingAudioSink(sink) {
                private var streamOffset = 0L
                private var encoding = 0
                private var pending: ByteBuffer? = null
                override fun setOutputStreamOffsetUs(outputStreamOffsetUs: Long) {
                    streamOffset = outputStreamOffsetUs
                    super.setOutputStreamOffsetUs(outputStreamOffsetUs)
                }
                override fun configure(audioSinkConfig: AudioSink.AudioSinkConfig) {
                    val f = audioSinkConfig.format
                    check(f.sampleRate == hz && f.channelCount == 2)
                    encoding = f.pcmEncoding
                    check(encoding == C.ENCODING_PCM_FLOAT || encoding == C.ENCODING_PCM_16BIT)
                    Log.i(TAG, "input rate=${f.sampleRate} channels=${f.channelCount} encoding=$encoding")
                    super.configure(audioSinkConfig)
                }
                override fun handleBuffer(buffer: ByteBuffer, presentationTimeUs: Long, encodedAccessUnitCount: Int): Boolean {
                    val original = pending ?: buffer.duplicate()
                    if (!super.handleBuffer(buffer, presentationTimeUs, encodedAccessUnitCount)) {
                        pending = original
                        return false
                    }
                    pending = null
                    val frame = ((presentationTimeUs - streamOffset) * hz / 1e6).roundToInt()
                    trace?.accepted(frame, original.duplicate().order(ByteOrder.LITTLE_ENDIAN), encoding == C.ENCODING_PCM_FLOAT)
                    if (currentEdit == null) {
                        opening?.append(frame, original.duplicate().order(ByteOrder.LITTLE_ENDIAN), encoding == C.ENCODING_PCM_FLOAT)
                    }
                    currentEdit?.let { edit ->
                        if (firstPacket) {
                            val wait = SystemClock.elapsedRealtime() - edit.requestedMs
                            Log.i(TAG, "edit=${edit.window.seconds} firstSinkPacketMs=$wait frame=$frame")
                            firstPacket = false
                        }
                        edit.window.append(frame, original.duplicate().order(ByteOrder.LITTLE_ENDIAN), encoding == C.ENCODING_PCM_FLOAT)
                        edit.landing?.append(frame, original.duplicate().order(ByteOrder.LITTLE_ENDIAN), encoding == C.ENCODING_PCM_FLOAT)
                    }
                    return true
                }
                override fun flush() { pending = null; super.flush(); discardStream() }
                override fun reset() { pending = null; super.reset(); discardStream() }
            }
        }
}

// Test only: all fixtures are audio-only, stereo float at this boundary.
// ProgressiveMediaPeriod seeks its raw SampleQueue to the first packet AT OR
// AFTER the requested time. Include one WAV packet of look-behind, then retain
// just its suffix when the target is in the middle. No change to the sink.
@androidx.annotation.OptIn(androidx.media3.common.util.UnstableApi::class)
private class SuffixLab(source: MediaSource, val trims: AtomicInteger) : WrappingMediaSource(source) {
    override fun createPeriod(id: MediaSource.MediaPeriodId, allocator: Allocator, startPositionUs: Long): MediaPeriod =
        Period(super.createPeriod(id, allocator, startPositionUs))

    override fun releasePeriod(mediaPeriod: MediaPeriod) = super.releasePeriod((mediaPeriod as Period).child)

    private inner class Period(val child: MediaPeriod) : MediaPeriod by child {
        private var targetUs = C.TIME_UNSET

        override fun prepare(callback: MediaPeriod.Callback, positionUs: Long) {
            child.prepare(object : MediaPeriod.Callback {
                override fun onPrepared(mediaPeriod: MediaPeriod) = callback.onPrepared(this@Period)
                override fun onContinueLoadingRequested(source: MediaPeriod) =
                    callback.onContinueLoadingRequested(this@Period)
            }, positionUs)
        }

        override fun seekToUs(positionUs: Long): Long {
            val end = child.bufferedPositionUs
            val buffered = end == C.TIME_END_OF_SOURCE || positionUs < end
            val request = if (buffered) maxOf(0L, positionUs - 100000L) else positionUs
            val actual = child.seekToUs(request)
            check(actual == request) { "Fixture unexpectedly adjusted seek $request to $actual" }
            targetUs = positionUs
            Log.i(TAG, "LOOK_BEHIND targetUs=$targetUs requestUs=$request endUs=$end")
            return targetUs
        }

        override fun selectTracks(selections: Array<out ExoTrackSelection?>, mayRetainStreamFlags: BooleanArray,
            streams: Array<SampleStream?>, streamResetFlags: BooleanArray, positionUs: Long): Long {
            val raw = Array<SampleStream?>(streams.size) { (streams[it] as? Probe)?.source }
            val position = child.selectTracks(selections, mayRetainStreamFlags, raw, streamResetFlags, positionUs)
            for (i in streams.indices) {
                val stream = raw[i]
                if ((streams[i] as? Probe)?.source !== stream) streams[i] = stream?.let { Probe(it) }
            }
            return position
        }

        private inner class Probe(val source: SampleStream) : SampleStream by source {
            private var rate = 0
            override fun readData(holder: FormatHolder, buffer: DecoderInputBuffer, flags: Int): Int {
                val begin = buffer.data?.position() ?: 0
                val result = source.readData(holder, buffer, flags)
                if (result == C.RESULT_FORMAT_READ) {
                    val format = checkNotNull(holder.format)
                    check(format.sampleMimeType == MimeTypes.AUDIO_RAW && format.channelCount == 2 &&
                        format.pcmEncoding == C.ENCODING_PCM_FLOAT && format.sampleRate in listOf(44100, RATE))
                    rate = format.sampleRate
                }
                if (result != C.RESULT_BUFFER_READ || buffer.isEndOfStream || buffer.timeUs >= targetUs ||
                    flags and SampleStream.FLAG_OMIT_SAMPLE_DATA != 0) return result
                val data = checkNotNull(buffer.data)
                check(rate > 0 && begin == 0 && data.position() % 8 == 0)
                val frames = data.position() / 8
                val cut = ((targetUs - buffer.timeUs) * rate + 500000L) / 1000000L
                if (cut !in 1L until frames.toLong()) return result
                val from = buffer.timeUs
                data.flip()
                data.position(cut.toInt() * 8)
                data.compact()
                buffer.timeUs = targetUs
                if (flags and SampleStream.FLAG_PEEK == 0) trims.incrementAndGet()
                Log.i(TAG, "TRIM fromUs=$from targetUs=$targetUs frames=$frames cut=$cut flags=$flags kept=${data.position()/8}")
                return result
            }
        }
    }
}

class CloudStackSeekTest {
    private val instrumentation = InstrumentationRegistry.getInstrumentation()
    private val context = instrumentation.targetContext

    @Test fun compareWithVideo() {
        check(BuildConfig.DEBUG && BuildConfig.STACK_LIVE_OUTPUT)
        val created = mutableListOf<Uri>()
        val clip = File.createTempFile("seek-visual-", ".mp4", context.cacheDir)
        try {
            instrumentation.context.assets.open("ambient-frame-cuts-sdr.mp4").use { input ->
                clip.outputStream().use { input.copyTo(it) }
            }
            val ref = vector()
            val slots = List(2) { StackSlot(stage(context, created, ref, 0)) }
            val original = videoSeeks(clip, slots, ref, false)
            val corrected = videoSeeks(clip, slots, ref, true)
            check(original == listOf(2400, 2400)) { "Raw packet loss not reproduced: $original" }
            check(corrected == listOf(0, 0)) { "Wrong buffered landing: $corrected" }
            Log.i(TAG, "VIDEO_AUDIO_PAIR original=$original corrected=$corrected")
        } finally {
            for (uri in created) context.contentResolver.delete(uri, null, null)
            clip.delete()
        }
    }

    // The bundled H.264 clip has no soundtrack. Keep it outside the audio-only wrapper.
    private fun videoSeeks(clip: File, slots: List<StackSlot>, ref: ShortArray, fix: Boolean): List<Int> {
        val trace = SeekTrace(full = true)
        val trims = AtomicInteger()
        val frames = java.util.concurrent.ConcurrentLinkedQueue<Long>()
        val rendered = AtomicInteger()
        val reader = ImageReader.newInstance(1280, 720, ImageFormat.PRIVATE, 4,
            HardwareBuffer.USAGE_GPU_SAMPLED_IMAGE)
        lateinit var main: ExoPlayer
        var owned: ExoPlayer? = null
        fun awaitState(condition: () -> Boolean) {
            val deadline = SystemClock.elapsedRealtime() + 15000
            while (SystemClock.elapsedRealtime() < deadline) {
                var done = false
                instrumentation.runOnMainSync {
                    check(main.playerError == null) { "Video player: ${main.playerError}" }
                    done = condition()
                }
                if (done) return
                Thread.sleep(20)
            }
            error("Video wait expired: frames=${frames.size} images=${rendered.get()}")
        }
        try {
            instrumentation.runOnMainSync {
                reader.setOnImageAvailableListener({ r ->
                    r.acquireLatestImage()?.use { rendered.incrementAndGet() }
                }, android.os.Handler(android.os.Looper.getMainLooper()))
                val video = DefaultMediaSourceFactory(context).createMediaSource(MediaItem.fromUri(Uri.fromFile(clip)))
                val audio = stackLiveSource(context, slots, slots.first().file.path)
                main = ExoPlayer.Builder(context, SinkProbe(context, trace = trace))
                    .setLoadControl(DefaultLoadControl.Builder().setBackBuffer(5000, true).build()).build()
                owned = main
                main.setVideoSurface(reader.surface)
                main.setVideoFrameMetadataListener { timeUs, _, format, _ ->
                    if (format.width == 1280 && format.height == 720) frames.add(timeUs)
                }
                main.setMediaSource(MergingMediaSource(video, if (fix) SuffixLab(audio, trims) else audio))
                main.prepare()
                main.play()
            }
            check(trace.pair().first().frame == 0)
            awaitState { main.isPlaying && main.bufferedPosition >= 3600 && frames.size >= 4 && rendered.get() >= 2 }
            return listOf(3050L, 1750L).map { ms ->
                // Player getters mask a pending pause. Wait for the playback thread too.
                val paused = java.util.concurrent.CountDownLatch(1)
                instrumentation.runOnMainSync {
                    main.pause()
                    main.createMessage { _, _ -> paused.countDown() }.send()
                }
                check(paused.await(5, java.util.concurrent.TimeUnit.SECONDS))
                awaitState { !main.isPlaying && main.playbackState == Player.STATE_READY }
                instrumentation.runOnMainSync {
                    val from = main.currentPosition
                    Log.i(TAG, "VIDEO_SEEK fix=$fix from=$from want=$ms buffered=${main.bufferedPosition}")
                    check(ms < main.bufferedPosition && (if (ms == 3050L) from < ms else from > ms))
                    frames.clear()
                    trace.arm()
                    main.seekTo(ms)
                }
                awaitState { main.playbackState == Player.STATE_READY && !main.isPlaying && frames.isNotEmpty() }
                val before = rendered.get()
                instrumentation.runOnMainSync { main.play() }
                val (a,b) = trace.pair()
                awaitState { frames.size >= 5 && rendered.get() >= before + 3 && main.isPlaying }
                val pts = frames.toList()
                val error = a.frame - (ms * RATE / 1000).toInt()
                Log.i(TAG, "VIDEO_PAIR fix=$fix ms=$ms audio=${a.frame} err=$error next=${b.frame} " +
                    "pts=${pts.take(5)} addedImages=${rendered.get()-before} trims=${trims.get()}")
                check(abs(pts.first()-ms*1000) <= 33334L && pts.take(5).zipWithNext().all { it.second > it.first })
                check(a.frame+a.frames == b.frame && b.frames == RATE/10)
                for (p in listOf(a,b)) for (i in p.left.indices) {
                    val at = p.frame + i
                    check(p.left[i] == ref[at] / 32768f)
                    check(p.right[i] == if (at == marker(at / RATE, 0)) .75f else 0f)
                }
                error
            }.also { check(trims.get() == if (fix) 2 else 0) }
        } finally {
            instrumentation.runOnMainSync {
                owned?.release()
                reader.setOnImageAvailableListener(null, null)
                reader.close()
            }
        }
    }

    @Test fun bufferedNativeSeeks() = nativeSeeks(false)

    @Test fun evictedNativeRewind() = nativeSeeks(true)

    private fun nativeSeeks(evicted: Boolean) {
        check(BuildConfig.DEBUG && BuildConfig.STACK_LIVE_OUTPUT)
        val landings = mutableListOf<Pair<Int,Int>>()
        val hz = 44100
        val ref = vector().copyOf(SECONDS * hz)
        val created = mutableListOf<Uri>()
        try {
            val slots = List(2) { StackSlot(stage(context, created, ref, 0, hz)) }
            for (fix in listOf(false, true)) {
                val trace = SeekTrace(full = true)
                val trims = AtomicInteger()
                lateinit var main: ExoPlayer
                instrumentation.runOnMainSync {
                    val source = stackLiveSource(context, slots, slots.first().file.path)
                    main = ExoPlayer.Builder(context, SinkProbe(context, trace = trace, hz = hz))
                        .setLoadControl(DefaultLoadControl.Builder().setBackBuffer(5000, true).build()).build()
                    main.setMediaSource(if (fix) SuffixLab(source, trims) else source)
                    main.prepare()
                    main.play()
                }
                fun awaitState(condition: () -> Boolean) {
                    val deadline = SystemClock.elapsedRealtime() + (if (evicted) 45000 else 15000)
                    while (SystemClock.elapsedRealtime() < deadline) {
                        var done = false
                        instrumentation.runOnMainSync {
                            check(main.playerError == null)
                            done = condition()
                        }
                        if (done) return
                        Thread.sleep(15)
                    }
                    error("Timed out waiting for seek state")
                }
                try {
                    val step = hz / 10
                    val opening = trace.pair().first()
                    check(opening.frame == 0 && opening.frames == step)
                    if (evicted) {
                        // Entire source loaded, but the first second has left the 5 s back buffer.
                        awaitState { main.isPlaying && main.currentPosition >= 8000 &&
                            main.bufferedPosition >= SECONDS * 1000L - 100 }
                        val ms = 1001L
                        instrumentation.runOnMainSync {
                            val from = main.currentPosition
                            Log.i(TAG, "EVICT_CMD fix=$fix from=$from buffered=${main.bufferedPosition}")
                            check(from - ms > 5000 && main.isPlaying)
                            trace.arm()
                            main.seekTo(ms)
                        }
                        val (a,b) = trace.pair()
                        val target = ((ms * hz + 500) / 1000).toInt()
                        val source = (target-2*step..target+2*step).single { start ->
                            (0 until 64).all { a.left[it] == ref[start+it] / 32768f }
                        }
                        Log.i(TAG, "EVICT_PAIR fix=$fix target=$target pts=${a.frame} source=$source " +
                            "count=${a.frames} next=${b.frame} trims=${trims.get()}")
                        check(a.frame+a.frames == b.frame && b.frames == step)
                        for (p in listOf(a,b)) for (i in p.left.indices) {
                            val at = source + p.frame - a.frame + i
                            check(p.left[i] == ref[at] / 32768f)
                            check(p.right[i] == if (at == marker(at / RATE, 0)) .75f else 0f)
                        }
                        landings.add((source - target) to (a.frame - target))
                        continue
                    }
                    // Pick the same within-packet phase on both routes even if
                    // the runner crosses a fixed timestamp before the seek.
                    for (phase in listOf(299L, 211L, -175L)) {
                        val rewind = phase < 0L
                        awaitState { main.isPlaying && main.currentPosition >= 1600 &&
                            (rewind || main.bufferedPosition - main.currentPosition >= 500) }
                        var ms = 0L
                        instrumentation.runOnMainSync {
                            val before = main.currentPosition
                            ms = before / 100L * 100L + phase
                            val delta = ms - before
                            Log.i(TAG, "NATIVE_CMD fix=$fix from=$before ms=$ms buffered=${main.bufferedPosition}")
                            check(main.isPlaying && ms < main.bufferedPosition)
                            check(if (rewind) delta in -499L..-1L else delta in 1L..499L)
                            if (rewind) main.pause()
                            trace.arm()
                            main.seekTo(ms)
                        }
                        if (rewind) {
                            awaitState { main.playbackState == Player.STATE_READY && !main.isPlaying }
                            instrumentation.runOnMainSync {
                                Log.i(TAG, "NATIVE_PAUSED ready=${main.playWhenReady} position=${main.currentPosition} ms=$ms")
                                check(!main.playWhenReady && main.currentPosition == ms)
                                main.play()
                            }
                        }
                        val (a, b) = trace.pair()
                        val target = ((ms * hz + 500) / 1000).toInt()
                        val next = (target / step + 1) * step
                        Log.i(TAG, "NATIVE fix=$fix rewind=$rewind ms=$ms want=$target got=${a.frame} count=${a.frames} next=${b.frame}")
                        check(a.frame == if (fix) target else next)
                        check(a.frame + a.frames == b.frame && b.frames == step)
                        check(b.frame == if (fix) next else next + step)
                        for (packet in listOf(a, b)) {
                            for (i in packet.left.indices) {
                                val at = packet.frame + i
                                check(packet.left[i] == ref[at] / 32768f) { "Wrong native PCM at $at" }
                                check(packet.right[i] == if (at == marker(at / RATE, 0)) .75f else 0f)
                            }
                        }
                        awaitState { main.isPlaying }
                    }
                    check(trims.get() == if (fix) 3 else 0)
                } finally {
                    instrumentation.runOnMainSync { main.release() }
                }
            }
            if (evicted) check(landings == listOf(0 to 0, 0 to 0)) { "Missed evicted packet: $landings" }
            Log.i(TAG, if (evicted) "EVICT_SEEK_EXACT" else "NATIVE_SEEK_EXACT")
        } finally {
            for (uri in created) context.contentResolver.delete(uri, null, null)
        }
    }

    @Test fun bufferedSeekGrid() = runGrid(false)

    @Test fun comparePacketSuffix() {
        val baseline = runCatching { bufferedSeekGrid() }.exceptionOrNull()
        check(baseline is IllegalStateException &&
            baseline.message == "Incorrect seek landing: [buffered, buffered, buffered]") {
            "Baseline did not reproduce the three original failures: $baseline"
        }
        Log.i(TAG, "GRID baseline failures reproduced")
        runGrid(true)
    }

    private fun runGrid(suffix: Boolean) {
        check(BuildConfig.DEBUG && BuildConfig.STACK_LIVE_OUTPUT)
        val created = mutableListOf<Uri>()
        val trace = SeekTrace(full = suffix)
        val trims = AtomicInteger()
        val ref = vector()
        val failures = mutableListOf<String>()
        fun inspect(label: String, targetMs: Long, origin: Int, step: Int): Int {
            val (first, second) = trace.pair()
            val target = (targetMs * RATE / 1000).toInt()
            val predicted = origin + ((target - origin + step - 1) / step) * step
            if (suffix) {
                val remaining = if (predicted == target) step else predicted - target
                Log.i(TAG, "SUFFIX $label target=$target actual=${first.frame} frames=${first.frames} next=${second.frame} trims=${trims.get()}")
                check(first.frame == target && first.frames == remaining && second.frames == step)
                check(second.frame == first.frame + first.frames)
                for (packet in listOf(first, second)) {
                    check(packet.left.size == packet.frames && packet.right.size == packet.frames)
                    for (i in packet.left.indices) {
                        val at = packet.frame + i
                        check(packet.left[i] == ref[at] / 32768f) { "Backing mismatch at $at" }
                        val pulse = if (at == marker(at / RATE, 0)) .75f else 0f
                        check(packet.right[i] == pulse) { "Sentinel mismatch at $at" }
                    }
                }
                return first.frames
            }
            check(first.left.size == 1536 && second.frame == first.frame + first.frames)
            fun error(at: Int): Double {
                var diff = 0.0
                var energy = 0.0
                for (i in first.left.indices) {
                    val x = ref[at + i] / 32768.0
                    val delta = first.left[i] - x
                    diff += delta * delta
                    energy += x * x
                }
                check(energy > 0)
                return diff / energy
            }
            val expectedError = error(target)
            val actualError = error(first.frame)
            val gridError = error(predicted)
            Log.i(TAG, "GRID $label target=$target actual=${first.frame} step=${first.frames} predicted=$predicted " +
                "delta=${first.frame - target} targetPower=$expectedError actualPower=$actualError gridPower=$gridError")
            if (label == "buffered") {
                check(first.frame == predicted && actualError == 0.0 && expectedError > 1.0) {
                    "Original packet-boundary fault changed at $target"
                }
            }
            if (abs(first.frame - target) >= 48 || expectedError >= .01 || actualError >= .01) failures += label
            return first.frames
        }
        var player: ExoPlayer? = null
        try {
            val slots = List(2) { StackSlot(stage(context, created, ref, 0)) }
            fun source(): MediaSource {
                val raw = stackLiveSource(context, slots, slots.first().file.path)
                return if (suffix) SuffixLab(raw, trims) else raw
            }
            val anchorMs = 11562L
            val anchor = (anchorMs * RATE / 1000).toInt()
            instrumentation.runOnMainSync {
                val main = ExoPlayer.Builder(context, SinkProbe(context, trace = trace)).build()
                player = main
                main.setMediaSource(source(), anchorMs)
                main.prepare()
                main.play()
            }
            val step = inspect("initial", anchorMs, anchor, 4800)
            check(step == 4800 && failures.isEmpty()) { "Unexpected initial packet or origin" }
            val main = checkNotNull(player)
            val until = SystemClock.elapsedRealtime() + 15000
            var buffered = 0L
            val requiredMs = if (suffix) 22062L else 22000L
            while (buffered < requiredMs && SystemClock.elapsedRealtime() < until) {
                instrumentation.runOnMainSync { buffered = main.bufferedPosition }
                if (buffered < requiredMs) Thread.sleep(20)
            }
            check(buffered >= requiredMs) { "Not buffered: $buffered" }
            // Seek one millisecond either side of distinct packet boundaries.
            val targets = listOf(19000L, 19561L, 20563L)
            for (target in if (suffix) listOf(19000L, 19163L, 19561L, 20563L, 21562L) else targets) {
                instrumentation.runOnMainSync {
                    Log.i(TAG, "SEEK targetMs=$target bufferedMs=${main.bufferedPosition} atMs=${main.currentPosition}")
                    check(main.bufferedPosition >= target + 500L)
                    trace.arm()
                    main.seekTo(target)
                }
                inspect("buffered", target, anchor, step)
            }
            if (suffix) check(trims.get() == 4)
            instrumentation.runOnMainSync {
                trace.arm()
                main.setMediaSource(source(), 19000L)
                main.prepare()
                main.play()
            }
            inspect("reopen", 19000L, 19 * RATE, step)
            check(failures.isEmpty()) { "Incorrect seek landing: $failures" }
            Log.i(TAG, "SEEK_GRID_EXACT")
        } finally {
            instrumentation.runOnMainSync { player?.release() }
            for (uri in created) context.contentResolver.delete(uri, null, null)
        }
    }
}

class CloudStackSoundTest {
    private val instrumentation = InstrumentationRegistry.getInstrumentation()
    private val context = instrumentation.targetContext

    @Test fun rejectIncorrectDelivery() {
        val span = 1..3
        val events = span.flatMap { s -> fixtureMs.indices.map { marker(s, it) } }
        check(assess(events, span) == 0)
        check(assess(events.map { it + 47 }, span) == 47)
        val wrong = listOf(events.drop(1), events + events.last(),
            events.mapIndexed { i, f -> if (i % 6 == 2) f + 48 else f },
            events.mapIndexed { i, f -> if (i == 7) f - 4800 else f },
            events.take(6) + events.take(6) + events.drop(12))
        for (case in wrong) check(runCatching { assess(case, span) }.exceptionOrNull() is IllegalStateException)
        fun without(lane: Int) = events.filterIndexed { i, _ -> i % 6 != lane }
        check(assess(without(2), span, muted = 2) == 0)
        for (case in listOf(events, without(1))) {
            check(runCatching { assess(case, span, muted = 2) }.exceptionOrNull() is IllegalStateException)
        }
        check(runCatching { assess(without(2), span) }.exceptionOrNull() is IllegalStateException)
        // At 40% leakage the unwanted marker is below the peak detector's
        // threshold. A rejection must come from the silent-slot check itself.
        fun challengeMute(leak: Float) {
            val packet = ByteBuffer.allocate(RATE * 8).order(ByteOrder.LITTLE_ENDIAN)
            repeat(RATE) { packet.putFloat(it * 8, .5f) }
            for (lane in fixtureMs.indices) {
                val gain = if (lane == 2) leak else 1f
                packet.putFloat((marker(1, lane) - RATE) * 8 + 4, .75f * gain / (5 + leak))
            }
            val window = Window(1..1, muted = 2)
            window.append(RATE, packet, true)
            window.verify(ShortArray(RATE * 2) { 16384 }, "leak-control")
        }
        challengeMute(0f)
        for (leak in listOf(.01f, .4f)) {
            val fault = runCatching { challengeMute(leak) }.exceptionOrNull()
            check(fault is IllegalStateException && fault.message.orEmpty().startsWith("Muted marker leaked:"))
        }
        Log.i(TAG, "LEAK_REJECTED one_percent forty_percent")
        val rng = Random(661)
        val a = FloatArray(6000) { rng.nextFloat() - .5f }
        fun delayed(n: Int) = FloatArray(a.size) { a.getOrElse(it - n) { 0f } }
        check(sameSignalLag(a, delayed(19)) == 19 && sameSignalLag(a, delayed(-12)) == -12)
        check(sameSignalLag(a, delayed(48)) == null)
        check(sameSignalLag(a, FloatArray(a.size) { rng.nextFloat() - .5f }) == null)
        for (invalid in listOf(FloatArray(6000), FloatArray(6000) { (it % 8) / 8f })) {
            check(sameSignalLag(invalid, invalid) == null)
        }
        Log.i(TAG, "CHECKS_REJECTED missing extra exact_1ms split_100ms repeated")
    }

    @Test fun backingAndSixLanesAcrossApplyAndSeek() = runAutomatic(false)

    @Test fun compareAutomaticSeek() {
        rejectIncorrectDelivery()
        runAutomatic(true)
    }

    private fun runAutomatic(compare: Boolean) {
        check(BuildConfig.DEBUG && BuildConfig.STACK_LIVE_OUTPUT)
        val created = mutableListOf<Uri>()
        try {
            val reference = vector()
            val files = fixtureMs.indices.map { stage(context, created, reference, it) }
            val align = StackAudioAlign(context)
            val start = SystemClock.elapsedRealtime()
            val fits = files.drop(1).mapIndexed { i, file ->
                val fit = runBlocking { align.estimate(files.first(), file) }
                val expected = fixtureMs[i + 1] * 1000.0
                val worst = maxOf(abs(fit.offsetUs - expected),
                    abs(fit.offsetUs - expected + (fit.timeScale - 1.0) * SECONDS * 1e6))
                Log.i(TAG, "lane=${i + 1} fit=$fit worstUs=$worst")
                check(fit.confident && worst < 1000.0)
                file.path to fit
            }.toMap()
            Log.i(TAG, "alignmentMs=${SystemClock.elapsedRealtime() - start}")
            val failures = mutableListOf<String>()
            fun score(route: String, maps: Map<String, StackAlignment>, trims: AtomicInteger? = null) {
                val windows = listOf(Window(1..4), Window(19..19), Window(20..23))
                val edits = if (route == "automatic" || compare) listOf(Window(7..10, muted = 2), Window(13..16)) else emptyList()
                exercise(files, maps, windows, edits, trims)
                Log.i(TAG, "route=$route underruns=0")
                for (window in windows + edits) {
                    try {
                        window.verify(reference, route)
                    } catch (failure: IllegalStateException) {
                        // Preserve every failure, including the normal path. Evaluate
                        // the second window even when the first window fails.
                        val problem = "$route ${window.seconds}: ${failure.message}"
                        Log.e(TAG, problem)
                        failures += problem
                    }
                }
            }
            score("automatic", fits)
            if (compare) {
                // Same estimates, same edit sequence, no ideal timing substitution.
                // Preserve and check the original failure, including its exact window.
                val baseline = failures.toList()
                val trims = AtomicInteger()
                score("automatic-suffix", fits, trims)
                val error = baseline.singleOrNull().orEmpty()
                val skip = error.removePrefix("automatic 19..19: Noncontiguous PCM: wanted=0 received=").toIntOrNull()
                check(skip != null && skip in 1..4800) { "Baseline did not isolate the seek error: $baseline" }
                check(failures == baseline) { "New failures: ${failures.drop(baseline.size)}" }
                check(trims.get() == 1) { "Missing or repeated trim: ${trims.get()}" }
                Log.i(TAG, "AUTO_SEEK_PAIR baselineMissFrames=$skip suffixExact=true trims=1")
                return
            }
            val known = files.indices.drop(1).associate { i ->
                files[i].path to StackAlignment(fixtureMs[i].toLong(), 1.0, true)
            }
            score("known-control", known)
            val measured = runBlocking {
                files.drop(1).associate { file ->
                    file.path to matchedConstant(context, files.first(), file, fits.getValue(file.path))
                }
            }
            score("independent", measured)
            check(failures.isEmpty()) { failures.joinToString("; ") }
            Log.i(TAG, "SINK_PASS count=6 start+sustained+seek underruns=0")
        } finally {
            for (uri in created) context.contentResolver.delete(uri, null, null)
        }
    }

    // Isolate delivery from the estimator. Use the distinct six-lane fixtures
    // and the same mute/unmute and seek commands as the automatic route.
    @Test fun sixLaneSuffixControl() {
        check(BuildConfig.DEBUG && BuildConfig.STACK_LIVE_OUTPUT)
        rejectIncorrectDelivery()
        val created = mutableListOf<Uri>()
        try {
            val ref = vector()
            val files = fixtureMs.indices.map { stage(context, created, ref, it) }
            val map = files.indices.drop(1).associate { i ->
                files[i].path to StackAlignment(fixtureMs[i].toLong(), 1.0, true)
            }
            val windows = listOf(Window(1..4), Window(19..19), Window(20..23))
            val edits = listOf(Window(7..10, muted = 2), Window(13..16))
            val trims = AtomicInteger()
            exercise(files, map, windows, edits, trims)
            for (window in windows + edits) window.verify(ref, "suffix-control")
            check(trims.get() == 1) { "Did not exercise exactly one partial packet: ${trims.get()}" }
            Log.i(TAG, "SIX_SUFFIX_EXACT controls=known_offsets underruns=0 trims=1")
        } finally {
            for (uri in created) context.contentResolver.delete(uri, null, null)
        }
    }

    private fun exercise(files: List<MediaFile>, fits: Map<String, StackAlignment>, windows: List<Window>,
        edits: List<Window>, trims: AtomicInteger? = null) {
        val scope = CoroutineScope(SupervisorJob() + Dispatchers.Main.immediate)
        val underruns = AtomicInteger()
        var engine: StackPlaybackCoordinator? = null
        var player: ExoPlayer? = null
        fun awaitPlayback(ms: Long) {
            val deadline = SystemClock.elapsedRealtime() + 20000
            var position = -1L
            while (SystemClock.elapsedRealtime() < deadline) {
                var playing = false
                instrumentation.runOnMainSync {
                    val main = checkNotNull(player)
                    check(main.playerError == null) { "Player error: ${main.playerError}" }
                    position = main.currentPosition
                    playing = main.isPlaying
                }
                if (playing && position >= ms) return
                Thread.sleep(50)
            }
            error("Failed to reach $ms ms: position=$position")
        }
        try {
            val probe = SinkProbe(context, windows.first())
            instrumentation.runOnMainSync {
                val main = ExoPlayer.Builder(context, probe).build()
                player = main
                val playback = if (trims == null) main else object : ExoPlayer by main {
                    override fun setMediaSource(mediaSource: MediaSource, startPositionMs: Long) {
                        main.setMediaSource(SuffixLab(mediaSource, trims), startPositionMs)
                    }
                }
                val coordinator = StackPlaybackCoordinator(context, playback, scope) { engine?.applyVolumes(1f) }
                engine = coordinator
                main.addAnalyticsListener(object : AnalyticsListener {
                    override fun onAudioUnderrun(eventTime: AnalyticsListener.EventTime, bufferSize: Int,
                        bufferSizeMs: Long, elapsedSinceLastFeedMs: Long) { underruns.incrementAndGet() }
                })
                main.addListener(object : Player.Listener {
                    override fun onPlaybackStateChanged(state: Int) {
                        if (state == Player.STATE_READY) coordinator.onMainReady()
                        if (state == Player.STATE_ENDED) coordinator.onPrimaryEnded()
                    }
                    override fun onPlayWhenReadyChanged(ready: Boolean, reason: Int) = coordinator.onMainPlayChanged(ready)
                    override fun onIsPlayingChanged(playing: Boolean) = coordinator.onMainIsPlayingChanged(playing)
                })
                check(coordinator.start(files))
                coordinator.setLoop(false)
                coordinator.setAlignments(fits, fromReview = true)
            }
            awaitPlayback(5350)
            for (window in edits) {
                instrumentation.runOnMainSync {
                    probe.expectAfterReopen(window)
                    checkNotNull(engine).toggleMute(files[2].path)
                }
                awaitPlayback((window.seconds.last + 1) * 1000L + 350)
            }
            instrumentation.runOnMainSync {
                if (trims != null) {
                    check(trims.get() == 0 && checkNotNull(player).bufferedPosition >= 19500L)
                }
                probe.expectAfterReopen(windows.last(), landing = windows[1])
                checkNotNull(engine).seek(19000L)
            }
            awaitPlayback(24350)
        } finally {
            instrumentation.runOnMainSync {
                engine?.release()
                player?.release()
                scope.cancel()
            }
        }
        check(underruns.get() == 0) { "Reported audio underruns: ${underruns.get()}" }
    }
}
