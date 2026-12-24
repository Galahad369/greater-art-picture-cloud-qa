package com.local.listentomusic.ui

import android.util.Log
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.semantics.SemanticsProperties
import androidx.compose.ui.test.assertIsDisplayed
import androidx.compose.ui.test.assertTextContains
import androidx.compose.ui.test.junit4.v2.createComposeRule
import androidx.compose.ui.test.onNodeWithTag
import androidx.compose.ui.test.performClick
import androidx.compose.ui.test.performScrollToIndex
import androidx.compose.ui.test.performTouchInput
import com.local.listentomusic.data.AppLanguage
import com.local.listentomusic.model.MediaFile
import com.local.listentomusic.model.MediaKind
import com.local.listentomusic.playback.StackAlignment
import com.local.listentomusic.playback.StackAlignmentProgress
import com.local.listentomusic.playback.StackSlot
import kotlin.math.roundToInt
import org.junit.Rule
import org.junit.Test

/** Sample the real Review sheet between input packets, not just its settled coordinates. */
class CloudReviewMotionTest {
    @get:Rule val compose = createComposeRule()

    @Test fun slowFastReverseAndReleaseFromScrolledReview() {
        val slots = List(8) { index ->
            val name = "fixture-$index.wav"
            StackSlot(MediaFile("/$name", name, 30000, 1024, 1, MediaKind.AUDIO),
                alignmentOffsetUs = index * 3500.0)
        }
        val paths = slots.map { it.file.path }
        val fits = paths.drop(1).dropLast(2).associateWith { StackAlignment(60, .9, true) }
        val review = StackAlignmentProgress(total = 7, matched = 5, primaryPath = paths.first(),
            paths = paths, eligiblePaths = paths.drop(1), results = fits, proposal = fits)
        var dismissed = false
        var manual = false
        var applied = 0
        compose.setContent {
            StackAlignmentReview(AppLanguage.ENGLISH, slots, review,
                { dismissed = true }, { check(it.isEmpty()); applied++ }, { manual = true }, {})
        }
        val list = compose.onNodeWithTag("STACK_ALIGNMENT_REVIEW_LIST")
        val apply = compose.onNodeWithTag("STACK_ALIGNMENT_APPLY")
        apply.assertIsDisplayed().assertTextContains("Apply timing (5)")
        val last = compose.onNodeWithTag("STACK_ALIGNMENT_MANUAL_${paths.last()}")
        for (kind in listOf("slow", "fast", "reverse")) {
            list.performScrollToIndex(7)
            compose.waitForIdle()
            last.assertIsDisplayed()
            val origin = list.fetchSemanticsNode()
            val height = origin.size.height.toFloat()
            val range = origin.config[SemanticsProperties.VerticalScrollAxisRange]
            val bottom = compose.runOnIdle { range.value() }
            check(height > 0 && bottom > 0f) { "Needs a genuinely scrolled list" }
            val panel = arrayListOf<Int>()
            val footer = arrayListOf<Int>()
            val scroll = arrayListOf<Float>()
            fun sample() {
                panel += list.fetchSemanticsNode().boundsInWindow.top.roundToInt()
                footer += apply.fetchSemanticsNode().boundsInWindow.top.roundToInt()
                scroll += compose.runOnIdle { range.value() }
            }
            val steps = when (kind) {
                "slow" -> 84
                "fast" -> 12
                else -> 30
            }
            val path = (1..steps).toList() + if (kind == "reverse") (steps - 1 downTo 10).toList() else emptyList()
            compose.mainClock.autoAdvance = false
            try {
                sample()
                list.performTouchInput { down(Offset(center.x, height / 4)) }
                for (i in path) {
                    list.performTouchInput { moveTo(Offset(center.x, height / 4 + height * i / (3 * steps)), 16L) }
                    compose.mainClock.advanceTimeByFrame()
                    sample()
                }
                list.performTouchInput { up() }
                repeat(30) { compose.mainClock.advanceTimeByFrame(); sample() }
            } finally {
                compose.mainClock.autoAdvance = true
            }
            compose.waitForIdle()
            sample()
            val panelTravel = panel.max() - panel.min()
            val footerTravel = footer.max() - footer.min()
            Log.i("CloudReview", "kind=$kind samples=${panel.size} panelPx=$panelTravel footerPx=$footerTravel " +
                "start=$bottom pull=${scroll[steps]} release=${scroll[path.size]} end=${scroll.last()}")
            check(scroll[steps] < bottom) { "No list travel during $kind" }
            if (kind == "reverse") check(scroll[path.size] > scroll[steps]) { "No reverse travel" }
            check(!manual && !dismissed && applied == 0)
            // Sheet must not move while a genuinely scrolled list consumes the drag.
            val inList = (0..path.size).takeWhile { scroll[it] > 0f }
            check(inList.size >= 3)
            for (trace in listOf(panel, footer)) {
                check(inList.all { kotlin.math.abs(trace[it] - trace.first()) <= 1 }) {
                    "Review moved during in-list $kind: $trace"
                }
            }
        }
        apply.assertIsDisplayed().assertTextContains("Apply timing (5)").performClick()
        compose.runOnIdle { check(applied == 1 && !dismissed && !manual) }
        Log.i("CloudReview", "REVIEW_CHECKED count=5 apply=1")
    }
}
