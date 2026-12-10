package com.keyquest.app.midi

import com.keyquest.app.audio.NoteEvent
import com.keyquest.app.audio.NoteSource
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import kotlin.random.Random

class MidiNoteTrackerTest {

    private val events = mutableListOf<NoteEvent>()
    private val tracker = MidiNoteTracker { events += it }

    private fun ev(pitch: Int, vel: Int, on: Long, off: Long) = NoteEvent(pitch, vel, on, off, NoteSource.MIDI)

    @Test
    fun onsetThenReleaseCarriesOnsetTimeAndVelocity() {
        tracker.noteOn(0, 60, 100, 1_000)
        tracker.noteOff(0, 60, 0, 5_000)
        assertEquals(listOf(ev(60, 100, 1_000, -1), ev(60, 100, 1_000, 5_000)), events)
        assertTrue(events[0].isOnset)
        assertFalse(events[1].isOnset)
        assertEquals(MidiNoteTracker.Stats(1, 1, 0, 0, 0, 0), tracker.stats())
    }

    @Test
    fun orphanNoteOffIsCountedNotEmitted() {
        tracker.noteOff(0, 60, 0, 1)
        assertTrue(events.isEmpty())
        assertEquals(1, tracker.stats().orphanOffs)
    }

    @Test
    fun retriggerReleasesThePreviousNoteFirst() {
        tracker.noteOn(0, 60, 80, 1)
        tracker.noteOn(0, 60, 90, 2)
        assertEquals(listOf(ev(60, 80, 1, -1), ev(60, 80, 1, 2), ev(60, 90, 2, -1)), events)
        assertEquals(1, tracker.stats().retriggers)
        assertEquals(1, tracker.stats().held)
    }

    @Test
    fun sameNoteOnDifferentChannelsIsTrackedSeparately() {
        tracker.noteOn(0, 60, 80, 1)
        tracker.noteOn(1, 60, 80, 2)
        tracker.noteOff(1, 60, 0, 3)
        assertEquals(1, tracker.stats().held)
        assertEquals(0, tracker.stats().retriggers)
    }

    @Test
    fun releaseAllReleasesEveryHeldKey() {
        tracker.noteOn(0, 60, 80, 1)
        tracker.noteOn(0, 64, 80, 1)
        tracker.noteOn(3, 67, 80, 1)
        events.clear()
        assertEquals(3, tracker.releaseAll(9))
        assertEquals(setOf(60, 64, 67), events.map { it.pitch }.toSet())
        assertTrue(events.all { it.offTimeNs == 9L })
        assertEquals(0, tracker.stats().held)
        assertEquals(3, tracker.stats().forcedReleases)
        assertEquals(0, tracker.releaseAll(10))
    }

    @Test
    fun releaseNeverPrecedesOnset() {
        tracker.noteOn(0, 60, 80, 100)
        tracker.noteOff(0, 60, 0, 50)
        assertEquals(100L, events.last().offTimeNs)
    }

    @Test
    fun decoderToTrackerDensePassageLeavesNothingStuck() {
        val rnd = Random(42)
        val decoder = MidiByteDecoder(tracker)
        val held = mutableSetOf<Int>()
        var t = 0L
        repeat(20_000) {
            t += rnd.nextLong(1_000_000, 20_000_000)
            val note = 21 + rnd.nextInt(88)
            val bytes = if (note in held) {
                held -= note
                byteArrayOf(0x90.toByte(), note.toByte(), 0)
            } else {
                held += note
                byteArrayOf(0x90.toByte(), note.toByte(), (1 + rnd.nextInt(127)).toByte())
            }
            decoder.feed(bytes, timestampNs = t)
        }
        for (note in held.toList()) decoder.feed(byteArrayOf(0x80.toByte(), note.toByte(), 0), timestampNs = t + 1)
        val stats = tracker.stats()
        assertEquals(0, stats.held)
        assertEquals(stats.onsets, stats.releases)
        assertEquals(0L, stats.orphanOffs)
        assertEquals(events.count { it.isOnset }.toLong(), stats.onsets)
    }
}
