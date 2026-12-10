package com.keyquest.app.midi

/**
 * Receives decoded note messages from [MidiByteDecoder].
 *
 * [channel] is 0-15, [note] and [velocity] 0-127. [timestampNs] is whatever
 * timestamp the transport attached to the bytes (Android MIDI: the
 * System.nanoTime() domain).
 */
interface MidiNoteSink {
    fun noteOn(channel: Int, note: Int, velocity: Int, timestampNs: Long)

    fun noteOff(channel: Int, note: Int, velocity: Int, timestampNs: Long)
}

/**
 * Stateful MIDI 1.0 byte-stream parser for one input stream (plan §20 P0.4.1).
 *
 * Pure Kotlin, no Android dependency, so the whole parse is JVM-testable.
 * Handles everything a real keyboard throws at it:
 * - **running status**: data bytes after a complete message reuse the last
 *   channel status byte (keyboards send `90 3C 64 3E 64 ...`).
 * - **NoteOn velocity 0 = NoteOff** (most keyboards never send 0x8n).
 * - **realtime bytes** (0xF8-0xFF: clock, active sensing, ...) may appear
 *   anywhere, even mid-message, and are dropped without touching running
 *   status or the partial message.
 * - **SysEx** (0xF0 ... 0xF7) is skipped; it cancels running status.
 * - **system common** (0xF1-0xF6) cancels running status; its data is skipped.
 * - messages split across several [feed] calls.
 * - stray data bytes with no status are ignored (never misread as notes).
 *
 * Only NoteOn/NoteOff reach the [sink]; other channel messages (CC, pitch
 * bend, program change, ...) are parsed for framing and dropped.
 *
 * One decoder per input port: running status is per stream. Not thread-safe;
 * feed it from the port's receiver thread only.
 */
class MidiByteDecoder(private val sink: MidiNoteSink) {
    private var runningStatus = NO_STATUS
    private var expectedData = 0
    private var data1 = 0
    private var dataCount = 0
    private var inSysEx = false
    private var systemCommonToSkip = 0

    /** Feeds [count] bytes of [bytes] from [offset], all stamped [timestampNs]. */
    fun feed(bytes: ByteArray, offset: Int = 0, count: Int = bytes.size - offset, timestampNs: Long) {
        for (i in offset until offset + count) {
            feedByte(bytes[i].toInt() and 0xFF, timestampNs)
        }
    }

    /** Forgets all parse state, e.g. after a port reopens. */
    fun reset() {
        runningStatus = NO_STATUS
        dataCount = 0
        expectedData = 0
        inSysEx = false
        systemCommonToSkip = 0
    }

    private fun feedByte(b: Int, timestampNs: Long) {
        if (b >= 0xF8) return // realtime: transparent everywhere
        if (b >= 0x80) {
            onStatus(b)
        } else {
            onData(b, timestampNs)
        }
    }

    private fun onStatus(b: Int) {
        inSysEx = false
        systemCommonToSkip = 0
        dataCount = 0
        when {
            b == 0xF0 -> {
                inSysEx = true
                runningStatus = NO_STATUS
            }
            b == 0xF7 -> runningStatus = NO_STATUS // stray / terminating EOX
            b >= 0xF1 -> {
                runningStatus = NO_STATUS
                systemCommonToSkip = when (b) {
                    0xF2 -> 2 // song position pointer
                    0xF1, 0xF3 -> 1 // MTC quarter frame, song select
                    else -> 0 // F4/F5 undefined, F6 tune request
                }
            }
            else -> {
                runningStatus = b
                expectedData = if ((b and 0xF0) == 0xC0 || (b and 0xF0) == 0xD0) 1 else 2
            }
        }
    }

    private fun onData(b: Int, timestampNs: Long) {
        if (inSysEx) return
        if (systemCommonToSkip > 0) {
            systemCommonToSkip--
            return
        }
        if (runningStatus == NO_STATUS) return // orphan data byte
        if (dataCount == 0) {
            data1 = b
            dataCount = 1
            if (expectedData == 1) {
                dataCount = 0 // 1-byte message complete; nothing we route
            }
            return
        }
        // Second data byte: message complete. Keep running status.
        dataCount = 0
        val channel = runningStatus and 0x0F
        when (runningStatus and 0xF0) {
            0x90 ->
                if (b == 0) {
                    sink.noteOff(channel, data1, 0, timestampNs)
                } else {
                    sink.noteOn(channel, data1, b, timestampNs)
                }
            0x80 -> sink.noteOff(channel, data1, b, timestampNs)
            else -> Unit // CC, aftertouch, pitch bend: framed and dropped
        }
    }

    private companion object {
        const val NO_STATUS = -1
    }
}
