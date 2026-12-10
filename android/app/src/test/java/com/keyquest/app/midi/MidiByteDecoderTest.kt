package com.keyquest.app.midi

import org.junit.Assert.assertEquals
import org.junit.Test
import kotlin.random.Random

class MidiByteDecoderTest {

    private data class Msg(val on: Boolean, val channel: Int, val note: Int, val velocity: Int, val t: Long)

    private class RecordingSink : MidiNoteSink {
        val messages = mutableListOf<Msg>()

        override fun noteOn(channel: Int, note: Int, velocity: Int, timestampNs: Long) {
            messages += Msg(true, channel, note, velocity, timestampNs)
        }

        override fun noteOff(channel: Int, note: Int, velocity: Int, timestampNs: Long) {
            messages += Msg(false, channel, note, velocity, timestampNs)
        }
    }

    private fun decode(vararg chunks: IntArray): List<Msg> {
        val sink = RecordingSink()
        val decoder = MidiByteDecoder(sink)
        chunks.forEachIndexed { i, chunk ->
            decoder.feed(ByteArray(chunk.size) { chunk[it].toByte() }, timestampNs = i.toLong())
        }
        return sink.messages
    }

    private fun bytes(vararg b: Int) = b

    @Test
    fun noteOnAndNoteOff() {
        assertEquals(
            listOf(Msg(true, 0, 60, 100, 0), Msg(false, 0, 60, 64, 0)),
            decode(bytes(0x90, 60, 100, 0x80, 60, 64)),
        )
    }

    @Test
    fun noteOnVelocityZeroIsNoteOff() {
        assertEquals(
            listOf(Msg(true, 0, 60, 100, 0), Msg(false, 0, 60, 0, 0)),
            decode(bytes(0x90, 60, 100, 0x90, 60, 0)),
        )
    }

    @Test
    fun runningStatusReusesLastStatus() {
        // Three-note chord then releases, all under one 0x90 status byte.
        assertEquals(
            listOf(
                Msg(true, 0, 60, 90, 0), Msg(true, 0, 64, 91, 0), Msg(true, 0, 67, 92, 0),
                Msg(false, 0, 60, 0, 0), Msg(false, 0, 64, 0, 0), Msg(false, 0, 67, 0, 0),
            ),
            decode(bytes(0x90, 60, 90, 64, 91, 67, 92, 60, 0, 64, 0, 67, 0)),
        )
    }

    @Test
    fun channelIsExtracted() {
        assertEquals(listOf(Msg(true, 9, 36, 127, 0)), decode(bytes(0x99, 36, 127)))
    }

    @Test
    fun realtimeBytesMidMessageAreTransparent() {
        // Clock (F8) and active sensing (FE) inside a message and between
        // running-status messages must not break either.
        assertEquals(
            listOf(Msg(true, 0, 60, 100, 0), Msg(true, 0, 62, 101, 0)),
            decode(bytes(0x90, 0xF8, 60, 0xFE, 100, 0xF8, 62, 0xFA, 101)),
        )
    }

    @Test
    fun messageSplitAcrossFeedsUsesCompletingChunkTimestamp() {
        // The message completes in chunk 1, so it carries chunk 1's timestamp.
        assertEquals(listOf(Msg(true, 0, 60, 100, 1)), decode(bytes(0x90, 60), bytes(100)))
    }

    @Test
    fun runningStatusSurvivesAcrossFeeds() {
        assertEquals(
            listOf(Msg(true, 0, 60, 100, 0), Msg(true, 0, 62, 100, 1)),
            decode(bytes(0x90, 60, 100), bytes(62, 100)),
        )
    }

    @Test
    fun sysExIsSkippedAndCancelsRunningStatus() {
        assertEquals(
            listOf(Msg(true, 0, 60, 100, 0), Msg(true, 0, 64, 100, 0)),
            decode(
                bytes(
                    0x90, 60, 100,
                    0xF0, 0x43, 0x10, 0x4C, 0x00, 0x00, 0x7E, 0x00, 0xF7, // Yamaha XG on
                    62, 100, // orphan data: running status was cancelled
                    0x90, 64, 100,
                ),
            ),
        )
    }

    @Test
    fun sysExSplitAcrossFeedsIsSkipped() {
        assertEquals(
            listOf(Msg(true, 0, 60, 100, 2)),
            decode(bytes(0xF0, 0x43, 60), bytes(100, 0x7F), bytes(0xF7, 0x90, 60, 100)),
        )
    }

    @Test
    fun systemCommonCancelsRunningStatusAndSkipsItsData() {
        assertEquals(
            listOf(Msg(true, 0, 60, 100, 0)),
            decode(bytes(0x90, 60, 100, 0xF2, 0x10, 0x20, 61, 100)),
        )
    }

    @Test
    fun oneDataByteMessagesDoNotDesyncFraming() {
        // Program change (C0) and channel pressure (D0) take one data byte.
        assertEquals(
            listOf(Msg(true, 0, 60, 100, 0)),
            decode(bytes(0xC0, 5, 6, 0xD0, 40, 0x90, 60, 100)),
        )
    }

    @Test
    fun controlChangeAndPitchBendAreFramedAndDropped() {
        assertEquals(
            listOf(Msg(true, 0, 60, 100, 0)),
            decode(bytes(0xB0, 64, 127, 64, 0, 0xE0, 0, 64, 0x90, 60, 100)),
        )
    }

    @Test
    fun orphanDataBytesAreIgnored() {
        assertEquals(listOf(Msg(true, 0, 60, 100, 0)), decode(bytes(60, 100, 0x90, 60, 100)))
    }

    @Test
    fun interruptedMessageIsDropped() {
        // A new status byte before the second data byte abandons the partial.
        assertEquals(listOf(Msg(true, 0, 62, 100, 0)), decode(bytes(0x90, 60, 0x90, 62, 100)))
    }

    @Test
    fun resetClearsRunningStatus() {
        val sink = RecordingSink()
        val decoder = MidiByteDecoder(sink)
        decoder.feed(byteArrayOf(0x90.toByte(), 60, 100), timestampNs = 0)
        decoder.reset()
        decoder.feed(byteArrayOf(62, 100), timestampNs = 1)
        assertEquals(1, sink.messages.size)
    }

    @Test
    fun offsetAndCountAreHonoured() {
        val sink = RecordingSink()
        MidiByteDecoder(sink).feed(
            byteArrayOf(0x55, 0x90.toByte(), 60, 100, 0x77),
            offset = 1,
            count = 3,
            timestampNs = 5,
        )
        assertEquals(listOf(Msg(true, 0, 60, 100, 5)), sink.messages)
    }

    /**
     * Dense-passage property: a 5-minute-equivalent random stream (fast
     * repeats, full-hand chords, running status, clock/active-sensing bytes
     * sprinkled in, arbitrary chunk splits) decodes to exactly the messages
     * that were encoded.
     */
    @Test
    fun randomDenseStreamRoundTrips() {
        repeat(20) { seed ->
            val rnd = Random(seed)
            val expected = mutableListOf<Msg>()
            val stream = mutableListOf<Int>()
            var lastStatus = -1
            repeat(6_000) {
                val on = rnd.nextBoolean()
                val channel = if (rnd.nextInt(10) == 0) rnd.nextInt(16) else 0
                val note = 21 + rnd.nextInt(88)
                val velocity = if (on) 1 + rnd.nextInt(127) else 0
                val useNoteOffStatus = !on && rnd.nextInt(4) == 0
                val status = (if (useNoteOffStatus) 0x80 else 0x90) or channel
                val offVelocity = if (useNoteOffStatus) rnd.nextInt(128) else 0
                if (status != lastStatus || rnd.nextInt(5) == 0) stream += status
                lastStatus = status
                if (rnd.nextInt(8) == 0) stream += 0xF8
                stream += note
                if (rnd.nextInt(12) == 0) stream += 0xFE
                stream += if (on) velocity else offVelocity
                expected += Msg(on, channel, note, if (on) velocity else offVelocity, 0)
            }
            val sink = RecordingSink()
            val decoder = MidiByteDecoder(sink)
            var i = 0
            while (i < stream.size) {
                val n = minOf(1 + rnd.nextInt(16), stream.size - i)
                decoder.feed(ByteArray(n) { stream[i + it].toByte() }, timestampNs = 0)
                i += n
            }
            assertEquals("seed $seed", expected, sink.messages)
        }
    }
}
