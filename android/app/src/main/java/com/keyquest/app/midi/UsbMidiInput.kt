package com.keyquest.app.midi

import android.content.Context
import android.content.pm.PackageManager
import android.media.midi.MidiDevice
import android.media.midi.MidiDeviceInfo
import android.media.midi.MidiManager
import android.media.midi.MidiOutputPort
import android.media.midi.MidiReceiver
import android.os.Build
import android.os.Handler
import android.os.Looper
import android.util.Log
import com.keyquest.app.audio.NoteEvent
import com.keyquest.app.audio.NoteEventFlow
import com.keyquest.app.audio.NoteEventSource
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import java.util.concurrent.ConcurrentLinkedQueue

/**
 * USB host MIDI input via [MidiManager] (plan §20 P0.4.1).
 *
 * Opens every USB MIDI device that has output ports (keyboard -> phone),
 * follows hot-plug, and decodes each port's byte stream with its own
 * [MidiByteDecoder] into one shared [MidiNoteTracker]. Events are queued and
 * served through [NoteEventSource], so [noteEvents] reuses the same
 * [NoteEventFlow] drain as the audio engine.
 *
 * Timestamps: Android stamps MIDI bytes in the System.nanoTime() domain (the
 * same base as Choreographer frame times). See [MidiNoteTracker] for the
 * onset/release event contract.
 *
 * [start]/[stop] must be called on the main thread. BLE MIDI (P0.4.2) and
 * source arbitration with the mic (P0.4.3) are not handled here.
 */
class UsbMidiInput(context: Context) : NoteEventSource {
    private val midiManager: MidiManager? =
        if (context.packageManager.hasSystemFeature(PackageManager.FEATURE_MIDI)) {
            context.getSystemService(MidiManager::class.java)
        } else {
            null
        }
    private val mainHandler = Handler(Looper.getMainLooper())
    private val queue = ConcurrentLinkedQueue<NoteEvent>()
    private val tracker = MidiNoteTracker { queue.add(it) }
    private val openDevices = mutableMapOf<Int, OpenDevice>()
    private val pendingOpens = mutableSetOf<Int>()
    private var running = false

    private val _connectedDevices = MutableStateFlow<List<String>>(emptyList())

    /** Names of the USB MIDI devices currently open. */
    val connectedDevices: StateFlow<List<String>> = _connectedDevices.asStateFlow()

    /** True if this phone supports MIDI at all (`android.software.midi`). */
    val isSupported: Boolean get() = midiManager != null

    /** Cold flow of MIDI note events (single collector, see [NoteEventFlow]). */
    val noteEvents: Flow<NoteEvent> = NoteEventFlow(this).noteEvents

    private class OpenDevice(
        val device: MidiDevice,
        val name: String,
        val ports: List<MidiOutputPort>,
        val receivers: List<PortReceiver>,
    )

    private val deviceCallback = object : MidiManager.DeviceCallback() {
        override fun onDeviceAdded(device: MidiDeviceInfo) = maybeOpen(device)

        override fun onDeviceRemoved(device: MidiDeviceInfo) = close(device.id)
    }

    /** Opens all attached USB MIDI keyboards and starts following hot-plug. */
    fun start() {
        val manager = midiManager ?: run {
            Log.w(TAG, "android.software.midi not available; USB MIDI disabled")
            return
        }
        if (running) return
        running = true
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            manager.registerDeviceCallback(
                MidiManager.TRANSPORT_MIDI_BYTE_STREAM,
                { mainHandler.post(it) },
                deviceCallback,
            )
            manager.getDevicesForTransport(MidiManager.TRANSPORT_MIDI_BYTE_STREAM).forEach(::maybeOpen)
        } else {
            @Suppress("DEPRECATION")
            manager.registerDeviceCallback(deviceCallback, mainHandler)
            @Suppress("DEPRECATION")
            manager.devices.forEach(::maybeOpen)
        }
    }

    /** Closes every device; held keys are released so nothing sticks. */
    fun stop() {
        val manager = midiManager ?: return
        if (!running) return
        running = false
        manager.unregisterDeviceCallback(deviceCallback)
        openDevices.keys.toList().forEach(::close)
        pendingOpens.clear()
    }

    /** Snapshot of the tracker counters, for the device probe / logs. */
    fun stats(): MidiNoteTracker.Stats = tracker.stats()

    override fun drain(): List<NoteEvent> {
        if (queue.isEmpty()) return emptyList()
        val batch = ArrayList<NoteEvent>()
        while (true) batch.add(queue.poll() ?: break)
        return batch
    }

    private fun maybeOpen(info: MidiDeviceInfo) {
        val manager = midiManager ?: return
        if (!running || info.type != MidiDeviceInfo.TYPE_USB || info.outputPortCount == 0) return
        if (info.id in openDevices || !pendingOpens.add(info.id)) return
        val name = info.properties.getString(MidiDeviceInfo.PROPERTY_NAME) ?: "USB MIDI #${info.id}"
        manager.openDevice(info, { device -> onOpened(info, name, device) }, mainHandler)
    }

    private fun onOpened(info: MidiDeviceInfo, name: String, device: MidiDevice?) {
        pendingOpens.remove(info.id)
        if (device == null) {
            Log.w(TAG, "Failed to open $name")
            return
        }
        // Closed if we stopped meanwhile, or if a fast stop/start raced a
        // second open of the same device (two receivers would double notes).
        if (!running || info.id in openDevices) {
            device.close()
            return
        }
        val receivers = mutableListOf<PortReceiver>()
        val ports = (0 until info.outputPortCount).mapNotNull { index ->
            device.openOutputPort(index)?.also { port ->
                port.connect(PortReceiver().also(receivers::add))
            }
        }
        openDevices[info.id] = OpenDevice(device, name, ports, receivers)
        publishConnected()
        Log.i(TAG, "Connected $name (${ports.size}/${info.outputPortCount} output ports)")
    }

    private fun close(id: Int) {
        pendingOpens.remove(id)
        val open = openDevices.remove(id) ?: return
        open.receivers.forEach { it.closed = true } // drop in-flight bytes after releaseAll
        open.ports.forEach { runCatching { it.close() } }
        runCatching { open.device.close() }
        val released = tracker.releaseAll(System.nanoTime())
        publishConnected()
        Log.i(TAG, "Disconnected ${open.name}; force-released $released held notes; ${tracker.stats()}")
    }

    private fun publishConnected() {
        _connectedDevices.value = openDevices.values.map { it.name }
    }

    /** One per port: running status is per byte stream. */
    private inner class PortReceiver : MidiReceiver() {
        private val decoder = MidiByteDecoder(tracker)

        @Volatile
        var closed = false

        override fun onSend(msg: ByteArray, offset: Int, count: Int, timestamp: Long) {
            if (closed) return
            decoder.feed(msg, offset, count, timestamp)
        }
    }

    companion object {
        const val TAG = "KeyQuestMidi"
    }
}
