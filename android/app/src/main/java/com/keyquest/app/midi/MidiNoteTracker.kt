package com.keyquest.app.midi

import com.keyquest.app.audio.NoteEvent
import com.keyquest.app.audio.NoteSource

/**
 * Turns decoded MIDI note messages into [NoteEvent]s and tracks held keys so
 * no note can stay stuck (plan §20 P0.4.1).
 *
 * Event contract (same as the on-screen keyboard's TOUCH events):
 * - key down -> one **onset** event: `offTimeNs == -1`. Scoring consumes onsets.
 * - key up   -> one **release** event: same pitch/velocity/onTimeNs as its
 *   onset, `offTimeNs` = release time. Voices/synths use these; scorers must
 *   ignore them (filter on [NoteEvent.isOnset]).
 *
 * Edge cases:
 * - NoteOn for a key already held (retrigger) releases the old note first.
 * - NoteOff with no matching NoteOn is counted in [Stats.orphanOffs], not emitted.
 * - [releaseAll] (device unplugged / port closed) releases every held key.
 *
 * Keys are tracked per (channel, note). Thread-safe: ports may call in from
 * different receiver threads, and [releaseAll] comes from the main thread.
 */
class MidiNoteTracker(private val emit: (NoteEvent) -> Unit) : MidiNoteSink {
    /** Counters for the device probe (P0.4.1 "zero dropped or stuck notes"). */
    data class Stats(
        val onsets: Long,
        val releases: Long,
        val orphanOffs: Long,
        val retriggers: Long,
        val forcedReleases: Long,
        val held: Int,
    )

    // index = channel * 128 + note; onTime == NOT_HELD when the key is up.
    private val heldOnTimeNs = LongArray(16 * 128) { NOT_HELD }
    private val heldVelocity = IntArray(16 * 128)
    private var heldCount = 0
    private var onsets = 0L
    private var releases = 0L
    private var orphanOffs = 0L
    private var retriggers = 0L
    private var forcedReleases = 0L

    @Synchronized
    override fun noteOn(channel: Int, note: Int, velocity: Int, timestampNs: Long) {
        val key = channel * 128 + note
        if (heldOnTimeNs[key] != NOT_HELD) {
            retriggers++
            release(key, note, timestampNs)
        }
        heldOnTimeNs[key] = timestampNs
        heldVelocity[key] = velocity
        heldCount++
        onsets++
        emit(NoteEvent(note, velocity, timestampNs, -1L, NoteSource.MIDI))
    }

    @Synchronized
    override fun noteOff(channel: Int, note: Int, velocity: Int, timestampNs: Long) {
        val key = channel * 128 + note
        if (heldOnTimeNs[key] == NOT_HELD) {
            orphanOffs++
            return
        }
        release(key, note, timestampNs)
    }

    /** Releases every held key at [timestampNs]; returns how many were held. */
    @Synchronized
    fun releaseAll(timestampNs: Long): Int {
        if (heldCount == 0) return 0
        var released = 0
        for (key in heldOnTimeNs.indices) {
            if (heldOnTimeNs[key] != NOT_HELD) {
                release(key, key % 128, timestampNs)
                released++
            }
        }
        forcedReleases += released
        return released
    }

    @Synchronized
    fun stats(): Stats = Stats(onsets, releases, orphanOffs, retriggers, forcedReleases, heldCount)

    private fun release(key: Int, note: Int, timestampNs: Long) {
        val onTime = heldOnTimeNs[key]
        heldOnTimeNs[key] = NOT_HELD
        heldCount--
        releases++
        // Clamp: a release must never precede its onset, even if the
        // transport's timestamps are not monotonic across ports.
        emit(NoteEvent(note, heldVelocity[key], onTime, maxOf(onTime, timestampNs), NoteSource.MIDI))
    }

    private companion object {
        const val NOT_HELD = Long.MIN_VALUE
    }
}

/** True for a key-down event; false for a release (`offTimeNs` set). */
val NoteEvent.isOnset: Boolean get() = offTimeNs == -1L
