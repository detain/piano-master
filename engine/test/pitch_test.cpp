// Deterministic pitch suite (P0.2-A3): one sustained, harmonically-rich
// fixture per MIDI note 21..108 (A0..C8), generated at build time by
// test/tools/gen_pitch_fixtures.py, detected with YinStream.
//
// Frequency boundary derivation (46.9 Hz): the standard 2048-sample window
// can only search periods up to halfWindow - 1 = 1023 samples, i.e.
// frequencies down to 48000 / 1023 ~ 46.9 Hz. The piano's below-boundary
// notes A0..E1 (MIDI 21..28, 27.5..41.2 Hz) have periods 1165..1745 samples
// and cannot be pinned inside a 2048-window, so they require the 4096-sample
// lowFreq mode (searchable down to 48000 / 2047 ~ 23.4 Hz). The suite follows
// the plan split: lowFreq for MIDI 21..42, standard for MIDI 43..108.
//
// A note counts as correct when ANY window confidently (confidence >= 0.8)
// reports its expected MIDI pitch. Octave errors (pitch +-12/+-24) are
// counted separately and never count as correct. Anything else is a miss.
// The C8 edge check (MIDI 108 = 4186 Hz = maxFreq; minTau = ceil(48000/4186)
// = 12 samples) is exercised explicitly because the true period (11.47) sits
// below the searchable integer range and must be recovered by parabolic
// interpolation.

#include "pitch_test.h"

#include "engine/dsp/YinDetector.h"
#include "wav_util.h"

#include <algorithm>
#include <cmath>
#include <cstddef>
#include <cstdio>
#include <random>
#include <string>
#include <vector>

namespace {

constexpr int kFirstMidi = 21;    // A0  = 27.5 Hz
constexpr int kLastMidi = 108;    // C8  = 4186 Hz
constexpr int kNumNotes = kLastMidi - kFirstMidi + 1;  // 88 keys
constexpr int kLowFreqLast = 42;  // lowFreq group: MIDI 21..42
// Boundary-honesty negatives: notes whose true period exceeds the standard
// window's searchable maximum (halfWindow - 1 = 1023 samples -> 46.9 Hz).
// MIDI 21..28 (A0..E1, 27.5..41.2 Hz, periods 1165..1745) exceed it, so the
// standard 2048 config must refuse them. F1 (43.65 Hz, period ~1099.7
// samples) and F#1 (46.25 Hz, period ~1037.8) also sit beyond the boundary,
// but the threshold path selects tau0 < maxTau, so the boundary-honesty
// guard (tau0 == maxTau) never fires and parabolic interpolation
// extrapolates the period — they resolve at conf 1.000, they are not
// refusals. G1 (49.0 Hz, period ~979.6) is the first note genuinely
// at/below the boundary, yet its low edge is ragged (standard mode claims it
// flat as pitch 30, F#1, at conf 1.000 in 22/46 windows) — the ragged edge
// that justifies routing MIDI 21..42 through lowFreq per the plan split.
constexpr int kBoundaryNegativeLast = 28;  // standard must refuse MIDI 21..28
constexpr int kGrayZoneLast = 31;  // MIDI 29..31: informational probes only
constexpr int kFloorPinFirst = 32;  // standard must resolve MIDI 32..42
constexpr double kConfident = 0.8;

// LowFreq config: 4096-sample window so periods up to ~2047 samples
// (>= ~23.4 Hz) are searchable — covers A0..F#2 with margin.
engine::dsp::YinConfig lowFreqConfig() {
    return engine::dsp::YinConfig{4096, 2048, 0.15f, 48000.0, 27.5f, 4186.0f};
}

engine::dsp::YinConfig configForMidi(int midi) {
    return midi <= kLowFreqLast ? lowFreqConfig() : engine::dsp::YinConfig{};
}

bool isOctaveError(int got, int expected) {
    const int diff = std::abs(got - expected);
    return diff == 12 || diff == 24;
}

const char* noteName(int midi) {
    static const char* kNames[] = {"C", "C#", "D", "D#", "E", "F",
                                   "F#", "G", "G#", "A", "A#", "B"};
    static char buf[16];
    std::snprintf(buf, sizeof(buf), "%s%d", kNames[midi % 12], midi / 12 - 1);
    return buf;
}

enum class Outcome { kCorrect, kOctaveError, kMiss };

struct NoteEval {
    int midi = 0;
    Outcome outcome = Outcome::kMiss;
    int bestPitch = -1;
    double bestConfidence = 0.0;
    int windows = 0;
};

std::string fixturePath(const char* fixturesDir, int midi) {
    char buf[512];
    std::snprintf(buf, sizeof(buf), "%s/midi_%03d.wav", fixturesDir, midi);
    return std::string(buf);
}

// Runs YinStream over an entire fixture, feeding one hop per call so every
// window is reported, and classifies the note.
NoteEval evaluateNote(const std::string& wavPath, int midi,
                      const engine::dsp::YinConfig& cfg) {
    NoteEval eval;
    eval.midi = midi;

    std::vector<float> samples;
    int sampleRate = 0;
    int channels = 0;
    if (!readWav(wavPath, samples, sampleRate, channels)) {
        std::fprintf(stderr, "pitch suite: cannot read %s\n", wavPath.c_str());
        return eval;
    }

    bool sawExpected = false;
    bool sawOctave = false;
    engine::dsp::YinStream stream(cfg);
    const std::size_t hop = cfg.hopSize;

    const auto consider = [&](const engine::dsp::PitchResult& r) {
        ++eval.windows;
        if (r.pitch == midi && r.confidence >= kConfident) {
            sawExpected = true;
        } else if (isOctaveError(r.pitch, midi) && r.confidence >= kConfident) {
            sawOctave = true;
        }
        if (r.confidence > eval.bestConfidence) {
            eval.bestConfidence = r.confidence;
            eval.bestPitch = r.pitch;
        }
    };

    for (std::size_t i = 0; i < samples.size(); i += hop) {
        const std::size_t n = std::min(hop, samples.size() - i);
        if (auto r = stream.process(samples.data() + i, n)) {
            consider(*r);
        }
    }
    if (auto r = stream.finish()) {
        consider(*r);
    }

    if (sawExpected) {
        eval.outcome = Outcome::kCorrect;
    } else if (sawOctave) {
        eval.outcome = Outcome::kOctaveError;
    } else {
        eval.outcome = Outcome::kMiss;
    }
    return eval;
}

// Negative assertion helper: run the STANDARD 2048-window config over a low
// fixture and report whether any window confidently claims `midi`.
bool standardConfidentlyClaims(const std::string& wavPath, int midi,
                               int* claimedPitch = nullptr,
                               double* claimedConfidence = nullptr) {
    std::vector<float> samples;
    int sampleRate = 0;
    int channels = 0;
    if (!readWav(wavPath, samples, sampleRate, channels)) {
        return true;  // treat unreadable as a failure of the negative
    }

    const engine::dsp::YinConfig standard{};  // 2048-window, 48 kHz
    engine::dsp::YinStream stream(standard);
    const std::size_t hop = standard.hopSize;

    bool claims = false;
    int bestPitch = -1;
    double bestConfidence = 0.0;
    const auto consider = [&](const engine::dsp::PitchResult& r) {
        if (r.pitch == midi && r.confidence >= kConfident) {
            claims = true;
        }
        if (r.confidence > bestConfidence) {
            bestConfidence = r.confidence;
            bestPitch = r.pitch;
        }
    };
    for (std::size_t i = 0; i < samples.size(); i += hop) {
        const std::size_t n = std::min(hop, samples.size() - i);
        if (auto r = stream.process(samples.data() + i, n)) {
            consider(*r);
        }
    }
    if (auto r = stream.finish()) {
        consider(*r);
    }
    if (claimedPitch != nullptr) {
        *claimedPitch = bestPitch;
    }
    if (claimedConfidence != nullptr) {
        *claimedConfidence = bestConfidence;
    }
    return claims;
}

// Real recordings (chords, noise) can cross the YIN threshold where d' is still
// falling in an almost straight line. A parabola fitted there has its vertex
// thousands of samples away, and following it read past the d' table and
// crashed. Whatever the input, a reported pitch must have a period that the
// window can hold.
bool runMessyInputTest() {
    constexpr std::size_t kWindow = 2048;
    constexpr double kSampleRate = 48000.0;
    constexpr double kLowestHz = kSampleRate / static_cast<double>(kWindow / 2);
    constexpr int kWindows = 1500;

    std::mt19937 rng(520);  // raw draws: the same on every platform
    const auto uniform = [&rng]() {
        return static_cast<double>(rng()) / 4294967296.0;
    };
    int outside = 0;
    for (int w = 0; w < kWindows; ++w) {
        std::vector<float> window(kWindow, 0.0f);
        for (int tone = 0; tone < 3; ++tone) {
            const double hz = 440.0 * std::exp2((uniform() * 60.0 - 33.0) / 12.0);
            const double phase = uniform() * 6.283185307179586;
            const double level = 0.05 + 0.25 * uniform();
            for (std::size_t i = 0; i < kWindow; ++i) {
                window[i] += static_cast<float>(
                    level * std::sin(phase + 6.283185307179586 * hz *
                                                 static_cast<double>(i) / kSampleRate));
            }
        }
        for (float& sample : window) {
            sample += static_cast<float>(0.05 * (uniform() - 0.5));
        }
        const engine::dsp::PitchResult r =
            engine::dsp::yinDetect(window.data(), window.size(), kSampleRate);
        if (r.pitch != -1 && r.freqHz < kLowestHz) {
            ++outside;
        }
    }
    std::printf("messy input: %d of %d windows gave a pitch below %.1f Hz: %s\n",
                outside, kWindows, kLowestHz, outside == 0 ? "PASS" : "FAIL");
    return outside == 0;
}

}  // namespace

bool runPitchTests(const char* fixturesDir) {
    const bool messyPassed = runMessyInputTest();
    std::fflush(stdout);
    int correct = 0;
    int octaveErrors = 0;
    int misses = 0;
    bool c8Passed = false;

    std::printf("%-4s %4s  %-9s %-13s %10s %8s %6s\n", "note", "midi",
                "config", "result", "bestPitch", "conf", "win");
    for (int midi = kFirstMidi; midi <= kLastMidi; ++midi) {
        const bool lowFreq = midi <= kLowFreqLast;
        const NoteEval eval =
            evaluateNote(fixturePath(fixturesDir, midi), midi,
                         configForMidi(midi));
        const char* result = "miss";
        if (eval.outcome == Outcome::kCorrect) {
            result = "correct";
            ++correct;
        } else if (eval.outcome == Outcome::kOctaveError) {
            result = "octave-err";
            ++octaveErrors;
        } else {
            ++misses;
        }
        std::printf("%-4s %4d  %-9s %-13s %10d %8.3f %6d\n",
                    noteName(midi), midi, lowFreq ? "lowFreq" : "standard",
                    result, eval.bestPitch, eval.bestConfidence, eval.windows);
        if (midi == kLastMidi && eval.outcome == Outcome::kCorrect) {
            c8Passed = true;
        }
    }

    // Negative assertion: the standard 2048-window config must NOT
    // confidently claim the notes it cannot search. The 46.9 Hz boundary is
    // 48000 / (halfWindow - 1) = 48000 / 1023: periods beyond 1023 samples
    // cannot be pinned by the integer tau search, and boundary honesty
    // returns silence. MIDI 21..28 (A0..E1) all have periods 1165..1745
    // samples — beyond the boundary — so every one MUST be refused; this
    // proves lowFreq mode is required for the below-boundary notes.
    //
    // MIDI 29..31 are informational probes, not negatives. F1 (43.65 Hz,
    // period ~1099.7 samples) is refused. F#1 (46.25 Hz, period ~1037.8) sits
    // just beyond the 1023-sample boundary and still resolves in some
    // windows. G1 (49.0 Hz, period ~979.6) is the first note genuinely inside
    // the boundary, and resolves. MIDI 21..42 go through lowFreq per the plan
    // split.
    // MIDI 32..42 (G#1..F#2) must resolve exactly under standard: the floor
    // pin below asserts that, locking in the documented reliable floor
    // (~52 Hz, G#1+).
    const int kNegativeCount = kBoundaryNegativeLast - kFirstMidi + 1;
    int negativesHeld = 0;
    std::printf("\nnegatives (standard 2048, boundary-honesty A0..E1):\n");
    for (int midi = kFirstMidi; midi <= kBoundaryNegativeLast; ++midi) {
        int claimedPitch = -1;
        double claimedConfidence = 0.0;
        const bool held = !standardConfidentlyClaims(
            fixturePath(fixturesDir, midi), midi, &claimedPitch,
            &claimedConfidence);
        std::printf("  %-4s %4d: %s (best pitch %d conf %.3f)\n",
                    noteName(midi), midi, held ? "refused" : "CLAIMED",
                    claimedPitch, claimedConfidence);
        if (held) {
            ++negativesHeld;
        }
    }

    std::printf("\ninformational (standard 2048 on F1..G1, MIDI 29..31):\n");
    for (int midi = kBoundaryNegativeLast + 1; midi <= kGrayZoneLast; ++midi) {
        int claimedPitch = -1;
        double claimedConfidence = 0.0;
        const bool held = !standardConfidentlyClaims(
            fixturePath(fixturesDir, midi), midi, &claimedPitch,
            &claimedConfidence);
        std::printf("  %-4s %4d: %s (best pitch %d conf %.3f)\n",
                    noteName(midi), midi, held ? "refused" : "resolved",
                    claimedPitch, claimedConfidence);
    }

    // Floor pin: standard 2048 must resolve every note at/above the reliable
    // floor. G#1..F#2 (MIDI 32..42) currently resolve exactly (conf 1.000 in
    // every window); asserting this keeps a regression from silently moving
    // the documented ~52 Hz floor without the suite noticing.
    std::printf("\nfloor pin (standard 2048 must resolve G#1..F#2, MIDI 32..42):\n");
    const int kFloorPinCount = kLowFreqLast - kFloorPinFirst + 1;
    int floorPinned = 0;
    for (int midi = kFloorPinFirst; midi <= kLowFreqLast; ++midi) {
        int claimedPitch = -1;
        double claimedConfidence = 0.0;
        const bool resolved = standardConfidentlyClaims(
            fixturePath(fixturesDir, midi), midi, &claimedPitch,
            &claimedConfidence);
        std::printf("  %-4s %4d: %s (best pitch %d conf %.3f)\n",
                    noteName(midi), midi, resolved ? "resolved" : "REFUSED",
                    claimedPitch, claimedConfidence);
        if (resolved) {
            ++floorPinned;
        }
    }

    std::printf("\npitch-suite: %d/%d correct, %d octave errors, %d misses\n",
                correct, kNumNotes, octaveErrors, misses);
    std::printf("negatives: %d/%d refused\n", negativesHeld, kNegativeCount);
    std::printf("floor pin: %d/%d resolved under standard 2048\n", floorPinned,
                kFloorPinCount);
    std::printf("C8 edge: %s\n", c8Passed ? "PASS" : "FAIL");

    const bool pass = correct >= kNumNotes - 1 &&  // >= 87/88 (99%)
                      octaveErrors == 0 &&  // a confident octave error is worse than a miss
                      negativesHeld == kNegativeCount && floorPinned == kFloorPinCount &&
                      c8Passed && messyPassed;
    std::printf("pitch suite: %s\n", pass ? "PASS" : "FAIL");
    return pass;
}
