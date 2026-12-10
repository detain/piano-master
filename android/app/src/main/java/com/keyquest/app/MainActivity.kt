package com.keyquest.app

import android.content.pm.ApplicationInfo
import android.os.Bundle
import android.util.Log
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.compose.material3.MaterialTheme
import androidx.compose.runtime.Composable
import androidx.compose.ui.tooling.preview.Preview
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.lifecycleScope
import androidx.lifecycle.repeatOnLifecycle
import com.keyquest.app.midi.UsbMidiInput
import com.keyquest.app.midi.isOnset
import com.keyquest.app.ui.LessonPlayerScreen
import kotlinx.coroutines.launch

class MainActivity : ComponentActivity() {
    private lateinit var usbMidi: UsbMidiInput

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        usbMidi = UsbMidiInput(this)
        startMidiProbe()
        setContent {
            MaterialTheme {
                LessonPlayerScreen()
            }
        }
    }

    override fun onStart() {
        super.onStart()
        usbMidi.start()
    }

    override fun onStop() {
        usbMidi.stop()
        super.onStop()
    }

    /**
     * P0.4.1 device probe: in debuggable builds, logs every USB MIDI note to
     * logcat (`adb logcat -s KeyQuestMidi`) with running tracker counters.
     * Not yet routed into the lesson -- that is P0.4.3 source arbitration.
     */
    private fun startMidiProbe() {
        if (applicationInfo.flags and ApplicationInfo.FLAG_DEBUGGABLE == 0) return
        lifecycleScope.launch {
            repeatOnLifecycle(Lifecycle.State.STARTED) {
                usbMidi.noteEvents.collect { event ->
                    val kind = if (event.isOnset) "ON " else "OFF"
                    val heldMs = if (event.isOnset) "" else " held=${(event.offTimeNs - event.onTimeNs) / 1_000_000}ms"
                    Log.d(UsbMidiInput.TAG, "$kind pitch=${event.pitch} vel=${event.velocity} t=${event.onTimeNs}$heldMs ${usbMidi.stats()}")
                }
            }
        }
    }
}

@Preview(showBackground = true, widthDp = 720, heightDp = 360)
@Composable
private fun LessonPlayerPreview() {
    MaterialTheme {
        LessonPlayerScreen()
    }
}